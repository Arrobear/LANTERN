#!/usr/bin/env python3
"""Run locked RQ1/RQ2 experiments in a separate working directory."""

import argparse
import importlib.util
import json
import os
import re
import shutil
import subprocess
import sys
from collections import defaultdict
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
DOC_DIRS = ("api_guards", "api_input", "api_src_code", "arg_boundary", "arg_combinations",
            "arg_space", "conditions", "error_combinations", "lib_api", "test_cases", "dl_lib", "results")


def load(path):
    return json.loads(path.read_text(encoding="utf-8"))


def save(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value, indent=2) + "\n", encoding="utf-8")


def prepare(root):
    marker = root / "replication_work.json"
    if root.exists():
        if not marker.is_file():
            raise ValueError("Use a new work directory or a directory created by this script")
        return
    root.mkdir(parents=True)
    shutil.copytree(ROOT / "LANTERN_test", root / "LANTERN_test")
    shutil.copy2(ROOT / "requirements-runner.txt", root / "LANTERN_test/requirements-runner.txt")
    shutil.copytree(ROOT / "documentation/database", root / "documentation/database")
    for name in DOC_DIRS:
        (root / "documentation" / name).mkdir(parents=True, exist_ok=True)
    (root / "scripts").mkdir()
    shutil.copy2(ROOT / "scripts/calculate_metrics.py", root / "scripts/calculate_metrics.py")
    save(marker, {"format": 1, "purpose": "Independent experiment workspace"})


def run(command, dry=False, env=None):
    print(json.dumps([str(value) for value in command]), flush=True)
    if not dry:
        subprocess.run([str(value) for value in command], env=env, check=True)


def repository_url(project):
    path = ROOT / "documentation/database/BugsInPy/projects" / project / "project.info"
    match = re.search(r'^\s*github_url\s*=\s*["\']([^"\']+)["\']', path.read_text(), re.M)
    if not match:
        raise ValueError("Missing public repository URL: " + project)
    return match.group(1)


def select(tasks, samples):
    if not samples:
        return tasks
    wanted = set(samples)
    selected = [t for t in tasks if f"{t['project']}__{t['bug_id']}" in wanted]
    if len(selected) != len(wanted):
        raise ValueError("Requested sample is outside the locked task scope")
    return selected


def rq1_lantern(args, env):
    tasks = select(load(ROOT / "manifests/rq1_samples.json"), args.samples)
    sys.path.insert(0, str(ROOT / "LANTERN_test"))
    try:
        from run_lantern_batch import parse_lib_file
    finally:
        sys.path.pop(0)
    projects = defaultdict(list)
    for task in tasks:
        projects[task["project"]].append(task["bug_id"])
    env["LANTERN_MODEL"] = args.model or "gpt-5.5"
    for project, ids in projects.items():
        available = {r["bug_id"] for r in parse_lib_file(ROOT / "documentation/database" / (project + ".txt"))}
        job = args.work_dir / "jobs" / project
        if not args.dry_run:
            prepare(job)
        for bug_id in ids:
            if bug_id not in available:
                print(f"SKIP {project}__{bug_id}: no executable target-API metadata", flush=True)
                if not args.dry_run:
                    target = job / "documentation/results" / project / f"{project}_{bug_id}"
                    value = {"status": "skipped", "record": {"bug_id": bug_id},
                             "reason": "No executable target-API metadata"}
                    save(target / "run_manifest.json", value)
                    save(target / "skipped.json", value)
        ids = [bug_id for bug_id in ids if bug_id in available]
        if not ids:
            continue
        task_env = {**env, "LANTERN_ROOT": str(job), "LANTERN_RUNTIME_DIR": str(job / "runtime")}
        run([args.python, job / "LANTERN_test/run_lantern_batch.py", "--lib-file", project + ".txt",
             "--lib-name", project, "--lib-gitname", project, "--repo-url", repository_url(project),
             "--bug-ids", ",".join(map(str, ids)), "--start", "0", "--python", args.python,
             "--test-env-provider", "conda", "--create-conda-envs", "--k", "1",
             "--max-repair-rounds", "8", "--max-paths-per-bug", "16", "--llm-workers", str(args.llm_workers),
             "--case-timeout", "5", "--index-url", "https://pypi.org/simple", "--joern", "never"],
            args.dry_run, task_env)


def rq1_baselines(args, env):
    tasks = select(load(ROOT / "manifests/rq1_samples.json"), args.samples)
    env.update({"RQ1_MODEL": args.model or "gpt-5.5", "RQ1_COVERUP_MODEL": args.model or "gpt-5.5",
                "OPENAI_API_KEY": env.get("LANTERN_API_KEY", ""),
                "OPENAI_BASE_URL": env.get("LANTERN_BASE_URL", "https://api.openai.com/v1")})
    if not args.work_dir.exists() or args.dry_run:
        run([args.python, ROOT / "rq1/rq1.py", "setup", "--root", args.work_dir,
             "--components", "baselines", "--tool-python", "3.10", "--target-python", "3.10"],
            args.dry_run, env)
    elif not (args.work_dir / "setup.json").is_file():
        raise ValueError("Baseline work directory has not been prepared by rq1 setup")
    run([args.work_dir / "tools/runner/bin/python", ROOT / "rq1/rq1.py", "campaign",
         "--root", args.work_dir, "--limit", "100000", "--restrict-selection",
         "--samples", *[f"{t['project']}__{t['bug_id']}" for t in tasks],
         "--methods", "pynguin", "mutap", "coverup", "--model", env["RQ1_MODEL"],
         "--coverup-model", env["RQ1_COVERUP_MODEL"], "--base-url", env["OPENAI_BASE_URL"],
         "--pynguin-budget", "60", "--coverup-timeout", "900", "--environment-python", "3.10"],
        args.dry_run, env)


def rq2(args, env):
    tasks = load(ROOT / "manifests/rq2_tasks.json")["tasks"]
    select(tasks, args.samples)
    runtime = args.work_dir / "runtime"
    if not args.dry_run:
        prepare(args.work_dir)
        results = args.work_dir / "documentation/results"
        save(results / "ablation_tasks_57.json", {"task_count": 57, "tasks": tasks})
        for group in ("independent_regeneration",):
            path = results / group / "experiment_config.json"
            if not path.exists():
                save(path, {"id": group})
        previous = results / "ablation_source_isolation_v2/previous_statistics/ablation_statistics.json"
        if not previous.exists():
            save(previous, load(ROOT / "results/rq2/ablation_summary.json"))
        # Summary-only reference coverage; no original test cases or traces are reused.
        save(results / "ablation_original_scope_coverage/coverage_summary.json",
             load(ROOT / "results/rq2/ablation_summary.json"))
    selected = select(tasks, args.samples)
    for project in sorted({t["project"] for t in selected}):
        mirror = runtime / "repos" / (project + ".git")
        if not mirror.exists():
            if not args.dry_run:
                mirror.parent.mkdir(parents=True, exist_ok=True)
            run(["git", "clone", "--mirror", repository_url(project), mirror], args.dry_run, env)
    common = ["--runtime", runtime, "--runner-python", args.python, "--model", args.model or "gpt-5.6",
              "--task-workers", str(args.task_workers), "--llm-workers", str(args.llm_workers)]
    if args.samples:
        common += ["--samples", *args.samples]
    if args.groups in {"all", "search"}:
        run([args.python, args.work_dir / "LANTERN_test/run_ablation.py", *common], args.dry_run, env)
        if not args.dry_run and not args.samples:
            results = args.work_dir / "documentation/results"
            previous = load(results / "ablation_statistics.json")
            reference = load(ROOT / "results/rq2/ablation_summary.json")
            spec = importlib.util.spec_from_file_location("experiment_metrics", ROOT / "scripts/calculate_metrics.py")
            calculator = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(calculator)
            repos = runtime / "coverage_repos"
            for project in {t["project"] for t in tasks}:
                link = repos / project / ".git"
                link.parent.mkdir(parents=True, exist_ok=True)
                if not link.exists():
                    link.symlink_to(runtime / "repos" / (project + ".git"), target_is_directory=True)
            pairs = [(t["sample"], t["project"]) for t in tasks]
            for group in previous["groups"]:
                group["coverage"] = calculator.aggregate_trace_coverage(pairs, results / group["id"], repos)
                group["coverage_tasks"] = sum(bool(calculator.aggregate_trace_coverage(
                    [pair], results / group["id"], repos)["details"].get("resolved_targets")) for pair in pairs)
            reference["groups"] = [g for g in reference["groups"] if g["id"] == "lantern"] + previous["groups"]
            save(results / "ablation_original_scope_coverage/coverage_summary.json", reference)
            save(results / "ablation_source_isolation_v2/previous_statistics/ablation_statistics.json", previous)
    if args.groups in {"all", "sources"}:
        run([args.python, args.work_dir / "LANTERN_test/run_strict_ablation.py", *common], args.dry_run, env)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("experiment", choices=("rq1-lantern", "rq1-baselines", "rq2"))
    parser.add_argument("--work-dir", type=Path, required=True)
    parser.add_argument("--python", type=Path, default=Path(sys.executable))
    parser.add_argument("--model", help="Defaults to GPT-5.5 for RQ1 and GPT-5.6 for RQ2")
    parser.add_argument("--samples", nargs="+", help="Optional project__bug_id subset")
    parser.add_argument("--groups", choices=("all", "search", "sources"), default="all")
    parser.add_argument("--task-workers", type=int, default=2)
    parser.add_argument("--llm-workers", type=int, default=4)
    parser.add_argument("--dry-run", action="store_true", help="Show commands without running or writing files")
    args = parser.parse_args()
    args.work_dir = args.work_dir.expanduser().resolve()
    args.python = args.python.expanduser().resolve()
    if args.work_dir == ROOT or args.work_dir in ROOT.parents:
        parser.error("Work directory must be separate from the package root")
    if min(args.task_workers, args.llm_workers) < 1:
        parser.error("Worker counts must be positive")
    env = os.environ.copy()
    env.update({"PYTHONDONTWRITEBYTECODE": "1", "PYTHONHASHSEED": "0", "MPLBACKEND": "Agg"})
    if not args.dry_run and not env.get("LANTERN_API_KEY"):
        parser.error("Set LANTERN_API_KEY before running an experiment")
    {"rq1-lantern": rq1_lantern, "rq1-baselines": rq1_baselines, "rq2": rq2}[args.experiment](args, env)


if __name__ == "__main__":
    main()
