"""Build and verify a source ZIP from this directory."""

import argparse
import hashlib
import json
import zipfile
from pathlib import Path


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    root = Path(__file__).resolve().parent
    output = args.output.resolve()
    if root in output.parents:
        parser.error("place --output outside the source directory")
    directories = {"baselines", "lantern", "patches", "third_party", "fixtures", "tests"}
    root_files = {"rq1.py", "report.py", "reproduce.py", "runtime_setup.py", "runtime_config.py",
                  "build_zip.py", "README_CN.md", "SOURCES.md", "requirements.txt"}
    files = sorted(path for path in root.rglob("*") if path.is_file()
                   and (path.relative_to(root).parts[0] in directories or path.relative_to(root).as_posix() in root_files)
                   and not any(part in {"__pycache__", ".git", ".venv", ".pytest_cache"} for part in path.parts)
                   and path.name not in {"SHA256SUMS.txt", "SOURCE_MANIFEST.json"})
    content = {path.relative_to(root).as_posix(): path.read_bytes() for path in files}
    manifest = {name: {"bytes": len(data), "sha256": hashlib.sha256(data).hexdigest()} for name, data in content.items()}
    content["SOURCE_MANIFEST.json"] = (json.dumps(manifest, indent=2) + "\n").encode()
    content["SHA256SUMS.txt"] = "".join(hashlib.sha256(data).hexdigest() + "  " + name + "\n"
                                        for name, data in content.items()).encode()
    with zipfile.ZipFile(output, "x", zipfile.ZIP_DEFLATED, compresslevel=9) as stream:
        for name, data in content.items():
            stream.writestr("rq1_linux/" + name, data)
    with zipfile.ZipFile(output) as stream:
        if stream.testzip() is not None:
            raise ValueError("ZIP CRC check failed")
        for name, data in content.items():
            if stream.read("rq1_linux/" + name) != data:
                raise ValueError("ZIP content mismatch: " + name)
    checksum = hashlib.sha256(output.read_bytes()).hexdigest()
    output.with_suffix(".zip.sha256").write_text(checksum + "  " + output.name + "\n", encoding="ascii")
    print(json.dumps({"archive": str(output), "files": len(content), "bytes": output.stat().st_size, "sha256": checksum}))


if __name__ == "__main__":
    main()
