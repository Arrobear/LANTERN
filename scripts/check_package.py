#!/usr/bin/env python3
"""Check release files, archive members and optional SHA-256 checksums."""

import argparse
import hashlib
import json
import re
import tarfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
PATTERNS = {
    "non-English CJK text": re.compile(r"[\u3400-\u9fff\uf900-\ufaff]"),
    "credential-like token": re.compile(r"\b(?:sk-|su8-|ghp_|github_pat_)[A-Za-z0-9_-]{16,}|\bAKIA[A-Z0-9]{16}\b|-----BEGIN (?:RSA |EC |OPENSSH )?PRIVATE KEY-----"),
    "personal email": re.compile(r"[\w.+-]+@[\w.-]+\.[A-Za-z]{2,}"),
    "personal filesystem path": re.compile(r"\x2fUsers\x2f[^/\s]+|\x2fhome\x2f[^/\s]+|[A-Za-z]:[\\/]Users[\\/]|\x2fnasdata/"),
    "private API endpoint": re.compile(r"https?://(?:[^/\s]*\.)?(?:su8\.codes|yunshucode\.com)|https?://(?:10\.|192\.168\.|127\.)\d"),
}
EXCLUDED = {"work", ".venv", ".lantern_runtime", "__pycache__", ".git", ".env", ".DS_Store"}
LOCALIZED_DOCS = {"README.zh-CN.md", "NOTICE.zh-CN.md"}


def release_files():
    return sorted(p for p in ROOT.rglob("*") if p.is_file() and
                  not any(part in EXCLUDED for part in p.relative_to(ROOT).parts) and p.suffix != ".pyc")


def inspect_text(name, payload, failures):
    try:
        text = payload.decode("utf-8-sig")
    except UnicodeDecodeError:
        failures.append((name, "not UTF-8 text"))
        return
    for label, pattern in PATTERNS.items():
        if label == "non-English CJK text" and name in LOCALIZED_DOCS:
            continue
        if pattern.search(name) or pattern.search(text):
            failures.append((name, label))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--write-checksums", action="store_true")
    parser.add_argument("--verify-checksums", action="store_true")
    args = parser.parse_args()
    failures = []
    files = release_files()
    members = 0
    for path in files:
        name = str(path.relative_to(ROOT))
        if path.is_symlink():
            failures.append((name, "release symlink"))
        if path.name.endswith(".tar.gz"):
            with tarfile.open(path) as archive:
                for entry in archive.getmembers():
                    members += 1
                    if entry.uname or entry.gname or entry.uid or entry.gid:
                        failures.append((name, "archive identity metadata"))
                    if not entry.isfile() or ".." in Path(entry.name).parts or Path(entry.name).is_absolute():
                        failures.append((name, "unexpected archive member"))
                        continue
                    inspect_text(name + ":" + entry.name, archive.extractfile(entry).read(), failures)
        else:
            inspect_text(name, path.read_bytes(), failures)
    if failures:
        for name, reason in failures:
            print(f"FAIL {name}: {reason}")
        raise SystemExit(1)
    manifest = ROOT / "SHA256SUMS.json"
    checksums = {str(p.relative_to(ROOT)): hashlib.sha256(p.read_bytes()).hexdigest()
                 for p in files if p != manifest}
    if args.verify_checksums:
        recorded = json.loads(manifest.read_text(encoding="utf-8"))
        if recorded != checksums:
            raise SystemExit("FAIL: checksum manifest does not match release files")
    if args.write_checksums:
        manifest.write_text(json.dumps(checksums, indent=2) + "\n", encoding="utf-8")
    print(f"PASS: {len(files)} release files and {members} archive members passed the text and credential-pattern checks.")


if __name__ == "__main__":
    main()
