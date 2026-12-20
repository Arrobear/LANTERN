"""Prepare Linux tool environments using bundled source archives."""

import argparse
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

from reproduce import safe_extract


PACKAGE = Path(__file__).resolve().parent


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, required=True)
    parser.add_argument("--components", nargs="+", choices=("baselines", "lantern"), default=["baselines", "lantern"])
    parser.add_argument("--target-python", default="3.10")
    parser.add_argument("--tool-python", default="3.10")
    parser.add_argument("--uv", default=shutil.which("uv"))
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args()
    root = args.root.expanduser().resolve()
    if not args.uv:
        parser.error("uv is required: python -m pip install uv")
    if root.exists():
        parser.error("--root must point to a new directory")
    uv = str(Path(args.uv).resolve())
    operations = []

    def run(command):
        command = [str(value) for value in command]
        operations.append(command)
        print(json.dumps(command), flush=True)
        if not args.dry_run:
            subprocess.run(command, check=True, env=environment)

    environment = os.environ.copy()
    environment.update(UV_PYTHON_INSTALL_DIR=str(root / "tools/python"),
                       UV_CACHE_DIR=str(root / "cache/uv"), UV_LINK_MODE="copy")
    if not args.dry_run:
        if sys.platform != "linux":
            parser.error("setup requires Linux")
        (root / "bin").mkdir(parents=True)
        shutil.copy2(uv, root / "bin/uv")
        safe_extract(PACKAGE / "fixtures/BugsInPy_dataset_snapshot_20260910.tar.gz", root / "dataset")

    downloads = [version for version in dict.fromkeys((args.tool_python, args.target_python))
                 if not Path(version).is_file()]
    if downloads:
        run([uv, "python", "install", *downloads])

    def venv(name, python, packages):
        executable = root / "tools" / name / "bin/python"
        run([uv, "venv", "--seed", "--python", python, executable.parent.parent])
        run([uv, "pip", "install", "--python", executable, *packages])
        if not args.dry_run:
            frozen = subprocess.check_output([uv, "pip", "freeze", "--python", str(executable)], env=environment, text=True)
            (root / f"{name}-requirements.txt").write_text(frozen, encoding="utf-8")
        return executable

    venv("runner", args.tool_python, ["requests>=2.31,<3"])
    for component in dict.fromkeys(args.components):
        source = root / "sources" / f"coverup-{component}"
        if not args.dry_run:
            safe_extract(PACKAGE / "third_party/CoverUp_d9ca25b.zip", source)
            for patch in (PACKAGE / "patches" / component).glob("*.py"):
                shutil.copy2(patch, source / "src/coverup" / patch.name)
        coverup = venv("coverup" if component == "baselines" else "coverup-lantern", args.tool_python,
                       [source, "litellm==1.55.12", "openai>=1.66,<3", "slipcover==1.0.14"])
        run([coverup, "-m", "coverup", "--help"])
        if component == "baselines":
            source = root / "sources/pynguin"
            if not args.dry_run:
                safe_extract(PACKAGE / "third_party/Pynguin_v0.17.0.zip", source)
            venv("pynguin", args.target_python, [source, "bytecode==0.13.0", "setuptools<71"])
        else:
            source = root / "sources/Tests4Py"
            if not args.dry_run:
                safe_extract(PACKAGE / "third_party/Tests4Py_3e2328f.zip", source)
            venv("tests4py", args.tool_python, [source, "openai>=1.66,<3", "pytest", "slipcover==1.0.14"])
            venv("target", args.target_python, ["pytest", "slipcover==1.0.14", "pytest-cleanslate", "pytest-isolate", "pytest-repeat"])
    if not args.dry_run:
        (root / "setup.json").write_text(json.dumps({"components": args.components, "target_python": args.target_python,
                                                     "tool_python": args.tool_python, "commands": operations}, indent=2) + "\n")
    return 0
