"""Extract per-sample records into a temporary directory and recompute metrics."""

import argparse
import inspect
import tarfile
import tempfile
import zipfile
from pathlib import Path

from report import build_report, write_report


def safe_extract(archive, destination):
    destination = destination.resolve()
    def check(name):
        target = (destination / name).resolve()
        if target != destination and destination not in target.parents:
            raise ValueError(f"archive path escapes destination: {name}")
    if zipfile.is_zipfile(archive):
        with zipfile.ZipFile(archive) as stream:
            for item in stream.infolist():
                check(item.filename)
                if (item.external_attr >> 16) & 0o170000 == 0o120000:
                    raise ValueError("archive symlinks are not accepted")
            stream.extractall(destination)
    else:
        with tarfile.open(archive) as stream:
            for item in stream.getmembers():
                check(item.name)
                if not (item.isfile() or item.isdir()):
                    raise ValueError("archive links and special files are not accepted")
            options = {"filter": "data"} if "filter" in inspect.signature(stream.extractall).parameters else {}
            stream.extractall(destination, **options)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--archive", type=Path, required=True)
    parser.add_argument("--output-dir", type=Path, required=True)
    parser.add_argument("--methods", nargs="+")
    parser.add_argument("--projects", nargs="+")
    parser.add_argument("--duplicates", choices=("error", "last"), default="error")
    args = parser.parse_args()
    with tempfile.TemporaryDirectory(prefix="rq1-recompute-") as temp:
        destination = Path(temp)
        safe_extract(args.archive, destination)
        roots = sorted({p.parent.parent for p in destination.rglob("selection.json") if p.parent.name == "results"})
        if not roots:
            raise ValueError("archive contains no results/selection.json")
        report = build_report(roots, args.methods, args.duplicates, args.projects)
        write_report(report, args.output_dir)
        print(f"Recomputed {len(roots)} runs; complete={report['combined']['complete']}")
        return 0 if report["combined"]["complete"] else 2
