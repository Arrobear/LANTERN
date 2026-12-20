#!/usr/bin/env python3
"""Run/resume only the two strictly isolated information-source ablations."""

import argparse
import fcntl
import hashlib
import importlib.util
import json
import os
import shutil
import signal
import subprocess
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timezone
from pathlib import Path

import run_ablation as legacy
from strict_ablation import REVISION, GROUPS, load, save

ROOT = legacy.ROOT
OUTPUT = ROOT / "documentation/results/ablation_source_isolation_v2"
STOP = threading.Event()
PROCESSES = {}
UPDATE_LOCK = threading.Lock()
REPO_LOCKS = {}


def now():
    return datetime.now(timezone.utc).isoformat()


def stop(signum=None, frame=None):
    if not STOP.is_set() and not (OUTPUT / ".pause").exists():
        save(OUTPUT / ".pause", {"requested_at": now(), "signal": signum})
    STOP.set()
    for process in list(PROCESSES.values()):
        try:
            os.killpg(process.pid, signal.SIGTERM)
        except ProcessLookupError:
            pass


def command(command, args, key, log, env=None, cwd=None, pass_fds=()):
    with Path(log).open("a", encoding="utf-8") as stream:
        stream.write("\nCOMMAND: " + " ".join(map(str, command)) + "\n")
        stream.flush()
        process = subprocess.Popen(list(map(str, command)), env=env, cwd=cwd,
                                   stdout=stream, stderr=subprocess.STDOUT,
                                   start_new_session=True, pass_fds=pass_fds)
        PROCESSES[key] = process
        start = time.monotonic()
        try:
            while process.poll() is None:
                if STOP.is_set() or (OUTPUT / ".pause").exists():
                    stop()
                if time.monotonic() - start > args.task_timeout:
                    os.killpg(process.pid, signal.SIGTERM)
                    try:
                        process.wait(timeout=15)
                    except subprocess.TimeoutExpired:
                        os.killpg(process.pid, signal.SIGKILL)
                    raise RuntimeError("command time limit exceeded; see " + str(log))
                try:
                    process.wait(timeout=1)
                except subprocess.TimeoutExpired:
                    pass
            if process.returncode and not STOP.is_set():
                raise RuntimeError("command exited %s; see %s" % (process.returncode, log))
        finally:
            PROCESSES.pop(key, None)


def preserved_hashes():
    result = {}
    for group in legacy.GROUPS:
        root = ROOT / "documentation/results" / group
        digest = hashlib.sha256()
        count = 0
        for path in sorted(root.rglob("*")):
            if path.is_file():
                digest.update(str(path.relative_to(root)).encode())
                digest.update(path.read_bytes())
                count += 1
        result[group] = {"sha256": digest.hexdigest(), "files": count}
    return result


def ensure_repo(task, args, log):
    project = task["project"]
    repo = args.runtime / "repos" / (project + ".git")
    with REPO_LOCKS[project]:
        if not repo.exists():
            info = ROOT / "documentation/database/BugsInPy/projects" / project / "project.info"
            import re
            match = re.search(r'^\s*github_url\s*=\s*["\']([^"\']+)["\']', info.read_text(), re.M)
            if not match:
                raise RuntimeError("missing benchmark repository URL: " + project)
            repo.parent.mkdir(parents=True, exist_ok=True)
            temporary = repo.with_name(project + ".cloning")
            if temporary.exists():
                shutil.rmtree(temporary)
            command(["git", "clone", "--mirror", match.group(1), temporary], args,
                    project + "-clone", log)
            if STOP.is_set():
                return
            temporary.rename(repo)
        link = args.runtime / "coverage_repos" / project
        if link.is_symlink():
            link.unlink()
        link.mkdir(parents=True, exist_ok=True)
        if not (link / ".git").exists():
            (link / ".git").symlink_to(repo, target_is_directory=True)


def api_slots(task):
    counts = task.get("initial_api_slots")
    if not counts:
        raise RuntimeError("missing initial per-API budget: " + task["sample"])
    counts = {name: int(count) for name, count in counts.items()}
    if sum(counts.values()) != task["reference_budget"]["initial_case_slots"]:
        raise RuntimeError("reference initial-slot mismatch: " + task["sample"])
    return counts


def archive(task, group, job, target, log, state_dir):
    key = "%s_%s" % (task["project"], task["bug_id"])
    archived = job / "documentation/results" / task["project"] / key
    if archived.exists():
        for path in archived.glob("*.json"):
            shutil.copy2(path, target / path.name)
    raw = job / "runtime/runs" / task["project"] / str(task["bug_id"])
    for name in ("v1_baseline", "diff_report", "timeout_bugs", "recursion_bugs", "crash_bugs"):
        path = raw / "results" / (name + ".json")
        if path.exists():
            shutil.copy2(path, target / (task["project"] + "_" + name + ".json"))
    for name in ("v1_attempts.json", "v2_results.json"):
        path = raw / "results" / name
        if path.exists():
            shutil.copy2(path, target / name)
    for name in ("test_cases.json", "generated_test_cases.json"):
        path = raw / "bundle" / name
        if path.exists():
            shutil.copy2(path, target / name)
    for path in (log, state_dir / "llm_inputs.jsonl", raw / "strict_checkpoint.json"):
        if path.exists():
            shutil.copy2(path, target / ("execution.log" if path == log else path.name))
    manifest_path = target / "run_manifest.json"
    if manifest_path.exists():
        manifest = load(manifest_path)
        manifest["ablation"] = {"revision": REVISION, "variant": group,
                                "information_sources": "implementation without docs" if group == GROUPS[0] else "documentation only",
                                "benchmark_patch_visible": False, "reference_budget": task["reference_budget"]}
        save(manifest_path, manifest)


def execute(task, args, all_tasks):
    key = "%s_%s" % (task["project"], task["bug_id"])
    shared = args.runtime / "shared" / key
    shared.mkdir(parents=True, exist_ok=True)
    with (shared / ".execution.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        for group in GROUPS:
            if STOP.is_set() or (OUTPUT / ".pause").exists():
                stop()
                break
            target = OUTPUT / group / task["project"] / key
            target.mkdir(parents=True, exist_ok=True)
            checkpoint = target / "ablation_task_status.json"
            if checkpoint.exists() and load(checkpoint).get("status") in {"done", "skipped"}:
                continue
            job, env = legacy.make_job(task, group, args.runtime, args.model)
            state_dir = job / "state"
            env.update({"LANTERN_ABLATION_REVISION": REVISION,
                        "PYTHONUNBUFFERED": "1",
                        "LANTERN_ABLATION_STATE_DIR": str(state_dir),
                        "LANTERN_ABLATION_API_SLOTS": json.dumps(api_slots(task)),
                        "LANTERN_ABLATION_LOCK_FD": str(lock.fileno())})
            log = args.runtime / "logs" / (key + "-" + group + ".log")
            log.parent.mkdir(parents=True, exist_ok=True)
            started = time.monotonic()
            save(checkpoint, {"status": "running", "started_at": now(), "log": str(log),
                              "controller_pid": os.getpid(), "job": str(job)})
            print("START " + key + " " + group, flush=True)
            update(all_tasks, args)
            error = None
            try:
                ensure_repo(task, args, log)
                if not STOP.is_set():
                    b = task["reference_budget"]
                    cmd = [args.runner_python, job / "LANTERN_test/run_lantern_batch.py",
                           "--lib-file", task["project"] + ".txt", "--lib-name", task["project"],
                           "--lib-gitname", task["project"], "--bug-ids", str(task["bug_id"]), "--start", "0",
                           "--python", args.runner_python, "--test-env-provider", "conda", "--create-conda-envs",
                           "--k", str(b["test_cases_per_path"] or 1), "--max-repair-rounds", str(b["max_repair_rounds"] or 8),
                           "--case-timeout", str(b["case_timeout"] or 5), "--max-paths-per-bug", "4096",
                           "--llm-workers", str(args.llm_workers), "--index-url", "https://pypi.org/simple",
                           "--keep-test-envs", "--keep-worktrees", "--joern", "never"]
                    command(cmd, args, key, log, env, job / "LANTERN_test", (lock.fileno(),))
            except Exception as exc:
                error = str(exc)
            archive(task, group, job, target, log, state_dir)
            manifest = load(target / "run_manifest.json") if (target / "run_manifest.json").exists() else {}
            status = "paused" if STOP.is_set() else "failed" if error else (
                "done" if manifest.get("status") == "success" else "skipped" if manifest.get("status") == "skipped" else "failed")
            save(checkpoint, {"status": status, "variant": group, "model": args.model,
                              "elapsed_seconds": time.monotonic() - started, "error": error,
                              "log": str(log), "job": str(job), "updated_at": now()})
            print("END " + key + " " + group + " " + status, flush=True)
            update(all_tasks, args)
        removed = cleanup_completed_task(task, args)
        if removed:
            print("CLEAN " + key + " " + ", ".join(removed), flush=True)


def cleanup_completed_task(task, args):
    """Discard reproducible environments only after both results are archived."""
    key = "%s_%s" % (task["project"], task["bug_id"])
    for group in GROUPS:
        checkpoint = OUTPUT / group / task["project"] / key / "ablation_task_status.json"
        if not checkpoint.exists() or load(checkpoint).get("status") not in {"done", "skipped"}:
            return []
    removed = []
    for name in ("envs", "worktrees"):
        directory = args.runtime / "shared" / key / name
        if directory.is_dir() and not directory.is_symlink():
            shutil.rmtree(directory)
            removed.append(name)
    return removed


def update(tasks, args):
    with UPDATE_LOCK:
        legacy.RESULTS = OUTPUT
        groups = []
        for group in GROUPS:
            statuses = []
            rows = []
            for task in tasks:
                path = OUTPUT / group / task["project"] / ("%s_%s" % (task["project"], task["bug_id"])) / "ablation_task_status.json"
                if path.exists():
                    status = load(path)
                    statuses.append({"sample": task["sample"], **status})
                    if status.get("status") in {"done", "skipped"}:
                        rows.append(legacy.classify(task, group))
            tp, fp = sum(r["tp"] for r in rows), sum(r["fp"] for r in rows)
            recall = tp / 57
            precision = tp / (tp + fp) if tp + fp else 0
            groups.append({"id": group, "completed": len(rows), "planned": 57, "tp": tp, "fp": fp,
                           "fn_on_completed_tasks": len(rows) - tp,
                           "metrics": {"recall": recall, "precision": precision,
                                       "f1": 2 * recall * precision / (recall + precision) if recall + precision else 0},
                           "statuses": statuses, "rows": rows})
        complete = all(g["completed"] == 57 for g in groups)
        save(OUTPUT / "progress.json", {"revision": REVISION, "updated_at": now(),
                                       "status": "complete" if complete else "paused" if STOP.is_set() else "running_or_incomplete",
                                       "groups": groups})
        lines = ['# Strict information-source ablations', "", 'Only the documentation-free and code-free variants are rerun, with 57 tasks each. Previous independent-regeneration results are retained.', "",
                 'Without documentation: generation and repair see only code with comments and docstrings removed, code paths, and interfaces. Documentation processing is bypassed.',
                 'Without code: generation and repair see only documentation, document constraints, document boundaries, and interfaces. Implementation and static-path analysis are bypassed.',
                 'Neither variant receives benchmark patches, original regression tests, or source traces. Repair receives only restricted execution-status feedback.', "",
                 '| Variant | Completed | Status |', "| --- | ---: | --- |"]
        for g in groups:
            lines.append("| %s | %s/57 | %s |" % (g["id"], g["completed"], 'Complete' if g["completed"] == 57 else 'Paused' if STOP.is_set() else 'Running'))
        lines += ["", 'Initial case budgets, repair rounds, Python versions, and timeouts follow the original 57-task settings. The code-free variant reuses only per-API case counts, not historical tests or path contents.',
                  'Actual model inputs are saved to each task llm_inputs.jsonl. Generated tests, repair rounds, and response caches are retained for resume.',
                  'Coverage uses historical bug-version saved traces; Branch is estimated. Unfinished tasks are not counted as algorithm misses.', "",
                  'Resume: `%s %s`' % (args.runner_python, ROOT / "LANTERN_test/run_strict_ablation.py"),
                  'Pause: `%s %s --pause`' % (args.runner_python, ROOT / "LANTERN_test/run_strict_ablation.py"), ""]
        (OUTPUT / "README.md").write_text("\n".join(lines), encoding="utf-8")
        return complete


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--runtime", type=Path, default=ROOT / ".lantern_runtime/ablation_source_isolation_v2")
    parser.add_argument("--runner-python", type=Path, default=ROOT / ".lantern_runtime/runner-py3.12/bin/python")
    parser.add_argument("--model", default="gpt-5.6")
    parser.add_argument("--task-workers", type=int, default=2)
    parser.add_argument("--llm-workers", type=int, default=4)
    parser.add_argument("--task-timeout", type=int, default=10800)
    parser.add_argument("--samples", nargs="*")
    parser.add_argument("--wait", action="store_true", help="Wait for a running pilot; honor any pause request.")
    parser.add_argument("--pause", action="store_true")
    parser.add_argument("--status", action="store_true")
    args = parser.parse_args()
    OUTPUT.mkdir(parents=True, exist_ok=True)
    if args.pause:
        save(OUTPUT / ".pause", {"requested_at": now()})
        print("Pause requested; completed responses and task checkpoints are preserved.")
        return
    tasks = load(ROOT / "documentation/results/ablation_tasks_57.json")["tasks"]
    if args.status:
        print(json.dumps(load(OUTPUT / "progress.json"), ensure_ascii=False, indent=2))
        return
    selected = [t for t in tasks if not args.samples or t["sample"] in args.samples]
    if args.samples and len(selected) != len(set(args.samples)):
        raise SystemExit("sample outside locked 57 tasks")
    args.runtime.mkdir(parents=True, exist_ok=True)
    with (OUTPUT / ".controller.lock").open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | (0 if args.wait else fcntl.LOCK_NB))
        except BlockingIOError:
            raise SystemExit("The strict-ablation controller is already running.")
        progress_path = OUTPUT / "progress.json"
        if args.wait and ((OUTPUT / ".pause").exists() or (
                progress_path.exists() and load(progress_path).get("status") == "paused")):
            print("Paused; the queued run will not restart experiments.", flush=True)
            return
        (OUTPUT / ".pause").unlink(missing_ok=True)
        signal.signal(signal.SIGINT, stop)
        signal.signal(signal.SIGTERM, stop)
        save(OUTPUT / "controller.json", {"pid": os.getpid(), "started_at": now(), "runtime": str(args.runtime)})
        before_path = OUTPUT / "preserved_result_hashes.json"
        hashes = preserved_hashes()
        if before_path.exists() and load(before_path) != hashes:
            raise RuntimeError("preserved experiment results changed")
        save(before_path, hashes)
        backup = OUTPUT / "previous_statistics"
        backup.mkdir(exist_ok=True)
        for extension in ("md", "csv", "json"):
            path = ROOT / "documentation/results" / ("ablation_statistics." + extension)
            if path.exists() and not (backup / path.name).exists():
                shutil.copy2(path, backup / path.name)
        for project in {t["project"] for t in tasks}:
            REPO_LOCKS[project] = threading.Lock()
        update(tasks, args)
        with ThreadPoolExecutor(max_workers=args.task_workers) as executor:
            futures = [executor.submit(execute, task, args, tasks) for task in selected]
            for future in as_completed(futures):
                future.result()
        complete = update(tasks, args)
        if preserved_hashes() != hashes:
            raise RuntimeError("preserved experiment results changed")
        if complete and not STOP.is_set():
            finish(tasks, args)


def finish(tasks, args):
    """Merge only completed new groups, retaining the previous original scope."""
    if (OUTPUT / "statistics.json").exists():
        return
    spec = importlib.util.spec_from_file_location("_strict_metrics", ROOT / "scripts/calculate_metrics.py")
    calculator = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(calculator)
    progress = load(OUTPUT / "progress.json")
    previous = load(OUTPUT / "previous_statistics/ablation_statistics.json")
    original = load(ROOT / "documentation/results/ablation_original_scope_coverage/coverage_summary.json")
    original_coverage = {g["id"]: g for g in original["groups"]}
    groups = [{"id": "lantern", "model": "gpt-5.5", "completed_tasks": 57, "tp": 56, "fp": 0, "fn": 1,
               "metrics": {"recall": 56 / 57, "precision": 1.0, "f1": 112 / 113},
               "coverage": original_coverage["lantern"]["coverage"], "coverage_tasks": 57,
               "reused_existing_results": True}]
    pairs = [(t["sample"], t["project"]) for t in tasks]
    for group in progress["groups"]:
        coverage = calculator.aggregate_trace_coverage(pairs, OUTPUT / group["id"], args.runtime / "coverage_repos")
        per_task = [{"sample": sample, "coverage": calculator.aggregate_trace_coverage(
            [(sample, project)], OUTPUT / group["id"], args.runtime / "coverage_repos")}
                    for sample, project in pairs]
        group.update({"model": args.model, "completed_tasks": 57, "fn": 57 - group["tp"],
                      "coverage": coverage, "reused_existing_results": False,
                      "coverage_tasks": sum(bool(row["coverage"].get("details", {}).get("resolved_targets")) for row in per_task)})
        save(OUTPUT / group["id"] / "coverage_summary.json", {"coverage": coverage, "tasks": per_task})
        groups.append(group)
    for identifier in legacy.GROUPS:
        group = next(g for g in previous["groups"] if g["id"] == identifier)
        group.update({"coverage": original_coverage[identifier]["coverage"],
                      "coverage_tasks": original_coverage[identifier]["coverage_tasks"],
                      "reused_existing_results": True})
        groups.append(group)
    for group in groups:
        group["metrics"].update({k: group["coverage"][k] for k in ("line_coverage", "branch_coverage", "combined_coverage")})
    value = {"status": "complete", "revision": REVISION, "task_count": 57, "updated_at": now(),
             "newly_executed_task_variant_pairs": 114, "groups": groups,
             "coverage_method": "unchanged aggregate_trace_coverage; bug version saved API traces; Branch estimated",
             "preserved_result_hashes": load(OUTPUT / "preserved_result_hashes.json")}
    save(ROOT / "documentation/results/ablation_statistics.json", value)
    import csv
    keys = ("recall", "precision", "f1", "line_coverage", "branch_coverage", "combined_coverage")
    with (ROOT / "documentation/results/ablation_statistics.csv").open("w", encoding="utf-8-sig", newline="") as stream:
        writer = csv.writer(stream)
        writer.writerow(["variant", "model", "completed_tasks", "coverage_tasks", "TP", "FP", "FN",
                         "Recall", "Precision", "F1", "Line", "Branch", "Combined"])
        for group in groups:
            writer.writerow([group["id"], group["model"], 57, group["coverage_tasks"], group["tp"], group["fp"], group["fn"]]
                            + [round(group["metrics"][k] * 100, 4) if group["metrics"][k] is not None else "" for k in keys])
    lines = ['# Complete method and three ablations', "", 'Fixed 57 tasks. Documentation-free and code-free variants were rerun with strict information isolation; previous independent-regeneration results were retained.', "",
             '| Method | Completed tasks | Coverage tasks | Recall (%) | Precision (%) | F1 (%) | Line (%) | Branch (%) | Combined (%) |',
             "| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |"]
    for group in groups:
        metrics = ["%.2f" % (group["metrics"][k] * 100) if group["metrics"][k] is not None else "—" for k in keys]
        lines.append("| %s | 57/57 | %s/57 | %s |" % (group["id"], group["coverage_tasks"], " | ".join(metrics)))
    lines += ["", 'The documentation-free variant uses implementation without comments or docstrings, code paths, and required interfaces during generation and repair; it bypasses documentation modeling and filtering.',
              'The code-free variant uses documentation, document constraints, document boundaries, and required interfaces during generation and repair; it bypasses implementation and path analysis and reuses only original per-API initial case counts.',
              'Neither variant receives benchmark patches or original regression tests. Execution feedback is restricted to target hits, call counts, and execution phases. Tests may not read implementation, docstrings, or bytecode.',
              'Recall=TP/57, Precision=TP/(TP+FP), and F1 is their harmonic mean. TP requires actual target execution once in each version and a normalized behavior difference; skipped tasks without valid cases count as FN.',
              'All four coverage groups use calculate_metrics.py::aggregate_trace_coverage with saved bug-version target API traces. Line measures executed lines; Branch is estimated from source and per-case line sets; Combined includes the estimate. API scope and deduplication follow the original definitions.',
              'The complete method retains historical GPT-5.5 results; other groups use GPT-5.6. Original independent-regeneration files are unchanged.',
              'New per-task results and actual model inputs are in ablation_source_isolation_v2/; prior statistics are in previous_statistics/.', ""]
    (ROOT / "documentation/results/ablation_statistics.md").write_text("\n".join(lines), encoding="utf-8")
    save(OUTPUT / "statistics.json", value)


if __name__ == "__main__":
    main()
