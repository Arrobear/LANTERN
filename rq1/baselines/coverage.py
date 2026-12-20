#!/usr/bin/env python3
"""Measure BugsInPy target-module coverage for generated baseline suites."""

from __future__ import annotations

import argparse
import json
import os
import shutil
import statistics
import sys
from collections import Counter
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent))

from baselines.campaign import (
    METHODS,
    atomic_json,
    base_env,
    bug_info,
    build_environment,
    checkout,
    ensure_mirror,
    project_url,
    run,
)


COUNT_KEYS = ("covered_lines", "missing_lines", "covered_branches", "missing_branches")


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Measure BugsInPy coverage with SlipCover.")
    parser.add_argument("--root", type=Path, required=True)
    parser.add_argument(
        "--work-root",
        type=Path,
        default=None,
    )
    parser.add_argument("--methods", nargs="*", choices=METHODS, default=list(METHODS))
    parser.add_argument("--samples", nargs="*", default=[])
    parser.add_argument("--environment-timeout", type=int, default=1200)
    parser.add_argument("--test-timeout", type=int, default=300)
    parser.add_argument("--slipcover-version", default="1.0.14")
    parser.add_argument("--reuse-work", action="store_true")
    parser.add_argument("--mirror-root", type=Path)
    parser.add_argument("--rerun", action="store_true")
    return parser.parse_args()


def ratio(counts: dict[str, int], kinds: tuple[str, ...]) -> float | None:
    covered = sum(counts[f"covered_{kind}"] for kind in kinds)
    total = covered + sum(counts[f"missing_{kind}"] for kind in kinds)
    return covered / total if total else None


def metrics(counts: dict[str, int]) -> dict[str, float | None]:
    return {
        "line": ratio(counts, ("lines",)),
        "branch": ratio(counts, ("branches",)),
        "combined": ratio(counts, ("lines", "branches")),
    }


def target_summaries(report: dict[str, Any], target_files: list[str]) -> list[dict[str, Any]]:
    report_files = report.get("files", {})
    summaries: list[dict[str, Any]] = []
    for target in target_files:
        normalized = target.replace("\\", "/")
        matches = [
            (name, value)
            for name, value in report_files.items()
            if (
                name.replace("\\", "/") == normalized
                or name.replace("\\", "/").endswith("/" + normalized)
            )
        ]
        if len(matches) != 1:
            raise RuntimeError(f"target {normalized!r} matched {len(matches)} report files")
        name, value = matches[0]
        counts = {key: int(value["summary"].get(key, 0)) for key in COUNT_KEYS}
        summaries.append({"target": normalized, "report_file": name, **counts, **metrics(counts)})
    return summaries


def aggregate_files(files: list[dict[str, Any]]) -> dict[str, Any]:
    counts = {key: sum(int(item[key]) for item in files) for key in COUNT_KEYS}
    return {**counts, **metrics(counts)}


def generated_tests(suite: Path) -> list[Path]:
    return sorted(
        path for path in suite.rglob("*.py")
        if path.name.startswith("test") and "__pycache__" not in path.parts
    ) if suite.is_dir() else []


def run_slipcover(
    fixed: Path,
    fixed_env: Path,
    target_files: list[str],
    suite: Path,
    output_dir: Path,
    timeout: int,
) -> dict[str, Any]:
    output_dir.mkdir(parents=True, exist_ok=True)
    tests = generated_tests(suite)
    dummy = output_dir / "test_no_generated_suite.py"
    if not tests:
        dummy.write_text("def test_no_generated_suite():\n    pass\n", encoding="utf-8")
        test_target = dummy
    else:
        test_target = suite

    source_dirs = sorted({str((fixed / target).resolve().parent) for target in target_files})
    report_path = output_dir / "coverage.json"
    python = fixed_env / "bin" / "python"
    command = [
        str(python), "-m", "slipcover", "--branch", "--json",
        "--out", str(report_path), "--source", ",".join(source_dirs),
        "-m", "pytest", "-q", "-c", "/dev/null", "--tb=short", str(test_target),
        "--basetemp", str(output_dir / "pytest-tmp"),
    ]
    execution = run(
        command,
        fixed,
        base_env(fixed_env, fixed),
        timeout,
        output_dir / "execution.log",
    )
    record: dict[str, Any] = {
        "test_files": len(tests),
        "used_dummy": not tests,
        "execution": execution,
        "coverage_json": str(report_path),
    }
    if not report_path.is_file():
        record.update({"status": "coverage_report_missing", "files": [], "totals": {}})
        return record
    try:
        report = json.loads(report_path.read_text(encoding="utf-8"))
        files = target_summaries(report, target_files)
    except Exception as error:
        record.update({"status": "coverage_report_invalid", "error": repr(error), "files": [], "totals": {}})
        return record
    record["status"] = "done" if not execution["timeout"] else "execution_timeout"
    record["files"] = files
    record["totals"] = aggregate_files(files)
    return record


def zero_from_denominator(denominator: dict[str, Any], status: str, error: str = "") -> dict[str, Any]:
    files: list[dict[str, Any]] = []
    for item in denominator.get("files", []):
        counts = {
            "covered_lines": 0,
            "missing_lines": int(item["covered_lines"]) + int(item["missing_lines"]),
            "covered_branches": 0,
            "missing_branches": int(item["covered_branches"]) + int(item["missing_branches"]),
        }
        files.append({"target": item["target"], "report_file": item["report_file"], **counts, **metrics(counts)})
    totals = aggregate_files(files) if files else {}
    return {"status": status, "error": error, "test_files": 0, "files": files, "totals": totals}


def summarize(results_root: Path, methods: list[str]) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "dataset": "BugsInPy",
        "version": "fixed",
        "scope": "changed modules importable in both fixed and buggy versions",
        "formula": "combined=(covered_lines+covered_branches)/(all_lines+all_branches)",
        "methods": {},
    }
    records_by_method = {
        method: [
            json.loads(path.read_text(encoding="utf-8"))
            for path in sorted((results_root / method).glob("*.json"))
        ]
        for method in methods
    }
    denominators: dict[str, list[dict[str, Any]]] = {}
    for records in records_by_method.values():
        for record in records:
            if record.get("files"):
                denominators.setdefault(str(record["sample"]), record["files"])

    for method in methods:
        records = records_by_method[method]
        effective: list[dict[str, Any]] = []
        zero_filled = 0
        for record in records:
            if record.get("totals"):
                effective.append(record)
                continue
            denominator_files = denominators.get(str(record.get("sample")), [])
            if denominator_files:
                effective.append(zero_from_denominator({"files": denominator_files}, str(record.get("status"))))
                zero_filled += 1
        sample_totals = [record["totals"] for record in effective if record.get("totals")]
        files = [item for record in effective for item in record.get("files", [])]
        totals = {key: sum(int(item.get(key, 0)) for item in sample_totals) for key in COUNT_KEYS}
        macro: dict[str, float | None] = {}
        median_module: dict[str, float | None] = {}
        for metric in ("line", "branch", "combined"):
            sample_values = [float(item[metric]) for item in sample_totals if item.get(metric) is not None]
            module_values = [float(item[metric]) for item in files if item.get(metric) is not None]
            macro[metric] = statistics.fmean(sample_values) if sample_values else None
            median_module[metric] = statistics.median(module_values) if module_values else None
        payload["methods"][method] = {
            "samples": len(records),
            "samples_with_denominator": len(sample_totals),
            "target_modules": len(files),
            "status_counts": dict(Counter(str(record.get("status")) for record in records)),
            "end_to_end_zero_filled": zero_filled,
            "overall_micro": metrics(totals),
            "macro_per_bug": macro,
            "median_per_module": median_module,
            "counts": totals,
        }
    atomic_json(results_root / "summary.json", payload)
    return payload


def main() -> int:
    args = parse_args()
    root = args.root.resolve()
    args.work_root = (args.work_root or root / "coverage-work").resolve()
    dataset = root / "dataset" / "BugsInPy"
    results_root = root / "results" / "coverage"
    args.work_root.mkdir(parents=True, exist_ok=True)
    temp_root = args.work_root / "_tmp"
    temp_root.mkdir(parents=True, exist_ok=True)
    os.environ["TMPDIR"] = str(temp_root)
    os.environ["TMP"] = str(temp_root)
    os.environ["TEMP"] = str(temp_root)
    os.environ["UV_CACHE_DIR"] = str(root / "cache" / "uv")
    os.environ["UV_PYTHON_INSTALL_DIR"] = str(root / "tools" / "python")
    os.environ["UV_LINK_MODE"] = "copy"
    if args.mirror_root:
        os.environ["BUGSINPY_FULL_MIRROR_ROOT"] = str(args.mirror_root.resolve())

    selection = json.loads((root / "results" / "selection.json").read_text(encoding="utf-8"))
    eligible: list[tuple[str, int, dict[str, Any]]] = []
    requested = set(args.samples)
    for selected in selection:
        sample = f"{selected['project']}__{selected['bug_id']}"
        if requested and sample not in requested:
            continue
        environment_path = root / "results" / "environment" / f"{sample}.json"
        environment = json.loads(environment_path.read_text(encoding="utf-8"))
        if environment.get("status") == "eligible":
            eligible.append((selected["project"], int(selected["bug_id"]), environment))

    for ordinal, (project, bug_id, environment) in enumerate(eligible, start=1):
        sample = f"{project}__{bug_id}"
        method_paths = {method: results_root / method / f"{sample}.json" for method in args.methods}
        if not args.rerun and all(path.is_file() for path in method_paths.values()):
            print(f"[{ordinal}/{len(eligible)}] resume skip {sample}", flush=True)
            continue

        print(f"[{ordinal}/{len(eligible)}] prepare {sample}", flush=True)
        work = args.work_root / sample
        if not args.reuse_work:
            shutil.rmtree(work, ignore_errors=True)
        fixed = work / "fixed"
        fixed_env = work / "fixed-env"
        build_log = results_root / "logs" / sample / "build"
        bug_dir = dataset / "projects" / project / "bugs" / str(bug_id)
        target_files = [str(module["file"]) for module in environment["modules"]]

        denominator: dict[str, Any] = {}
        try:
            if args.reuse_work and fixed.is_dir() and (fixed_env / "bin" / "python").is_file():
                build = {"reused": True, "work": str(work)}
            else:
                info = bug_info(bug_dir)
                mirror = ensure_mirror(root, project, project_url(dataset / "projects" / project), build_log)
                checkout(mirror, info["fixed_commit_id"], fixed, build_log / "checkout-fixed.log")
                fixed_ok, build = build_environment(
                    root,
                    root / "bin" / "uv",
                    project,
                    bug_dir,
                    fixed,
                    fixed_env,
                    args.environment_timeout,
                    build_log,
                    str(environment.get("runtime_python", "3.10")),
                )
                if not fixed_ok:
                    raise RuntimeError("fixed environment rebuild failed")
            install = run(
                [
                    str(root / "bin" / "uv"), "pip", "install", "--python",
                    str(fixed_env / "bin" / "python"), f"slipcover=={args.slipcover_version}",
                ],
                fixed,
                os.environ.copy(),
                600,
                build_log / "slipcover-install.log",
            )
            if install["returncode"] != 0:
                raise RuntimeError("SlipCover installation failed")

            for method in args.methods:
                output_path = method_paths[method]
                if output_path.is_file() and not args.rerun:
                    continue
                suite = root / "results" / "generated" / method / sample
                print(f"[{ordinal}/{len(eligible)}] {sample} coverage {method}", flush=True)
                record = run_slipcover(
                    fixed,
                    fixed_env,
                    target_files,
                    suite,
                    results_root / "raw" / method / sample,
                    args.test_timeout,
                )
                record.update({
                    "sample": sample,
                    "project": project,
                    "bug_id": bug_id,
                    "method": method,
                    "slipcover_version": args.slipcover_version,
                    "target_files": target_files,
                })
                atomic_json(output_path, record)
                summarize(results_root, list(METHODS))
                totals = record.get("totals", {})
                print(
                    f"[{ordinal}/{len(eligible)}] {sample} {method} "
                    f"status={record['status']} line={totals.get('line')} "
                    f"branch={totals.get('branch')} combined={totals.get('combined')}",
                    flush=True,
                )
        except Exception as error:
            print(f"[{ordinal}/{len(eligible)}] {sample} environment error: {error!r}", flush=True)
            for method, output_path in method_paths.items():
                if output_path.is_file() and not args.rerun:
                    continue
                record = zero_from_denominator(denominator, "environment_rebuild_failed", repr(error))
                record.update({
                    "sample": sample,
                    "project": project,
                    "bug_id": bug_id,
                    "method": method,
                    "slipcover_version": args.slipcover_version,
                    "target_files": target_files,
                })
                atomic_json(output_path, record)
        finally:
            if not args.reuse_work:
                shutil.rmtree(work, ignore_errors=True)
            summarize(results_root, list(METHODS))

    final = summarize(results_root, list(METHODS))
    print(json.dumps(final, indent=2), flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
