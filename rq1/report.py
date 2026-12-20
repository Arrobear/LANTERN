"""Aggregate selected BugsInPy records across arbitrary run directories."""

import argparse
import json
from collections import Counter
from pathlib import Path

from baselines.metrics import coverage_summary, method_metrics


def read(path):
    return json.loads(path.read_text(encoding="utf-8"))


def build_report(roots, methods=None, duplicates="error", projects=None):
    selected = {}
    for root in roots:
        root = root.resolve()
        for item in read(root / "results/selection.json"):
            project = str(item["project"])
            if projects and project not in projects:
                continue
            sample = f"{project}__{item['bug_id']}"
            if sample in selected and duplicates == "error":
                raise ValueError(f"duplicate sample {sample}; use --duplicates last to prefer the last run")
            selected[sample] = (project, root)
    if not selected:
        raise ValueError("no selected samples")
    if methods is None:
        names = {path.name for root in roots for path in (root / "results").iterdir()
                          if path.is_dir() and any(path.glob("*.json"))
                          and path.name not in {"environment", "coverage", "generated", "logs", "archive"}}
        # Preserve the original denominator fallback order for archived records.
        order = {"pynguin": 0, "mutap": 1, "coverup": 2}
        methods = sorted(names, key=lambda name: (order.get(name.split('_', 1)[0], 3), name))
    if not methods:
        raise ValueError("no method records; pass --methods for a partial report")
    environments, method_records, coverage_records = {}, {}, {}
    for sample, (project, root) in selected.items():
        environment_path = root / "results/environment" / (sample + ".json")
        env = read(environment_path) if environment_path.is_file() else {"sample": sample, "status": "pending"}
        if env.get("sample") != sample:
            raise ValueError(f"sample mismatch in {environment_path}")
        environments[sample] = env
        if env.get("status") != "eligible":
            continue
        for method in methods:
            for target, directory in ((method_records, root / "results" / method),
                                      (coverage_records, root / "results/coverage" / method)):
                path = directory / (sample + ".json")
                if path.is_file():
                    record = read(path)
                    if record.get("sample") != sample:
                        raise ValueError(f"sample mismatch in {path}")
                    target[method, sample] = record

    def aggregate(samples):
        envs = [environments[sample] for sample in samples]
        eligible = sum(item.get("status") == "eligible" for item in envs)
        pending = sum(item.get("status") == "pending" for item in envs)
        coverage = coverage_summary({method: [coverage_records[method, sample] for sample in samples
                                             if (method, sample) in coverage_records] for method in methods})
        metrics = {method: method_metrics([method_records[method, sample] for sample in samples
                                          if (method, sample) in method_records]) for method in methods}
        complete = not pending and all(metrics[m]["completed"] == eligible
                                       and coverage[m]["samples_with_denominator"] == eligible for m in methods)
        return {"samples": {"selected": len(samples), "attempted": len(samples) - pending,
                            "eligible": eligible, "skipped": len(samples) - pending - eligible,
                            "pending": pending, "environment_status_counts": dict(Counter(e.get("status") for e in envs))},
                "methods": metrics, "coverage": coverage, "complete": complete}

    by_project = {project: aggregate([s for s, (p, _) in selected.items() if p == project])
                  for project in sorted({p for p, _ in selected.values()})}
    return {"runs": [str(root.resolve()) for root in roots], "methods": methods,
            "duplicate_policy": duplicates, "projects": by_project, "combined": aggregate(list(selected))}


def write_report(report, output):
    output.mkdir(parents=True, exist_ok=True)
    (output / "report.json").write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
    lines = ["| Project | Method | Selected | Eligible | Completed | P | R | F1 | Line | Branch | Combined |",
             "|---|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|"]
    def percent(value):
        return "-" if value is None else f"{value * 100:.2f}%"
    for project, source in [*report["projects"].items(), ("Total", report["combined"])]:
        for method, metric in source["methods"].items():
            cov = source["coverage"][method]
            values = [metric[k] for k in ("precision", "recall", "f1")] + [cov[k] for k in ("line", "branch", "combined")]
            lines.append(f"| {project} | {method} | {source['samples']['selected']} | {source['samples']['eligible']} | "
                         f"{metric['completed']} | " + " | ".join(percent(value) for value in values) + " |")
    (output / "report.md").write_text("\n".join(lines) + "\n", encoding="utf-8")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--runs", type=Path, nargs="+", required=True)
    parser.add_argument("--methods", nargs="+")
    parser.add_argument("--projects", nargs="+")
    parser.add_argument("--duplicates", choices=("error", "last"), default="error")
    parser.add_argument("--output-dir", type=Path, required=True)
    parser.add_argument("--require-complete", action="store_true")
    args = parser.parse_args()
    report = build_report(args.runs, args.methods, args.duplicates, args.projects)
    write_report(report, args.output_dir)
    print(json.dumps({"complete": report["combined"]["complete"], "samples": report["combined"]["samples"]}))
    return 2 if args.require_complete and not report["combined"]["complete"] else 0
