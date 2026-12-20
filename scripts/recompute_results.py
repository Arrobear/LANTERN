#!/usr/bin/env python3
"""Recompute aggregate statistics from the included summaries, without an API."""

import argparse
import csv
import json
import math
from collections import Counter
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def read_csv(path):
    with path.open(encoding="utf-8-sig", newline="") as stream:
        return list(csv.DictReader(stream))


def read_json(path):
    return json.loads(path.read_text(encoding="utf-8"))


def metrics(tp, denominator, fp):
    recall = tp / denominator if denominator else 0.0
    precision = tp / (tp + fp) if tp + fp else 0.0
    return {"recall_percent": recall * 100, "precision_percent": precision * 100,
            "f1_percent": 200 * recall * precision / (recall + precision) if recall + precision else 0.0}


def coverage(row):
    lc, lt, bc, bt = (int(row[k]) for k in
                      ("covered_lines", "total_lines", "covered_branches", "total_branches"))
    if not (0 <= lc <= lt and 0 <= bc <= bt):
        raise ValueError("Invalid coverage counts")
    return {"line_percent": 100 * lc / lt if lt else None,
            "branch_percent": 100 * bc / bt if bt else None,
            "combined_percent": 100 * (lc + bc) / (lt + bt) if lt + bt else None}


def check_close(actual, expected, tolerance=0.00011):
    if not math.isclose(float(actual), float(expected), abs_tol=tolerance, rel_tol=0):
        raise ValueError(f"Summary mismatch: {actual} != {expected}")


def recompute():
    rq1 = ROOT / "results/rq1"
    tasks = read_csv(rq1 / "tasks.csv")
    samples = {row["sample"] for row in tasks}
    locked = read_json(ROOT / "manifests/rq1_samples.json")
    if len(tasks) != len(samples) or samples != {f"{r['project']}__{r['bug_id']}" for r in locked}:
        raise ValueError("RQ1 task scope mismatch")
    rows = read_csv(rq1 / "lantern_task_summary.csv")
    if len(rows) != len(tasks) or {r["sample"] for r in rows} != samples:
        raise ValueError("RQ1 LANTERN summary scope mismatch")
    counts = {"task_count": len(tasks),
              "final_report_count": sum(int(r["final_report_present"]) for r in rows),
              "nonempty_difference_report_count": sum(int(r["nonempty_difference_report"]) for r in rows),
              "archived_baseline_entries": sum(int(r["baseline_entries"]) for r in rows),
              "tasks_with_recovered_candidates": sum(r["recovered_candidate_count"] != "" for r in rows),
              "additional_recovered_candidates": sum(int(r["recovered_candidate_count"] or 0) for r in rows)}
    saved = read_json(rq1 / "count_summary.json")
    if any(saved[k] != v for k, v in counts.items()):
        raise ValueError("RQ1 count summary mismatch")
    reported = read_csv(rq1 / "reported_metrics.csv")
    by_method = {r["method"]: r for r in reported}
    n, reports, differences = (counts[k] for k in
                              ("task_count", "final_report_count", "nonempty_difference_report_count"))
    lantern = metrics(reports, n, 0)
    lantern["precision_percent"] = differences / reports * 100 if reports else 0.0
    r, p = lantern["recall_percent"], lantern["precision_percent"]
    lantern["f1_percent"] = 2 * r * p / (r + p) if r + p else 0.0
    for key, value in lantern.items():
        check_close(value, by_method["LANTERN"][key], 0.011)
    baseline_recalls = {}
    for method, prefix in (("Pynguin", "pynguin"), ("MuTAP", "mutap_gpt5.5"),
                           ("CoverUp+gpt5.5", "coverup_gpt5.5")):
        detected = sum(r[prefix + "_bug_detected"] == "yes" for r in tasks)
        baseline_recalls[method] = {"detected_tasks": detected, "recall_percent": 100 * detected / n}
        check_close(100 * detected / n, by_method[method]["recall_percent"], 0.011)
    test_rows = read_csv(rq1 / "baseline_test_counts.csv")
    if len(test_rows) != n or {r["sample"] for r in test_rows} != samples:
        raise ValueError("RQ1 baseline count scope mismatch")
    baseline_counts = {prefix: sum(int(r[prefix + "_test_cases"] or 0) for r in test_rows)
                       for prefix in ("pynguin", "mutap_gpt5.5", "coverup_gpt5.5")}

    rq2 = ROOT / "results/rq2"
    locked2 = read_json(ROOT / "manifests/rq2_tasks.json")
    n2 = locked2["task_count"]
    samples2 = {r["sample"] for r in locked2["tasks"]}
    if len(locked2["tasks"]) != len(samples2) or n2 != len(samples2) or not samples2 <= samples:
        raise ValueError("RQ2 task scope mismatch")
    for task in locked2["tasks"]:
        if sum(int(v) for v in task["initial_api_slots"].values()) != task["reference_budget"]["initial_case_slots"]:
            raise ValueError("RQ2 initial budget mismatch: " + task["sample"])
    groups = {}
    for row in read_csv(rq2 / "ablation_summary.csv"):
        tp, fp, fn = (int(row[k]) for k in ("tp", "fp", "fn"))
        if tp + fn != n2:
            raise ValueError("RQ2 detection denominator mismatch")
        current = metrics(tp, n2, fp)
        for key, value in current.items():
            check_close(value, row[key])
        current.update(coverage(row))
        task_file = rq2 / (row["variant"] + "_tasks.csv")
        if task_file.exists():
            task_rows = read_csv(task_file)
            if len(task_rows) != n2 or {r["sample"] for r in task_rows} != samples2:
                raise ValueError("RQ2 variant scope mismatch")
            for key in ("tp", "fp", "fn"):
                if sum(int(r[key]) for r in task_rows) != int(row[key]):
                    raise ValueError("RQ2 per-task detection mismatch")
        groups[row["variant"]] = {"model": row["model"], "tp": tp, "fp": fp, "fn": fn, **current}
    fixed = {r["variant"]: coverage(r) for r in read_csv(rq2 / "fixed_runtime_coverage.csv")}
    rq3 = ROOT / "results/rq3"
    libraries = read_csv(rq3 / "library_summary.csv")
    meta = read_json(rq3 / "glom_metamorphic_summary.json")["summary"]
    if sum(meta[k] for k in ("passes", "violations", "skips", "errors")) != meta["total_checks"]:
        raise ValueError("RQ3 metamorphic summary mismatch")
    issues = read_csv(rq3 / "issue_summary.csv")
    return {"rq1": {"counts": counts, "lantern_detection": lantern,
                    "baseline_detection_recalls": baseline_recalls, "baseline_collected_tests": baseline_counts,
                    "reported_metrics": reported,
                    "coverage_note": "Archived RQ1 coverage and baseline precision are transcribed summaries; raw traces and per-test outcomes are excluded."},
            "rq2": {"task_count": n2, "groups": groups, "fixed_runtime_coverage": fixed,
                    "coverage_note": "Main coverage is a bug-version trace proxy; fixed runtime coverage is a separate measurement."},
            "rq3": {"baseline_entries": sum(int(r["baseline_entries"]) for r in libraries),
                    "recorded_difference_entries": sum(int(r["diff_report_entries"] or 0) for r in libraries),
                    "libraries": libraries, "metamorphic": meta, "public_issues": len(issues),
                    "issue_states": dict(Counter(r["state"] for r in issues)),
                    "accepted_or_fixed": sum(r["accepted_or_fixed"] == "yes" for r in issues)}}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, help="Optional JSON destination")
    args = parser.parse_args()
    data = recompute()
    if args.output:
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
    c = data["rq1"]["counts"]
    print(f"RQ1: {c['task_count']} tasks; {c['final_report_count']} reports; {c['archived_baseline_entries']} baseline entries.")
    print(f"RQ1: {c['additional_recovered_candidates']} additional candidate inputs in {c['tasks_with_recovered_candidates']} tasks (not validated final tests).")
    for variant, values in data["rq2"]["groups"].items():
        print(f"RQ2 {variant}: TP={values['tp']}, FP={values['fp']}, FN={values['fn']}, F1={values['f1_percent']:.2f}%")
    print(f"RQ3: {data['rq3']['baseline_entries']} baseline entries; {data['rq3']['public_issues']} public issue summaries.")
    print("PASS: included scopes, counts and recomputable statistics agree.")


if __name__ == "__main__":
    main()
