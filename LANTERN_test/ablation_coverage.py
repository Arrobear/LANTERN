"""Coverage from actual per-frame line arcs, using coverage.py's branch parser.

Run under the exact target Python. This does not infer executed branches from
an unordered set of lines: arcs are recorded by test_executor at runtime.
"""

import argparse
import json
from pathlib import Path

from coverage.parser import PythonParser


def measure(scopes, observations):
    files = {}
    parsers = {}
    for scope in scopes:
        filename = scope["file"]
        if filename not in parsers:
            parser = PythonParser(filename=filename)
            parser.parse_source()
            parsers[filename] = parser
        parser = parsers[filename]
        start, end = scope["start_line"], scope["end_line"]
        lines = {line for line in parser.statements if start < line <= end}
        arcs = set(parser.arcs())
        by_start = {}
        for left, right in arcs:
            if left in lines:
                by_start.setdefault(left, set()).add(right)
        branches = {(left, right) for left, destinations in by_start.items()
                    if len(destinations) > 1 for right in destinations}
        entry = files.setdefault(filename, {"lines": set(), "branches": set(),
                                             "executed_lines": set(), "executed_arcs": set()})
        entry["lines"].update(lines)
        entry["branches"].update(branches)
        for observation in observations.get(scope["api_name"], []):
            trace = observation.get("target_trace") or {}
            entry["executed_lines"].update(trace.get("executed_lines") or [])
            entry["executed_arcs"].update(tuple(arc) for arc in trace.get("executed_arcs") or [])
    result = {}
    for filename, entry in files.items():
        executed_lines = entry["lines"] & entry["executed_lines"]
        executed_branches = entry["branches"] & entry["executed_arcs"]
        result[filename] = {"executed_lines": sorted(executed_lines),
                            "missing_lines": sorted(entry["lines"] - executed_lines),
                            "executed_branches": sorted(executed_branches),
                            "missing_branches": sorted(entry["branches"] - executed_branches)}
    lc = sum(len(f["executed_lines"]) for f in result.values())
    lt = lc + sum(len(f["missing_lines"]) for f in result.values())
    bc = sum(len(f["executed_branches"]) for f in result.values())
    bt = bc + sum(len(f["missing_branches"]) for f in result.values())
    return {"method": "runtime-frame-line-arcs/coverage.py-5.5-parser", "version": "fixed",
            "scope": "target API bodies; union within each task", "files": result,
            "counts": {"covered_lines": lc, "total_lines": lt,
                       "covered_branches": bc, "total_branches": bt},
            "line_coverage": float(lc) / lt if lt else None,
            "branch_coverage": float(bc) / bt if bt else None,
            "combined_coverage": float(lc + bc) / (lt + bt) if lt + bt else None}


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--scopes", required=True)
    parser.add_argument("--observations", required=True)
    parser.add_argument("--output", required=True)
    args = parser.parse_args()
    scopes = json.loads(Path(args.scopes).read_text())
    observations = json.loads(Path(args.observations).read_text())
    output = measure(scopes, observations)
    Path(args.output).write_text(json.dumps(output, ensure_ascii=False, indent=2), encoding="utf-8")


if __name__ == "__main__":
    main()
