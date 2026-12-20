#!/usr/bin/env python3
"""Combine project-isolated RQ1 outputs and calculate one 335-task report."""

import argparse
import json
import tempfile
from pathlib import Path

import calculate_metrics as calculator

ROOT = Path(__file__).resolve().parents[1]


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--work-dir", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    work = args.work_dir.resolve()
    locked = json.loads((ROOT / "manifests/rq1_samples.json").read_text())
    pairs = [(f"{t['project']}__{t['bug_id']}", t["project"]) for t in locked]
    projects = sorted({t["project"] for t in locked})
    if not (work / "jobs").is_dir():
        raise SystemExit("No project jobs found in the work directory")
    with tempfile.TemporaryDirectory(prefix="lantern-summary-") as temporary:
        root = Path(temporary)
        results, repos = root / "results", root / "repos"
        results.mkdir()
        repos.mkdir()
        for project in projects:
            doc = work / "jobs" / project / "documentation"
            directory = doc / "results" / project
            if directory.is_dir():
                (results / project).symlink_to(directory, target_is_directory=True)
            repository = doc / "dl_lib" / project
            if repository.is_dir():
                (repos / project).symlink_to(repository, target_is_directory=True)
        detection = calculator.calculate_detection_metrics(pairs, results)
        paths = calculator.calculate_path_coverage(pairs, results)
        native = calculator.find_slipcover_reports(pairs, results)
        cov = calculator.aggregate_slipcover(native) if native else calculator.aggregate_trace_coverage(pairs, results, repos)
        # Diagnostics should refer to the experiment scope, not ephemeral paths.
        detection["invalid_report_count"] = len(detection.pop("invalid_reports"))
        data = {"task_scope": "Locked RQ1 335 tasks", "detection": detection, "path_coverage": paths, "coverage": cov}
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
    print(f"Wrote {args.output}; reports={detection['recall_count']}/{detection['task_count']}")


if __name__ == "__main__":
    main()
