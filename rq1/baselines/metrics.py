#!/usr/bin/env python3
"""Independently recompute and render the pandas baseline evaluation report."""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import re
from collections import Counter, defaultdict
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable


METHODS = ("pynguin", "mutap", "coverup")
CASE_KEYS = ("tp", "fn", "fp", "tn", "strict_tp")
COVERAGE_KEYS = (
    "covered_lines",
    "missing_lines",
    "covered_branches",
    "missing_branches",
)


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser()
    parser.add_argument("run_root", type=Path)
    parser.add_argument("--json-out", type=Path)
    parser.add_argument("--markdown-out", type=Path)
    parser.add_argument("--require-complete", action="store_true")
    return parser.parse_args()


def read_json(path: Path) -> Any:
    return json.loads(path.read_text(encoding="utf-8"))


def sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest().upper()


def safe_ratio(numerator: int, denominator: int) -> float | None:
    return numerator / denominator if denominator else None


def f1(precision: float | None, recall: float | None) -> float | None:
    if precision is None or recall is None or not precision + recall:
        return None
    return 2 * precision * recall / (precision + recall)


def selected_records(directory: Path, selected: set[str]) -> list[dict[str, Any]]:
    records = []
    if not directory.is_dir():
        return records
    for path in sorted(directory.glob("*.json")):
        record = read_json(path)
        if record.get("sample") in selected:
            records.append(record)
    return records


def case_totals(record: dict[str, Any]) -> dict[str, int]:
    if "case_totals" in record:
        source = record["case_totals"]
    else:
        source = record.get("classification", {})
    return {key: int(source.get(key, 0)) for key in CASE_KEYS}


def generation_failure_reason(record: dict[str, Any]) -> str:
    generation = record.get("generation", {})
    status = str(generation.get("status"))
    if status != "generation_failed":
        return status
    runs = list(generation.get("runs", [])) + list(generation.get("fallback_runs", []))
    text = "\n".join(
        [str(generation.get("error", ""))]
        + [str(run.get("tail", "")) for run in runs]
    )
    if re.search(
        r"(?:Error code: (?:429|5\d\d)|RateLimitError|InternalServerError|"
        r"APIConnectionError|APITimeoutError|ConnectionPool|Read timed out|"
        r"connection (?:reset|closed)|Bad Gateway)",
        text,
        flags=re.IGNORECASE,
    ):
        return "generation_failed_api_infrastructure"
    if any(bool(run.get("timeout")) for run in runs) or "timed out" in text.lower():
        return "generation_failed_tool_timeout"
    if runs and all(int(run.get("returncode", 1)) == 0 for run in runs):
        return "generation_failed_no_tests_generated"
    if any(int(run.get("returncode", 0)) != 0 for run in runs):
        return "generation_failed_tool_error"
    return "generation_failed_other"


def method_metrics(records: list[dict[str, Any]]) -> dict[str, Any]:
    test_counts: Counter[str] = Counter()
    bug_counts: Counter[str] = Counter()
    for record in records:
        totals = case_totals(record)
        test_counts.update(totals)
        detected = bool(totals["tp"])
        fixed_failed = bool(totals["fp"])
        bug_counts.update(
            {
                "tp": int(detected),
                "fn": int(not detected),
                "fp": int(fixed_failed),
                "tn": int(not fixed_failed),
            }
        )

    precision = safe_ratio(bug_counts["tp"], bug_counts["tp"] + bug_counts["fp"])
    recall = safe_ratio(bug_counts["tp"], bug_counts["tp"] + bug_counts["fn"])
    test_precision = safe_ratio(test_counts["tp"], test_counts["tp"] + test_counts["fp"])
    test_recall = safe_ratio(test_counts["tp"], test_counts["tp"] + test_counts["fn"])
    strict_detected = sum(bool(case_totals(record)["strict_tp"]) for record in records)
    failure_samples: dict[str, list[str]] = defaultdict(list)
    for record in records:
        failure_samples[generation_failure_reason(record)].append(str(record.get("sample")))
    return {
        "completed": len(records),
        "bug_counts": {key: bug_counts[key] for key in ("tp", "fn", "fp", "tn")},
        "precision": precision,
        "recall": recall,
        "f1": f1(precision, recall),
        "strict_detected_bugs": strict_detected,
        "strict_bug_recall": safe_ratio(strict_detected, len(records)),
        "test_cases": test_counts["tp"] + test_counts["fn"],
        "test_counts": {key: test_counts[key] for key in CASE_KEYS},
        "test_precision": test_precision,
        "test_recall": test_recall,
        "test_f1": f1(test_precision, test_recall),
        "invalid_test_cases": sum(
            bool(case.get("classification", {}).get("invalid"))
            for record in records
            for case in record.get("test_cases", [])
        ),
        "generation_status_counts": dict(
            sorted(Counter(str(record.get("generation", {}).get("status")) for record in records).items())
        ),
        "generation_reason_counts": {
            reason: len(samples) for reason, samples in sorted(failure_samples.items())
        },
        "generation_reason_samples": dict(sorted(failure_samples.items())),
    }


def coverage_ratio(counts: dict[str, int], covered: Iterable[str], missing: Iterable[str]) -> float | None:
    covered_count = sum(counts[key] for key in covered)
    total = covered_count + sum(counts[key] for key in missing)
    return safe_ratio(covered_count, total)


def coverage_metrics(counts: dict[str, int]) -> dict[str, float | None]:
    return {
        "line": coverage_ratio(counts, ("covered_lines",), ("missing_lines",)),
        "branch": coverage_ratio(counts, ("covered_branches",), ("missing_branches",)),
        "combined": coverage_ratio(
            counts,
            ("covered_lines", "covered_branches"),
            ("missing_lines", "missing_branches"),
        ),
    }


def zero_counts(files: list[dict[str, Any]]) -> dict[str, int]:
    return {
        "covered_lines": 0,
        "missing_lines": sum(int(item.get("covered_lines", 0)) + int(item.get("missing_lines", 0)) for item in files),
        "covered_branches": 0,
        "missing_branches": sum(
            int(item.get("covered_branches", 0)) + int(item.get("missing_branches", 0)) for item in files
        ),
    }


def coverage_summary(records_by_method: dict[str, list[dict[str, Any]]]) -> dict[str, Any]:
    denominators: dict[str, list[dict[str, Any]]] = {}
    for records in records_by_method.values():
        for record in records:
            if record.get("files"):
                denominators.setdefault(str(record.get("sample")), record["files"])

    output: dict[str, Any] = {}
    for method, records in records_by_method.items():
        counts = {key: 0 for key in COVERAGE_KEYS}
        samples_with_denominator = 0
        zero_filled = 0
        for record in records:
            totals = record.get("totals", {})
            if totals:
                sample_counts = {key: int(totals.get(key, 0)) for key in COVERAGE_KEYS}
            elif denominators.get(str(record.get("sample"))):
                sample_counts = zero_counts(denominators[str(record.get("sample"))])
                zero_filled += 1
            else:
                continue
            samples_with_denominator += 1
            for key in COVERAGE_KEYS:
                counts[key] += sample_counts[key]
        output[method] = {
            "completed": len(records),
            "samples_with_denominator": samples_with_denominator,
            "end_to_end_zero_filled": zero_filled,
            "status_counts": dict(sorted(Counter(str(record.get("status")) for record in records).items())),
            "counts": counts,
            **coverage_metrics(counts),
        }
    return output

