#!/usr/bin/env python3
"""Download pinned public sources and normalize their archive layout."""

import argparse
import hashlib
import io
import json
import urllib.request
import zipfile
from pathlib import Path, PurePosixPath

ROOT = Path(__file__).resolve().parents[1]
SOURCES = {
    "CoverUp_d9ca25b.zip": ("plasma-umass/coverup", "d9ca25b9282621d2779560f2be397ab0683a6733"),
    "Pynguin_v0.17.0.zip": ("se2p/pynguin", "9ccbdc170b7268013b31bca613f638b52b18d089"),
    "SlipCover_6a7a972.zip": ("plasma-umass/slipcover", "6a7a972021ec393a8f9d487cc486a28e679ce98b"),
    "Tests4Py_3e2328f.zip": ("smythi93/Tests4Py", "3e2328f95ff3934f9d4cc48d3053ac89cc3e1797"),
}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--destination", type=Path, default=ROOT / "rq1/third_party")
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args()
    if not args.dry_run:
        args.destination.mkdir(parents=True, exist_ok=True)
    records = {}
    for name, (repo, commit) in SOURCES.items():
        url = f"https://codeload.github.com/{repo}/zip/{commit}"
        print(f"{name}: {repo}@{commit}")
        if args.dry_run:
            continue
        target = args.destination / name
        if target.exists():
            raise FileExistsError(f"Archive already exists: {target}")
        request = urllib.request.Request(url, headers={"User-Agent": "replication-package"})
        with urllib.request.urlopen(request, timeout=120) as response:
            payload = response.read()
        with zipfile.ZipFile(io.BytesIO(payload)) as source, zipfile.ZipFile(target, "w", zipfile.ZIP_DEFLATED) as output:
            for entry in source.infolist():
                parts = PurePosixPath(entry.filename).parts
                if entry.is_dir() or len(parts) < 2:
                    continue
                relative = PurePosixPath(*parts[1:])
                if ".." in relative.parts or relative.is_absolute() or (entry.external_attr >> 16) & 0o170000 == 0o120000:
                    raise ValueError("Unexpected archive path or symlink")
                normalized = zipfile.ZipInfo(str(relative), (1980, 1, 1, 0, 0, 0))
                normalized.external_attr = entry.external_attr
                normalized.compress_type = zipfile.ZIP_DEFLATED
                output.writestr(normalized, source.read(entry))
        records[name] = {"repository": repo, "commit": commit, "sha256": hashlib.sha256(target.read_bytes()).hexdigest()}
    if not args.dry_run:
        (args.destination / "download_manifest.json").write_text(json.dumps(records, indent=2) + "\n", encoding="utf-8")


if __name__ == "__main__":
    main()
