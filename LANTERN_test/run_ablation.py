#!/usr/bin/env python3
"""Run independent regeneration on the fixed 57-task intersection.

Per-task dependency environments and target checkouts are reused across
resumed runs. Task jobs and temporary state remain inside the selected
experiment work directory.
"""

import argparse
import ast
import csv
import hashlib
import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timezone
from pathlib import Path


ROOT = Path(__file__).resolve().parent.parent
SOURCE = ROOT / "LANTERN_test"
RESULTS = ROOT / "documentation/results"
GROUPS = ("independent_regeneration",)
LOCK = threading.Lock()


def load(path):
    return json.loads(Path(path).read_text(encoding="utf-8"))


def save(path, value):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent,
                                     prefix=path.name + ".", suffix=".tmp", delete=False) as stream:
        temporary = Path(stream.name)
        stream.write(json.dumps(value, ensure_ascii=False, indent=2) + "\n")
    try:
        temporary.replace(path)
    finally:
        temporary.unlink(missing_ok=True)


def run(command, *, cwd=None, env=None, log=None, timeout=3600):
    if log:
        Path(log).parent.mkdir(parents=True, exist_ok=True)
        with Path(log).open("a", encoding="utf-8") as stream:
            stream.write("\nCOMMAND: " + " ".join(map(str, command)) + "\n")
            stream.flush()
            inherited = int(env["LANTERN_ABLATION_LOCK_FD"]) if env and env.get("LANTERN_ABLATION_LOCK_FD") else None
            process = subprocess.Popen(list(map(str, command)), cwd=cwd, env=env,
                                       stdout=stream, stderr=subprocess.STDOUT,
                                       start_new_session=True,
                                       pass_fds=() if inherited is None else (inherited,))
            try:
                code = process.wait(timeout=timeout)
            except subprocess.TimeoutExpired:
                import signal
                os.killpg(process.pid, signal.SIGTERM)
                process.wait(timeout=30)
                raise RuntimeError("command exceeded time limit; see " + str(log))
        if code:
            raise RuntimeError("command failed (exit %s); see %s" % (code, log))
        return ""
    return subprocess.check_output(list(map(str, command)), cwd=cwd, env=env,
                                   text=True, stderr=subprocess.PIPE, timeout=timeout).strip()


def make_job(task, group, runtime, model):
    key = "%s_%s" % (task["project"], task["bug_id"])
    job = runtime / "jobs" / key / group
    code = job / "LANTERN_test"
    code.mkdir(parents=True, exist_ok=True)
    for source in SOURCE.glob("*.py"):
        shutil.copy2(source, code / source.name)
    documentation = job / "documentation"
    documentation.mkdir(exist_ok=True)
    for name in ("api_guards", "api_input", "api_src_code", "arg_boundary",
                 "arg_combinations", "arg_space", "conditions", "error_combinations",
                 "lib_api", "test_cases"):
        (documentation / name).mkdir(exist_ok=True)
    isolated_results = documentation / "results"
    if isolated_results.is_symlink():
        isolated_results.unlink()
    isolated_results.mkdir(exist_ok=True)
    links = {documentation / "database": ROOT / "documentation/database"}
    repos = documentation / "dl_lib"
    repos.mkdir(exist_ok=True)
    links[repos / task["project"]] = runtime / "repos" / (task["project"] + ".git")
    for link, target in links.items():
        if not link.exists() and not link.is_symlink():
            link.symlink_to(target, target_is_directory=True)
    env = os.environ.copy()
    env.update({"LANTERN_ROOT": str(job), "LANTERN_RUNTIME_DIR": str(job / "runtime"),
                "LANTERN_ABLATION_SHARED_DIR": str(runtime / "shared" / key),
                "LANTERN_ABLATION_REUSE_ENV": "1", "LANTERN_MODEL": model,
                "LANTERN_ABLATION": group,
                "LANTERN_ABLATION_REPAIR_ROUNDS": str(task["reference_budget"]["max_repair_rounds"] or 8),
                "LANTERN_LLM_MAX_RETRIES": "3", "PYTHONDONTWRITEBYTECODE": "1",
                "PIP_CACHE_DIR": str(runtime / "pip-cache"), "MPLBACKEND": "Agg"})
    return job, env


def task_record(task):
    return task["record"]


def collect(task, group, runtime, job, env, target, log):
    key = "%s_%s" % (task["project"], task["bug_id"])
    original = task_record(task)
    shared = runtime / "shared" / key
    fixed = shared / "worktrees" / ("%s-%s-fix-%s" %
                                     (task["project"], task["bug_id"], task["fix_version"][:12]))
    if not fixed.is_dir():
        fixed.parent.mkdir(parents=True, exist_ok=True)
        run(["git", "--git-dir", runtime / "repos" / (task["project"] + ".git"),
             "worktree", "add", "--detach", fixed, task["fix_version"]], log=log, timeout=180)
    execution = job / "runtime/runs" / task["project"] / str(task["bug_id"])
    archived = job / "documentation/results" / task["project"] / key
    if archived.is_dir():
        for artifact in archived.glob("*.json"):
            shutil.copy2(artifact, target / artifact.name)
        archived_manifest = archived / "run_manifest.json"
        if archived_manifest.exists() and load(archived_manifest).get("status") == "success":
            (target / "failure.json").unlink(missing_ok=True)
    for name in ("v1_baseline", "diff_report", "recursion_bugs", "timeout_bugs", "crash_bugs"):
        artifact = execution / "results" / (name + ".json")
        if artifact.exists():
            shutil.copy2(artifact, target / (task["project"] + "_" + name + ".json"))
    for name in ("test_cases.json", "generated_test_cases.json"):
        bundle = execution / "bundle" / name
        if bundle.exists():
            shutil.copy2(bundle, target / name)
    replay = execution / "results/v2_results.json"
    if replay.exists():
        shutil.copy2(replay, target / "v2_results.json")
    attempts = execution / "results/v1_attempts.json"
    if attempts.exists():
        shutil.copy2(attempts, target / "v1_attempts.json")
    scope_cache = shared / "coverage_scopes.json"
    cached = load(scope_cache) if scope_cache.exists() else {}
    if cached.get("fix_version") == task["fix_version"] and cached.get("bug_api") == original["bug_api"]:
        scopes = cached["scopes"]
    else:
        from importlib import util
        spec = util.spec_from_file_location("_ablation_source_resolver", SOURCE / "source_resolver.py")
        resolver = util.module_from_spec(spec)
        spec.loader.exec_module(resolver)
        resolver.TARGET_REPO = str(fixed)
        scopes = []
        if fixed.is_dir():
            for definition in original["bug_api"]:
                api = definition.split("(", 1)[0].strip()
                info = resolver.resolve_api_source(api, task["project"])
                if info:
                    scopes.append({"api_name": api, "file": info["file"],
                                   "start_line": info["start_line"], "end_line": info["end_line"],
                                   "source_code": info["source_code"]})
        save(scope_cache, {"fix_version": task["fix_version"], "bug_api": original["bug_api"], "scopes": scopes})
    save(target / "coverage_scopes.json", scopes)
    if scopes:
        python = shared / "envs/fix/bin/python"
        try:
            run([python, "-c", "import coverage; assert coverage.__version__ == '5.5'"], timeout=120)
        except (subprocess.CalledProcessError, OSError):
            run([python, "-m", "pip", "install", "--index-url", "https://pypi.org/simple",
                 "coverage==5.5"], env=env, log=log, timeout=600)
        if not (target / "v2_results.json").exists():
            save(target / "v2_results.json", {})
        run([python, SOURCE / "ablation_coverage.py", "--scopes", target / "coverage_scopes.json",
             "--observations", target / "v2_results.json", "--output", target / (task["project"] + "_coverage.json")],
            env=env, log=log, timeout=120)
    manifest = target / "run_manifest.json"
    if manifest.exists():
        value = load(manifest)
    else:
        value = {"status": "failed", "record": original}
    value["ablation"] = {"variant": group, "model": env["LANTERN_MODEL"], "seed": 42,
                          "only_ablation": True, "reference_model": "gpt-5.5",
                          "reference_budget": task["reference_budget"],
                          "coverage_method": "runtime-frame-line-arcs/coverage.py-5.5-parser",
                          "coverage_version": "fixed"}
    save(manifest, value)
    cases_path = target / "test_cases.json"
    if value.get("status") == "skipped" and cases_path.exists() and not any(load(cases_path).values()):
        empty_files = []
        for name, empty in {"v1_baseline": {}, "diff_report": [], "recursion_bugs": {}, "timeout_bugs": {}}.items():
            path = target / (task["project"] + "_" + name + ".json")
            if not path.exists():
                save(path, empty)
                empty_files.append(path.name)
        if empty_files:
            save(target / "empty_result_artifacts.json", {
                "status": "skipped", "validated_test_count": 0, "empty_files": empty_files,
                "explanation": "No validated cases remained. These archival containers contain no baseline observations or bug reports and do not claim completed V1/V2 baseline/replay. Generation and probe attempts remain in execution.log and v1_attempts.json."})
    if Path(log).is_file():
        shutil.copy2(log, target / "execution.log")


def recover_archived_task(task, group):
    """Clear stale publication failures only after an isolated successful run."""
    key = "%s_%s" % (task["project"], task["bug_id"])
    target = RESULTS / group / task["project"] / key
    checkpoint = target / "ablation_task_status.json"
    if (target / "ablation_running.json").exists() or not checkpoint.exists():
        return False
    status = load(checkpoint)
    if status.get("status") != "failed" or not status.get("log"):
        return False
    runtime = Path(status["log"]).parent.parent
    job = runtime / "jobs" / key / group
    archive = job / "documentation/results" / task["project"] / key
    manifest_path = archive / "run_manifest.json"
    if not manifest_path.exists():
        return False
    manifest = load(manifest_path)
    if manifest.get("status") != "success" or manifest.get("record", {}).get("bug_id") != task["bug_id"]:
        return False
    execution = job / "runtime/runs" / task["project"] / str(task["bug_id"])
    raw = execution / "results"
    if not all((raw / name).exists() for name in ("v1_baseline.json", "v2_results.json", "diff_report.json")):
        return False
    baseline, replay = load(raw / "v1_baseline.json"), load(raw / "v2_results.json")
    apis = {value.split("(", 1)[0].strip() for value in task_record(task)["bug_api"]}
    if not baseline or not set(baseline).issubset(apis) or not set(replay).issubset(apis):
        return False
    original_error = status.get("error")
    previous = load(target / "run_manifest.json") if (target / "run_manifest.json").exists() else {}
    if previous.get("ablation"):
        manifest["ablation"] = previous["ablation"]
    manifest.setdefault("metadata", {})["archival_recovery"] = {
        "reason": "Isolated run succeeded; a previous published failure file remained after retry.",
        "previous_error": original_error, "raw_results": str(raw)}
    for artifact in archive.glob("*.json"):
        if artifact.name != "failure.json":
            save(target / artifact.name, load(artifact))
    for name in ("v1_baseline", "diff_report", "recursion_bugs", "timeout_bugs", "crash_bugs"):
        if (raw / (name + ".json")).exists():
            save(target / (task["project"] + "_" + name + ".json"), load(raw / (name + ".json")))
    for name in ("v1_attempts", "v2_results"):
        if (raw / (name + ".json")).exists():
            save(target / (name + ".json"), load(raw / (name + ".json")))
    save(target / "run_manifest.json", manifest)
    (target / "failure.json").unlink(missing_ok=True)
    status.update({"status": "done", "error": None, "recovered_error": original_error})
    save(checkpoint, status)
    return True


def classify(task, group):
    target = RESULTS / group / task["project"] / ("%s_%s" % (task["project"], task["bug_id"]))
    if (target / "ablation_running.json").exists():
        return None
    if not (target / "ablation_task_status.json").exists():
        return None
    status = load(target / "ablation_task_status.json")
    baselines = list(target.glob("*_v1_baseline.json"))
    cases = [case for path in baselines for entries in load(path).values()
             if isinstance(entries, list) for case in entries]
    v1_executed = {case.get("case_id") for case in cases
                   if (case.get("target_trace") or {}).get("executed_line_count")}
    replay = load(target / "v2_results.json") if (target / "v2_results.json").exists() else {}
    v2_executed = {case.get("case_id") for entries in replay.values()
                   if isinstance(entries, list) for case in entries
                   if (case.get("target_trace") or {}).get("executed_line_count")}
    differences = [entry for path in target.glob("*_diff_report.json") for entry in load(path)]
    candidate = bool(differences) or any(
        bool(load(path)) for pattern in ("*_timeout_bugs.json", "*_recursion_bugs.json", "*_crash_bugs.json")
        for path in target.glob(pattern))
    genuine = [d for d in differences if d.get("v1_target_matches_api") and d.get("v2_target_matches_api")
               and d.get("v1_target_call_count") == d.get("v2_target_call_count") == 1
               and d.get("case_id") in v1_executed & v2_executed
               and d.get("v1_phase") in {"target", "target_error", "target_timeout"}
               and d.get("v2_phase") in {"target", "target_error", "target_timeout"}]
    coverage = load(target / (task["project"] + "_coverage.json")) if (target / (task["project"] + "_coverage.json")).exists() else None
    return {"sample": task["sample"], "project": task["project"], "bug_id": task["bug_id"],
            "status": status["status"], "candidate": bool(candidate), "tp": int(bool(genuine)),
            "fp": int(candidate and not genuine), "fn": int(not genuine),
            "valid_test_count": len(cases), "verified_difference_count": len(genuine),
            "coverage": coverage["counts"] if coverage else None, "error": status.get("error")}


def statistics(tasks, model):
    groups = []
    for group in GROUPS:
        for task in tasks:
            recover_archived_task(task, group)
        rows = [value for task in tasks if (value := classify(task, group)) is not None]
        tp, fp = sum(r["tp"] for r in rows), sum(r["fp"] for r in rows)
        recall = tp / 57
        precision = tp / (tp + fp) if tp + fp else 0.0
        coverage_rows = [r["coverage"] for r in rows if r["coverage"] is not None]
        measured = bool(coverage_rows) or any(r["valid_test_count"] for r in rows)
        counts = {key: sum(r[key] for r in coverage_rows) for key in
                  ("covered_lines", "total_lines", "covered_branches", "total_branches")}
        lc, lt, bc, bt = (counts[k] for k in ("covered_lines", "total_lines", "covered_branches", "total_branches"))
        groups.append({"id": group, "model": model, "completed_tasks": len(rows),
                       "pending_tasks": 57 - len(rows), "failed_tasks": sum(r["status"] == "failed" for r in rows),
                       "coverage_tasks": len(coverage_rows),
                       "complete": len(rows) == len(coverage_rows) == 57 and not any(r["status"] == "failed" for r in rows),
                       "tp": tp, "fp": fp, "fn": 57 - tp, "valid_tests": sum(r["valid_test_count"] for r in rows),
                       "metrics": {"recall": recall if measured else None, "precision": precision if measured else None,
                                   "f1": 2 * recall * precision / (recall + precision) if recall + precision else 0.0 if measured else None,
                                   "line_coverage": lc / lt if lt else None, "branch_coverage": bc / bt if bt else None,
                                   "combined_coverage": (lc + bc) / (lt + bt) if lt + bt else None},
                       "coverage_counts": counts, "rows": rows})
    value = {"status": "complete" if all(g["complete"] for g in groups) else "running_or_incomplete",
             "model": model, "only_ablation": True, "task_count": 57,
             "updated_at": datetime.now(timezone.utc).isoformat(),
             "experiments_executed": sum(g["completed_tasks"] for g in groups),
             "planned_task_variant_pairs": 57 * len(GROUPS),
             "verification": "Automatic verification requires genuine single target invocations on both benchmark versions and a normalized behavioral difference; no manual confirmation is claimed.",
             "coverage": "Actual per-frame runtime line arcs, coverage.py 5.5 branch parser, fixed target API bodies; micro aggregation across tasks.",
             "comparison_note": "User requested ablations only. Historical complete LANTERN used GPT-5.5; it was not rerun and is not a same-model comparison.",
             "archival_note": "Skipped pairs with no validated cases have explicitly marked empty archival result files; generation/probe attempts are preserved, and these pairs remain FN.",
             "limitations": ['For luigi_9, test.retcodes_test.RetcodesTest.test_unknown_reason was pruned for the complete method and independent regeneration because of target identification or module shadowing. Complete source was unavailable, so this case could not be replayed exactly. Other target APIs detected this task; coverage for this API was not reliably remeasured in these groups.'],
             "groups": groups}
    with LOCK:
        save(RESULTS / "ablation_statistics.json", value)
        headers = ["variant", "model", "completed_tasks", "coverage_tasks", "TP", "FP", "FN",
                   "Recall", "Precision", "F1", "Line", "Branch", "Combined", "complete"]
        with (RESULTS / "ablation_statistics.csv").open("w", encoding="utf-8-sig", newline="") as stream:
            writer = csv.writer(stream)
            writer.writerow(headers)
            for g in groups:
                m = g["metrics"]
                writer.writerow([g["id"], model, g["completed_tasks"], g["coverage_tasks"], g["tp"], g["fp"], g["fn"]]
                                + ["" if m[k] is None else round(m[k] * 100, 4) for k in
                                   ("recall", "precision", "f1", "line_coverage", "branch_coverage", "combined_coverage")]
                                + [g["complete"]])
        lines = ['# Independent regeneration', "", 'Model: `%s`; fixed 57-task scope. Only independent regeneration was run; the complete method was not rerun.' % model,
                 "", 'Current status: `%s`. Incomplete values are interim statistics.' % value["status"], "",
                 '| Ablation | Completed tasks | Coverage tasks | Recall (%) | Precision (%) | F1 (%) | Line (%) | Branch (%) | Combined (%) |',
                 "| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |"]
        for g in groups:
            metrics = ["—" if g["metrics"][k] is None else "%.2f" % (g["metrics"][k] * 100) for k in
                       ("recall", "precision", "f1", "line_coverage", "branch_coverage", "combined_coverage")]
            lines.append("| %s | %s/57 | %s/57 | %s |" % (g["id"], g["completed_tasks"], g["coverage_tasks"], " | ".join(metrics)))
        lines += ["", 'Recall=TP/57, Precision=TP/(TP+FP), and F1 is their harmonic mean. FP also contributes to FN.',
                  'Defect candidates come only from non-empty difference, timeout, recursion, or crash reports. Valid tests without defect reports contribute only to FN.',
                  'Skipped entries without valid cases have empty_result_artifacts.json markers. Generation and probe attempts are retained; these entries count as FN and do not establish valid paired execution.',
                  'TP is checked automatically across both versions: each side must call the specified API exactly once and exhibit a normalized behavior difference. No manual validation is claimed.',
                  'Coverage uses fixed-version target API bodies, observed frame line transitions, and the coverage.py 5.5 branch parser. Sets are merged within each task before summing numerators and denominators.',
                  'The historical complete method used GPT-5.5; independent regeneration used GPT-5.6. This is not a same-model ablation comparison.', ""]
        lines += value["limitations"] + [""]
        (RESULTS / "ablation_statistics.md").write_text("\n".join(lines), encoding="utf-8")
    return value


def execute_task(task, args, all_tasks):
    import fcntl
    key = "%s_%s" % (task["project"], task["bug_id"])
    shared = args.runtime / "shared" / key
    shared.mkdir(parents=True, exist_ok=True)
    with (shared / ".execution.lock").open("a") as stream:
        previous = {}
        for group in GROUPS:
            marker = RESULTS / group / task["project"] / key / "ablation_running.json"
            try:
                previous[marker] = marker.read_bytes()
            except FileNotFoundError:
                pass
        fcntl.flock(stream, fcntl.LOCK_EX)
        try:
            deadline = time.monotonic() + args.task_timeout + 1800
            def unchanged(marker, value):
                try:
                    return marker.read_bytes() == value
                except FileNotFoundError:
                    return False
            while any(unchanged(marker, value) for marker, value in previous.items()):
                fcntl.flock(stream, fcntl.LOCK_UN)
                if time.monotonic() > deadline:
                    raise RuntimeError("previous controller did not finish archiving " + key)
                time.sleep(0.5)
                fcntl.flock(stream, fcntl.LOCK_EX)
            return execute_task_locked(task, args, all_tasks, stream.fileno())
        finally:
            fcntl.flock(stream, fcntl.LOCK_UN)


def execute_task_locked(task, args, all_tasks, lock_fd):
    key = "%s_%s" % (task["project"], task["bug_id"])
    for group in GROUPS:
        target = RESULTS / group / task["project"] / key
        target.mkdir(parents=True, exist_ok=True)
        checkpoint = target / "ablation_task_status.json"
        if checkpoint.exists() and load(checkpoint)["status"] in {"done", "skipped"}:
            continue
        job, env = make_job(task, group, args.runtime, args.model)
        env["LANTERN_ABLATION_LOCK_FD"] = str(lock_fd)
        log = args.runtime / "logs" / (key + "-" + group + ".log")
        start = time.monotonic()
        save(target / "ablation_running.json", {"status": "running", "model": args.model,
                                                "started_at": datetime.now(timezone.utc).isoformat(), "log": str(log)})
        print("START %s %s" % (key, group), flush=True)
        error = None
        try:
            budget = task["reference_budget"]
            command = [args.runner_python, job / "LANTERN_test/run_lantern_batch.py",
                       "--lib-file", task["project"] + ".txt", "--lib-name", task["project"],
                       "--lib-gitname", task["project"], "--bug-ids", str(task["bug_id"]), "--start", "0",
                       "--python", args.runner_python, "--test-env-provider", "conda", "--create-conda-envs",
                       "--k", str(budget["test_cases_per_path"] or 1),
                       "--max-repair-rounds", str(budget["max_repair_rounds"] or 8),
                       "--max-paths-per-bug", "4096", "--llm-workers", str(args.llm_workers),
                       "--index-url", "https://pypi.org/simple",
                       "--case-timeout", str(budget["case_timeout"] or 5),
                       "--keep-test-envs", "--keep-worktrees", "--joern", "never"]
            run(command, env=env, cwd=job / "LANTERN_test", log=log, timeout=args.task_timeout)
        except Exception as exc:
            error = str(exc)
        try:
            collect(task, group, args.runtime, job, env, target, log)
        except Exception as exc:
            error = (error + "; " if error else "") + "collection: " + str(exc)
        manifest = load(target / "run_manifest.json") if (target / "run_manifest.json").exists() else {}
        if (target / "failure.json").exists():
            error = error or load(target / "failure.json").get("error")
        if manifest.get("status") == "skipped":
            result_status = "skipped"
        else:
            result_status = "failed" if error or manifest.get("status") != "success" else "done"
        save(checkpoint, {"status": result_status, "model": args.model, "variant": group,
                          "elapsed_seconds": time.monotonic() - start, "error": error, "log": str(log)})
        (target / "ablation_running.json").unlink(missing_ok=True)
        statistics(all_tasks, args.model)
        print("END %s %s %s" % (key, group, result_status), flush=True)
    return key


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--runtime", type=Path, default=ROOT / ".lantern_runtime/ablations")
    parser.add_argument("--model", default="gpt-5.6")
    parser.add_argument("--runner-python", type=Path, default=ROOT / ".lantern_runtime/runner-py3.12/bin/python")
    parser.add_argument("--task-workers", type=int, default=2)
    parser.add_argument("--llm-workers", type=int, default=4)
    parser.add_argument("--task-timeout", type=int, default=7200)
    parser.add_argument("--samples", nargs="*")
    parser.add_argument("--statistics-only", action="store_true")
    args = parser.parse_args()
    args.runtime = args.runtime.resolve()
    all_tasks = load(RESULTS / "ablation_tasks_57.json")["tasks"]
    assert len(all_tasks) == len({t["sample"] for t in all_tasks}) == 57
    tasks = [t for t in all_tasks if not args.samples or t["sample"] in args.samples]
    if args.samples and len(tasks) != len(set(args.samples)):
        raise SystemExit("requested sample is outside the locked 57 tasks")
    for group in GROUPS:
        config = load(RESULTS / group / "experiment_config.json")
        config.update({"status": "running", "implementation_status": "implemented",
                       "model": args.model, "only_ablation": True,
                       "model_policy": "User requested GPT-5.6 ablations only; no complete-method execution.",
                       "planned_artifacts": ["<project>_v1_baseline.json", "<project>_diff_report.json",
                                             "<project>_recursion_bugs.json", "<project>_timeout_bugs.json",
                                             "run_manifest.json", "test_cases.json", "generated_test_cases.json", "v1_attempts.json",
                                             "v2_results.json", "coverage_scopes.json", "<project>_coverage.json", "execution.log"],
                       "coverage_method": "runtime-frame-line-arcs/coverage.py-5.5-parser; fixed API bodies"})
        save(RESULTS / group / "experiment_config.json", config)
    statistics(all_tasks, args.model)
    if args.statistics_only:
        result = statistics(all_tasks, args.model)
        for group in result["groups"]:
            config_path = RESULTS / group["id"] / "experiment_config.json"
            config = load(config_path)
            config["status"] = "complete" if group["complete"] else "running_or_incomplete"
            save(config_path, config)
        return
    with ThreadPoolExecutor(max_workers=args.task_workers) as executor:
        futures = [executor.submit(execute_task, task, args, all_tasks) for task in tasks]
        for future in as_completed(futures):
            print("TASK FINISHED " + future.result(), flush=True)
    result = statistics(all_tasks, args.model)
    for group in result["groups"]:
        config_path = RESULTS / group["id"] / "experiment_config.json"
        config = load(config_path)
        config["status"] = "complete" if group["complete"] else "running_or_incomplete"
        save(config_path, config)
    print(json.dumps({"status": result["status"], "completed": result["experiments_executed"]}), flush=True)


if __name__ == "__main__":
    main()
