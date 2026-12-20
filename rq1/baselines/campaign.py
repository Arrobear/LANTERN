from __future__ import annotations

import argparse
import ast
import difflib
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import time
import traceback
from collections import Counter
from pathlib import Path
from typing import Any

import requests
from runtime_config import save_config


DEFAULT_PROJECTS = (
    "PySnooper", "ansible", "black", "cookiecutter", "fastapi", "httpie",
    "keras", "luigi", "matplotlib", "pandas", "sanic", "scrapy", "spacy",
    "thefuck", "tornado", "tqdm", "youtube-dl",
)
METHODS = ("pynguin", "mutap", "coverup")


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Run paired BugsInPy baseline evaluation.")
    parser.add_argument("--root", type=Path, required=True)
    parser.add_argument("--work-root", type=Path)
    parser.add_argument("--model", default=os.environ.get("RQ1_MODEL"))
    parser.add_argument("--coverup-model", default=os.environ.get("RQ1_COVERUP_MODEL"))
    parser.add_argument("--base-url", default=os.environ.get("OPENAI_BASE_URL"))
    parser.add_argument("--reasoning-effort", default=os.environ.get("OPENAI_REASONING_EFFORT"))
    parser.add_argument("--mirror-root", type=Path)
    parser.add_argument("--limit", type=int, default=20)
    parser.add_argument("--projects", nargs="*", default=None)
    parser.add_argument(
        "--samples",
        nargs="*",
        default=[],
        help="Process only these project__bug_id samples while preserving the full selection manifest.",
    )
    parser.add_argument("--restrict-selection", action="store_true",
                        help="Restrict both execution and report denominator to --samples.")
    parser.add_argument("--methods", nargs="*", choices=METHODS, default=list(METHODS))
    parser.add_argument("--pynguin-budget", type=int, default=60)
    parser.add_argument("--coverup-timeout", type=int, default=900)
    parser.add_argument("--coverup-concurrency", type=int, default=4)
    parser.add_argument("--test-timeout", type=int, default=120)
    parser.add_argument("--environment-timeout", type=int, default=1200)
    parser.add_argument("--max-modules", type=int, default=3)
    parser.add_argument("--environment-python", default="3.10")
    parser.add_argument("--shard-index", type=int, default=0)
    parser.add_argument("--shard-count", type=int, default=1)
    parser.add_argument("--keep-fixed-work", action="store_true")
    parser.add_argument("--reuse-fixed-work", action="store_true")
    parser.add_argument("--retry-excluded", action="store_true")
    parser.add_argument(
        "--retry-status",
        nargs="*",
        default=[],
        choices=(
            "environment_build_failed",
            "no_common_importable_changed_module",
            "ground_truth_validation_failed",
            "orchestrator_error",
        ),
    )
    parser.add_argument("--rerun", action="store_true")
    return parser.parse_args()


def atomic_json(path: Path, value: object) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(path.suffix + f".tmp.{os.getpid()}")
    temporary.write_text(json.dumps(value, indent=2) + "\n", encoding="utf-8")
    temporary.replace(path)


def read_shell_value(path: Path, key: str) -> str:
    pattern = re.compile(rf"^{re.escape(key)}\s*=\s*[\"']?(.*?)[\"']?\s*$")
    for line in path.read_text(encoding="utf-8").splitlines():
        match = pattern.match(line)
        if match:
            return match.group(1)
    return ""


def run(
    command: list[str],
    cwd: Path,
    env: dict[str, str],
    timeout: int,
    log: Path,
) -> dict[str, Any]:
    log.parent.mkdir(parents=True, exist_ok=True)
    started = time.monotonic()
    try:
        completed = subprocess.run(
            command,
            cwd=cwd,
            env=env,
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
        stdout, stderr = completed.stdout, completed.stderr
        returncode: int | None = completed.returncode
        timed_out = False
    except subprocess.TimeoutExpired as error:
        stdout = error.stdout.decode(errors="replace") if isinstance(error.stdout, bytes) else error.stdout or ""
        stderr = error.stderr.decode(errors="replace") if isinstance(error.stderr, bytes) else error.stderr or ""
        returncode = None
        timed_out = True
    elapsed = time.monotonic() - started
    log.write_text(
        stdout + "\n--- STDERR ---\n" + stderr + f"\n--- ELAPSED {elapsed:.3f}s ---\n",
        encoding="utf-8",
        errors="replace",
    )
    return {
        "returncode": returncode,
        "timeout": timed_out,
        "elapsed_seconds": elapsed,
        "log": str(log),
        "tail": (stdout + "\n" + stderr)[-4000:],
    }


def project_url(project_dir: Path) -> str:
    return read_shell_value(project_dir / "project.info", "github_url")


def bug_info(bug_dir: Path) -> dict[str, str]:
    values: dict[str, str] = {}
    for key in ("python_version", "buggy_commit_id", "fixed_commit_id", "test_file", "pythonpath"):
        values[key] = read_shell_value(bug_dir / "bug.info", key)
    return values


def selected_bugs(dataset: Path, projects: list[str], limit: int) -> list[tuple[str, int, Path]]:
    per_project: list[list[tuple[str, int, Path]]] = []
    for project in projects:
        root = dataset / "projects" / project / "bugs"
        if not root.is_dir():
            continue
        bugs = sorted((path for path in root.iterdir() if path.is_dir()), key=lambda path: int(path.name))
        per_project.append([(project, int(path.name), path) for path in bugs])
    selected: list[tuple[str, int, Path]] = []
    depth = 0
    while len(selected) < limit:
        added = False
        for project_bugs in per_project:
            if depth < len(project_bugs):
                selected.append(project_bugs[depth])
                added = True
                if len(selected) == limit:
                    break
        if not added:
            break
        depth += 1
    return selected


def changed_python_files(patch: Path, max_modules: int) -> list[str]:
    files: list[str] = []
    pattern = re.compile(r"^diff --git a/(.+\.py) b/(.+\.py)$")
    for line in patch.read_text(encoding="utf-8", errors="replace").splitlines():
        match = pattern.match(line)
        if not match or match.group(1) != match.group(2):
            continue
        name = match.group(2)
        parts = Path(name).parts
        if any(part.lower() in {"test", "tests", "testing"} for part in parts):
            continue
        if name not in files:
            files.append(name)
    return files[:max_modules]


def module_names(filename: str) -> list[str]:
    path = Path(filename)
    raw_parts = path.parent.parts if path.name == "__init__.py" else path.with_suffix("").parts
    candidates = [raw_parts]
    if raw_parts and raw_parts[0].lower() in {"src", "lib", "python"}:
        candidates.append(raw_parts[1:])
    names: list[str] = []
    for parts in candidates:
        if parts and all(part.isidentifier() for part in parts):
            name = ".".join(parts)
            if name not in names:
                names.append(name)
    return names


def ensure_mirror(root: Path, project: str, url: str, log_dir: Path) -> Path:
    log_dir.mkdir(parents=True, exist_ok=True)
    mirror = root / "repos" / f"{project}.git"
    if mirror.is_dir():
        return mirror
    mirror.parent.mkdir(parents=True, exist_ok=True)
    result = subprocess.run(
        ["git", "init", "--bare", str(mirror)],
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )
    if result.returncode == 0:
        remote = subprocess.run(
            ["git", "-C", str(mirror), "remote", "add", "origin", url],
            capture_output=True,
            text=True,
            timeout=60,
            check=False,
        )
        result.stdout += remote.stdout
        result.stderr += remote.stderr
        result = remote
    (log_dir / "mirror-init.log").write_text(result.stdout + result.stderr, encoding="utf-8")
    if result.returncode != 0:
        raise RuntimeError("repository mirror initialization failed")
    return mirror


def checkout(mirror: Path, commit: str, destination: Path, log: Path) -> None:
    log.parent.mkdir(parents=True, exist_ok=True)
    full_mirror_root = Path(
        os.environ.get(
            "BUGSINPY_FULL_MIRROR_ROOT",
            str(mirror.parent),
        )
    )
    full_mirror = full_mirror_root / mirror.name
    if full_mirror.is_dir():
        cached_resolution = subprocess.run(
            ["git", "-C", str(full_mirror), "rev-parse", "--verify", f"{commit}^{{commit}}"],
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )
        if cached_resolution.returncode == 0:
            mirror = full_mirror
            commit = cached_resolution.stdout.strip()
    present = subprocess.run(
        ["git", "-C", str(mirror), "cat-file", "-e", f"{commit}^{{commit}}"],
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    fetch_output = ""
    if present.returncode != 0:
        origin = subprocess.run(
            ["git", "-C", str(mirror), "remote", "get-url", "origin"],
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        ).stdout.strip()
        sources: list[str] = []
        full_mirror = full_mirror_root / mirror.name
        if full_mirror.is_dir():
            cached_resolution = subprocess.run(
                ["git", "-C", str(full_mirror), "rev-parse", "--verify", f"{commit}^{{commit}}"],
                capture_output=True,
                text=True,
                timeout=30,
                check=False,
            )
            if cached_resolution.returncode == 0:
                commit = cached_resolution.stdout.strip()
            sources.append(str(full_mirror))
        sources.append("origin")
        fetched = None
        for source in sources:
            for attempt in range(3):
                fetched = subprocess.run(
                    ["git", "-C", str(mirror), "fetch", "--depth", "1", source, commit],
                    capture_output=True,
                    text=True,
                    timeout=600,
                    check=False,
                )
                fetch_output += f"\n--- fetch {source} attempt {attempt + 1} ---\n{fetched.stdout}{fetched.stderr}"
                if fetched.returncode == 0:
                    break
                time.sleep(5 * (attempt + 1))
            if fetched is not None and fetched.returncode == 0:
                break
        assert fetched is not None
        if fetched.returncode != 0:
            recovered = False
            for source in sources:
                history = subprocess.run(
                    [
                        "git", "-C", str(mirror), "fetch", "--depth", "5000", "--no-tags",
                        source, "+refs/heads/*:refs/remotes/bugsinpy/*",
                    ],
                    capture_output=True,
                    text=True,
                    timeout=1800,
                    check=False,
                )
                fetch_output += f"\n--- history fallback {source} ---\n{history.stdout}{history.stderr}"
                probe = subprocess.run(
                    ["git", "-C", str(mirror), "cat-file", "-e", f"{commit}^{{commit}}"],
                    capture_output=True,
                    text=True,
                    timeout=30,
                    check=False,
                )
                if probe.returncode == 0:
                    recovered = True
                    break
            if not recovered:
                log.write_text(fetch_output, encoding="utf-8")
                raise RuntimeError(f"commit fetch failed for {commit}")
    resolved = subprocess.run(
        ["git", "-C", str(mirror), "rev-parse", "--verify", f"{commit}^{{commit}}"],
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    if resolved.returncode != 0:
        log.write_text(fetch_output + resolved.stdout + resolved.stderr, encoding="utf-8")
        raise RuntimeError(f"commit resolution failed for {commit}")
    commit = resolved.stdout.strip()
    initialized = subprocess.run(
        ["git", "init", str(destination)],
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    result = initialized
    if initialized.returncode == 0:
        local_fetch = subprocess.run(
            ["git", "-C", str(destination), "fetch", "--depth", "1", str(mirror), commit],
            capture_output=True,
            text=True,
            timeout=300,
            check=False,
        )
        result.stdout += local_fetch.stdout
        result.stderr += local_fetch.stderr
        result = local_fetch
    if result.returncode == 0:
        checked_out = subprocess.run(
            ["git", "-C", str(destination), "checkout", "--detach", "FETCH_HEAD"],
            capture_output=True,
            text=True,
            timeout=120,
            check=False,
        )
        result.stdout += checked_out.stdout
        result.stderr += checked_out.stderr
        result = checked_out
    log.write_text(fetch_output + result.stdout + "\n--- STDERR ---\n" + result.stderr, encoding="utf-8")
    if result.returncode != 0:
        raise RuntimeError(f"checkout failed for {commit}")


def copy_fixed_trigger_tests(fixed: Path, buggy: Path, info: dict[str, str]) -> None:
    for name in filter(None, info.get("test_file", "").split(";")):
        source = fixed / name
        destination = buggy / name
        if source.is_file():
            destination.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(source, destination)


def site_packages(python: Path) -> str:
    completed = subprocess.run(
        [str(python), "-c", "import site; print(site.getsitepackages()[0])"],
        capture_output=True,
        text=True,
        check=True,
    )
    return completed.stdout.strip()


def install_compat_shim(python: Path) -> None:
    destination = Path(site_packages(python)) / "sitecustomize.py"
    destination.write_text(
        "import collections\n"
        "import collections.abc\n"
        "for _name in ('Mapping', 'MutableMapping', 'Sequence', 'MutableSequence', 'Set', 'MutableSet', 'Iterable', 'Iterator', 'Callable'):\n"
        "    if not hasattr(collections, _name):\n"
        "        setattr(collections, _name, getattr(collections.abc, _name))\n",
        encoding="utf-8",
    )


def base_env(venv: Path, workspace: Path) -> dict[str, str]:
    env = os.environ.copy()
    env["PATH"] = str(venv / "bin") + os.pathsep + env.get("PATH", "")
    env["VIRTUAL_ENV"] = str(venv)
    env["PYTHONPATH"] = str(workspace)
    env["PYTEST_DISABLE_PLUGIN_AUTOLOAD"] = "1"
    env["PIP_DISABLE_PIP_VERSION_CHECK"] = "1"
    return env


def metadata_text(path: Path) -> str:
    content = path.read_bytes()
    if content.startswith((b"\xff\xfe", b"\xfe\xff")):
        return content.decode("utf-16")
    return content.decode("utf-8-sig", errors="replace")


def sanitize_requirements(text: str, project: str) -> tuple[list[str], list[str]]:
    aliases = {project.lower().replace("_", "-")}
    if project.lower() == "ansible":
        aliases.add("ansible-base")
    kept: list[str] = []
    removed: list[str] = []
    for line in text.splitlines():
        normalized = line.strip()
        package_match = re.match(r"(?:-e\s+)?git\+.*[#&]egg=([A-Za-z0-9_.-]+)", normalized, flags=re.IGNORECASE)
        if package_match is None:
            package_match = re.match(r"([A-Za-z0-9_.-]+)\s*(?:[<>=!~]|$)", normalized)
        package = package_match.group(1).lower().replace("_", "-") if package_match else ""
        windows_only = {"pywin32", "pypiwin32"}
        if (
            re.match(r"pkg-resources\s*==\s*0\.0\.0$", normalized, flags=re.IGNORECASE)
            or package in aliases
            or (os.name != "nt" and package in windows_only)
        ):
            removed.append(line)
        else:
            kept.append(line)
    return kept, removed


def build_environment(
    root: Path,
    uv: Path,
    project: str,
    bug_dir: Path,
    workspace: Path,
    venv: Path,
    timeout: int,
    log_dir: Path,
    python_version: str,
) -> tuple[bool, dict[str, Any]]:
    result: dict[str, Any] = {}
    create = run(
        [str(uv), "venv", "--seed", "--python", python_version, str(venv)],
        workspace,
        os.environ.copy(),
        300,
        log_dir / "venv.log",
    )
    result["venv"] = create
    if create["returncode"] != 0:
        return False, result
    python = venv / "bin" / "python"
    bootstrap = run(
        [
            str(uv), "pip", "install", "--python", str(python),
            "setuptools==70.3.0", "wheel<0.46", "pip<26",
        ],
        workspace,
        os.environ.copy(),
        300,
        log_dir / "bootstrap.log",
    )
    result["bootstrap"] = bootstrap
    if bootstrap["returncode"] != 0:
        return False, result
    install_compat_shim(python)
    build_env = base_env(venv, workspace)
    if os.environ.get("BUGSINPY_CCACHE"):
        build_env["CCACHE_BASEDIR"] = str(workspace.parent)
        build_env["CCACHE_NOHASHDIR"] = "true"
    if project.lower() == "pandas":
        compiler_dir = workspace / ".bugsinpy-compiler-compat"
        compiler_dir.mkdir(parents=True, exist_ok=True)
        compiler_cache = os.environ.get("BUGSINPY_CCACHE", "")
        for name, variable in (("cc", "CC"), ("c++", "CXX")):
            compiler = os.environ.get(variable) or shutil.which(name)
            if not compiler:
                raise RuntimeError(f"compiler not found: {name}; set {variable}")
            command = shlex.split(compiler_cache) + shlex.split(compiler)
            wrapper = compiler_dir / name
            wrapper.write_text(
                "#!/usr/bin/env bash\n"
                "args=()\n"
                "for arg in \"$@\"; do\n"
                "  [[ \"$arg\" == \"-Werror\" ]] || args+=(\"$arg\")\n"
                "done\n"
                f"exec {shlex.join(command)} \"${{args[@]}}\"\n",
                encoding="utf-8",
            )
            wrapper.chmod(0o755)
        build_env["CC"] = str(compiler_dir / "cc")
        build_env["CXX"] = str(compiler_dir / "c++")
        result["compatibility_repairs"] = ["strip legacy pandas -Werror for modern GCC"]
        if compiler_cache:
            result["compatibility_repairs"].append(f"compiler cache: {compiler_cache}")
    requirements = bug_dir / "requirements.txt"
    result["requirements_missing"] = not requirements.is_file()
    requirements_text = metadata_text(requirements) if requirements.is_file() else ""
    if requirements_text.strip():
        sanitized_requirements = workspace / "bugsinpy_requirements_sanitized.txt"
        kept_requirements, removed_requirements = sanitize_requirements(requirements_text, project)
        result["requirements_removed"] = removed_requirements
        sanitized_requirements.write_text(
            "\n".join(kept_requirements) + "\n",
            encoding="utf-8",
        )
        install = run(
            [str(uv), "pip", "install", "--python", str(python), "-r", str(sanitized_requirements)],
            workspace,
            os.environ.copy(),
            timeout,
            log_dir / "requirements.log",
        )
        result["requirements"] = install
        result["requirements_fallback"] = install["returncode"] != 0
    else:
        result["requirements_fallback"] = False
    setup_script = bug_dir / "setup.sh"
    if setup_script.is_file() and setup_script.read_text(encoding="utf-8", errors="replace").strip():
        staged = workspace / "bugsinpy_setup.sh"
        staged.write_text(
            setup_script.read_text(encoding="utf-8", errors="replace").replace("\r", ""),
            encoding="utf-8",
        )
        setup = run(["bash", str(staged)], workspace, build_env, timeout, log_dir / "setup.log")
        result["setup"] = setup
        result["setup_nonfatal"] = setup["returncode"] != 0
    essentials = run(
        [
            str(uv), "pip", "install", "--python", str(python),
            "pytest==7.4.4", "setuptools==70.3.0", "wheel<0.46",
        ],
        workspace,
        os.environ.copy(),
        300,
        log_dir / "pytest-install.log",
    )
    result["pytest"] = essentials
    if essentials["returncode"] != 0:
        return False, result
    editable_command = [str(uv), "pip", "install", "--python", str(python)]
    if project.lower() == "pandas":
        editable_command.append("--no-build-isolation")
    if not result["requirements_fallback"]:
        editable_command.append("--no-deps")
    editable_command.extend(("-e", str(workspace)))
    editable = run(
        editable_command,
        workspace,
        build_env,
        timeout,
        log_dir / "editable.log",
    )
    result["editable"] = editable
    result["editable_nonfatal"] = editable["returncode"] != 0
    return True, result


def importable_modules(
    uv: Path,
    fixed: Path,
    buggy: Path,
    fixed_env: Path,
    buggy_env: Path,
    files: list[str],
    timeout: int,
    log_dir: Path,
) -> list[tuple[str, str]]:
    valid: list[tuple[str, str]] = []
    package_aliases = {
        "PIL": "Pillow", "yaml": "PyYAML", "cv2": "opencv-python-headless",
        "sklearn": "scikit-learn", "dateutil": "python-dateutil",
    }
    for index, filename in enumerate(files):
        candidates = module_names(filename)
        if not candidates or not (fixed / filename).is_file() or not (buggy / filename).is_file():
            continue
        for candidate_index, module in enumerate(candidates):
            checks: list[dict[str, Any]] = []
            imported = False
            for attempt in range(5):
                checks = []
                for label, workspace, venv in (("fixed", fixed, fixed_env), ("buggy", buggy, buggy_env)):
                    checks.append(
                        run(
                            [str(venv / "bin" / "python"), "-c", f"import {module}"],
                            workspace,
                            base_env(venv, workspace),
                            timeout,
                            log_dir / f"import-{index}-{candidate_index}-{label}-{attempt}.log",
                        )
                    )
                if all(item["returncode"] == 0 for item in checks):
                    valid.append((filename, module))
                    imported = True
                    break
                missing = re.findall(
                    r"ModuleNotFoundError: No module named ['\"]([^'\"]+)",
                    checks[0].get("tail", ""),
                )
                if not missing:
                    break
                top_level = missing[-1].split(".")[0]
                if (fixed / top_level).exists() or (fixed / f"{top_level}.py").exists():
                    break
                package = package_aliases.get(top_level, top_level)
                installs = []
                for label, workspace, venv in (("fixed", fixed, fixed_env), ("buggy", buggy, buggy_env)):
                    installs.append(
                        run(
                            [str(uv), "pip", "install", "--python", str(venv / "bin" / "python"), package],
                            workspace,
                            os.environ.copy(),
                            300,
                            log_dir / f"import-{index}-{candidate_index}-dependency-{attempt}-{label}.log",
                        )
                    )
                if any(item["returncode"] != 0 for item in installs):
                    break
            if imported:
                break
    return valid


def validate_trigger(
    uv: Path,
    bug_dir: Path,
    fixed: Path,
    buggy: Path,
    fixed_env: Path,
    buggy_env: Path,
    timeout: int,
    log_dir: Path,
) -> dict[str, Any]:
    script = bug_dir / "run_test.sh"
    fixed_script = fixed / "bugsinpy_run_test.sh"
    buggy_script = buggy / "bugsinpy_run_test.sh"
    script_text = script.read_text(encoding="utf-8", errors="replace").replace("\r", "")
    script_text = re.sub(r"(?m)^\s*tox\s+", "pytest ", script_text)
    fixed_script.write_text(script_text, encoding="utf-8")
    buggy_script.write_text(script_text, encoding="utf-8")
    fixed_environment = base_env(fixed_env, fixed)
    buggy_environment = base_env(buggy_env, buggy)
    fixed_environment.pop("PYTEST_DISABLE_PLUGIN_AUTOLOAD", None)
    buggy_environment.pop("PYTEST_DISABLE_PLUGIN_AUTOLOAD", None)
    fixed_environment.setdefault("MPLBACKEND", "Agg")
    buggy_environment.setdefault("MPLBACKEND", "Agg")
    repairs: list[str] = []
    fixed_result: dict[str, Any]
    buggy_result: dict[str, Any]
    package_aliases = {"yaml": "PyYAML", "PIL": "Pillow", "cv2": "opencv-python-headless"}
    for attempt in range(11):
        suffix = "" if attempt == 0 else f"-{attempt}"
        fixed_result = run(["bash", str(fixed_script)], fixed, fixed_environment, timeout, log_dir / f"trigger-fixed{suffix}.log")
        buggy_result = run(["bash", str(buggy_script)], buggy, buggy_environment, timeout, log_dir / f"trigger-buggy{suffix}.log")
        fixed_missing = re.findall(r"ModuleNotFoundError: No module named ['\"]([^'\"]+)", fixed_result["tail"])
        buggy_missing = re.findall(r"ModuleNotFoundError: No module named ['\"]([^'\"]+)", buggy_result["tail"])
        named_repairs = {
            "AioHTTPTestCase": "aiohttp",
            "pkg_resources": "setuptools==70.3.0",
        }
        named = next((package for name, package in named_repairs.items() if name in fixed_result["tail"]), None)
        if attempt == 10 or (not fixed_missing and named is None):
            break
        module = fixed_missing[-1].split(".")[0] if fixed_missing else named or ""
        package = named or package_aliases.get(module, module)
        if package in repairs:
            break
        repairs.append(package)
        install_results = []
        for label, workspace, venv in (("fixed", fixed, fixed_env), ("buggy", buggy, buggy_env)):
            install_results.append(
                run(
                    [str(uv), "pip", "install", "--python", str(venv / "bin" / "python"), package],
                    workspace,
                    os.environ.copy(),
                    300,
                    log_dir / f"trigger-dependency-{attempt + 1}-{label}.log",
                )
            )
        if any(item["returncode"] != 0 for item in install_results):
            break
    return {
        "fixed": fixed_result,
        "buggy": buggy_result,
        "dependency_repairs": repairs,
        "valid": fixed_result["returncode"] == 0 and buggy_result["returncode"] not in (0, None),
    }


def gather_tests(source: Path, destination: Path) -> int:
    destination.mkdir(parents=True, exist_ok=True)
    count = 0
    for test in sorted(source.rglob("test*.py")):
        shutil.copy2(test, destination / f"test_{count:03d}_{test.name}")
        count += 1
    return count


def snapshot_modules(workspace: Path, modules: list[tuple[str, str]]) -> dict[Path, bytes]:
    return {
        workspace / filename: (workspace / filename).read_bytes()
        for filename, _ in modules
        if (workspace / filename).is_file()
    }


def restore_modules(snapshot: dict[Path, bytes]) -> None:
    for path, content in snapshot.items():
        path.write_bytes(content)


def generate_pynguin(
    root: Path,
    fixed: Path,
    fixed_env: Path,
    modules: list[tuple[str, str]],
    suite: Path,
    budget: int,
    log_dir: Path,
) -> dict[str, Any]:
    pandas_tool = root / "tools" / "pynguin-py38" / "bin" / "python"
    tool_python = pandas_tool if pandas_tool.is_file() else root / "tools" / "pynguin" / "bin" / "python"
    env = os.environ.copy()
    env["PYNGUIN_DANGER_AWARE"] = "1"
    env["PYTHONPATH"] = os.pathsep.join((str(fixed), site_packages(fixed_env / "bin" / "python")))
    generated_root = suite.parent / f".{suite.name}-pynguin-raw"
    shutil.rmtree(generated_root, ignore_errors=True)
    results = []
    fallback_results = []
    for index, (filename, module) in enumerate(modules):
        output = generated_root / "mutation-analysis" / str(index)
        command = [
            str(tool_python), "-m", "pynguin.cli",
            "--project-path", str(fixed),
            "--module-name", module,
            "--output-path", str(output),
            "--algorithm", "DYNAMOSA",
            "--budget", str(budget),
            "--assertion-generation", "MUTATION_ANALYSIS",
            "--seed", "42",
        ]
        original = (fixed / filename).read_bytes()
        try:
            primary = run(command, fixed, env, budget + 180, log_dir / f"generate-{index}.log")
        finally:
            (fixed / filename).write_bytes(original)
        results.append(primary)
        if not list(output.rglob("test*.py")):
            fallback_output = generated_root / "simple" / str(index)
            fallback_command = command.copy()
            fallback_command[fallback_command.index("MUTATION_ANALYSIS")] = "SIMPLE"
            fallback_command[fallback_command.index(str(output))] = str(fallback_output)
            try:
                fallback = run(
                    fallback_command,
                    fixed,
                    env,
                    budget + 180,
                    log_dir / f"generate-{index}-simple-fallback.log",
                )
            finally:
                (fixed / filename).write_bytes(original)
            fallback_results.append(fallback)
    count = gather_tests(generated_root, suite)
    return {
        "status": "done" if count else "generation_failed",
        "test_files": count,
        "assertion_generation": "MUTATION_ANALYSIS",
        "simple_fallbacks": len(fallback_results),
        "runs": results,
        "fallback_runs": fallback_results,
    }


def generate_coverup(
    root: Path,
    fixed: Path,
    fixed_env: Path,
    modules: list[tuple[str, str]],
    suite: Path,
    timeout: int,
    concurrency: int,
    log_dir: Path,
) -> dict[str, Any]:
    suite.mkdir(parents=True, exist_ok=True)
    pandas_tool = root / "tools" / "coverup-pandas" / "bin" / "python"
    tool_python = pandas_tool if pandas_tool.is_file() else root / "tools" / "coverup" / "bin" / "python"
    env = os.environ.copy()
    env["PYTHONPATH"] = str(fixed)
    env["COVERUP_TEST_PYTHON"] = str(fixed_env / "bin" / "python")
    slipcover_install = run(
        [
            str(root / "bin" / "uv"), "pip", "install", "--python",
            str(fixed_env / "bin" / "python"),
            "slipcover==1.0.14",
            "pytest-isolate==0.0.14",
            "pytest-cleanslate==1.0.7",
            "pytest-repeat==0.9.3",
        ],
        fixed,
        os.environ.copy(),
        600,
        log_dir / "slipcover-install.log",
    )
    if slipcover_install["returncode"] != 0:
        return {
            "status": "generation_failed",
            "test_files": 0,
            "error": "SlipCover installation failed in target runtime",
            "slipcover_install": slipcover_install,
        }
    results = []
    for index, (filename, _) in enumerate(modules):
        source = fixed / filename
        package_root: Path | None = None
        candidate = source.parent
        while candidate != fixed and (candidate / "__init__.py").is_file():
            package_root = candidate
            candidate = candidate.parent
        command = [
            str(tool_python), "-m", "coverup",
            "--model", os.environ["RQ1_COVERUP_MODEL"],
            "--prompt", "gpt-v2",
            "--tests-dir", str(suite),
            "--pytest-args", shlex.join(["--rootdir", str(fixed), "-c", os.devnull]),
            "--max-concurrency", str(concurrency),
            "--prefix", f"coverup_{index}",
            "--log-file", str(log_dir / f"coverup-{index}.jsonl"),
        ]
        command.extend(("--package-dir", str((package_root or source.parent).relative_to(fixed))))
        command.append(filename)
        results.append(run(command, fixed, env, timeout, log_dir / f"generate-{index}.log"))
    count = len(list(suite.rglob("test*.py")))
    return {
        "status": "done" if count else "generation_failed",
        "test_files": count,
        "runs": results,
        "target_test_python": str(fixed_env / "bin" / "python"),
    }


def response_text(payload: dict[str, Any]) -> str:
    if isinstance(payload.get("output_text"), str):
        return payload["output_text"]
    chunks: list[str] = []
    for item in payload.get("output", []):
        for content in item.get("content", []):
            text = content.get("text")
            if isinstance(text, str):
                chunks.append(text)
    return "\n".join(chunks)


def call_model(prompt: str) -> str:
    base = os.environ.get("OPENAI_BASE_URL", "").rstrip("/")
    key = os.environ.get("OPENAI_API_KEY", "")
    if not base or not key:
        raise RuntimeError("OPENAI_BASE_URL/OPENAI_API_KEY missing")
    endpoint = base + "/responses"
    payload = {"model": os.environ["RQ1_MODEL"], "input": prompt, "store": False}
    if effort := os.environ.get("OPENAI_REASONING_EFFORT"):
        payload["reasoning"] = {"effort": effort}
    response = requests.post(
        endpoint,
        headers={
            "Authorization": f"Bearer {key}",
            "Content-Type": "application/json",
            "User-Agent": "OpenAI/Python",
        },
        json=payload,
        timeout=600,
    )
    response.raise_for_status()
    text = response_text(response.json()).strip()
    if not text:
        raise RuntimeError("empty model response")
    return text


def code_only(text: str) -> str:
    match = re.search(r"```(?:python)?\s*(.*?)```", text, flags=re.DOTALL | re.IGNORECASE)
    return (match.group(1) if match else text).strip() + "\n"


def run_suite(workspace: Path, venv: Path, suite: Path, timeout: int, log: Path) -> dict[str, Any]:
    for cache in workspace.rglob("__pycache__"):
        shutil.rmtree(cache, ignore_errors=True)
    return run(
        [str(venv / "bin" / "python"), "-m", "pytest", "-q", "-c", "/dev/null", "--tb=short", str(suite)],
        workspace,
        base_env(venv, workspace),
        timeout,
        log,
    )


def collect_test_nodes(
    workspace: Path,
    venv: Path,
    test_file: Path,
    timeout: int,
    log: Path,
) -> tuple[list[str], dict[str, Any]]:
    result = run(
        [
            str(venv / "bin" / "python"), "-m", "pytest", "--collect-only", "-q",
            "-c", "/dev/null", str(test_file),
        ],
        workspace,
        base_env(venv, workspace),
        timeout,
        log,
    )
    nodes: list[str] = []
    if result["returncode"] == 0:
        collection_output = log.read_text(encoding="utf-8", errors="replace").split("\n--- STDERR ---\n", 1)[0]
        for line in collection_output.splitlines():
            text = line.strip()
            if text.startswith("::"):
                nodes.append(f"{test_file}{text}")
                continue
            match = re.match(r"^.+?\.py::(.+)$", text)
            if match:
                nodes.append(f"{test_file}::{match.group(1)}")
    return nodes, result


def evaluate_test_cases(
    fixed: Path,
    buggy: Path,
    fixed_env: Path,
    buggy_env: Path,
    suite: Path,
    timeout: int,
    log_dir: Path,
) -> list[dict[str, Any]]:
    cases: list[dict[str, Any]] = []
    test_files = sorted(suite.rglob("test*.py"))
    if not test_files:
        return [{
            "id": "<no-generated-test>",
            "fixed": None,
            "buggy": None,
            "classification": classify({"status": "generation_failed"}, None, None),
        }]
    for file_index, test_file in enumerate(test_files):
        nodes, collection = collect_test_nodes(
            fixed, fixed_env, test_file, timeout, log_dir / f"collect-{file_index:03d}.log"
        )
        if not nodes:
            fixed_result = run_suite(
                fixed, fixed_env, test_file, timeout, log_dir / f"case-{file_index:03d}-invalid-fixed.log"
            )
            buggy_result = run_suite(
                buggy, buggy_env, test_file, timeout, log_dir / f"case-{file_index:03d}-invalid-buggy.log"
            )
            cases.append({
                "id": str(test_file),
                "collection": collection,
                "fixed": fixed_result,
                "buggy": buggy_result,
                "classification": classify({"status": "invalid_suite"}, fixed_result, buggy_result),
            })
            continue
        for node_index, node in enumerate(nodes):
            fixed_result = run_suite(
                fixed,
                fixed_env,
                Path(node),
                timeout,
                log_dir / f"case-{file_index:03d}-{node_index:03d}-fixed.log",
            )
            buggy_result = run_suite(
                buggy,
                buggy_env,
                Path(node),
                timeout,
                log_dir / f"case-{file_index:03d}-{node_index:03d}-buggy.log",
            )
            cases.append({
                "id": node,
                "fixed": fixed_result,
                "buggy": buggy_result,
                "classification": classify({"status": "done"}, fixed_result, buggy_result),
            })
    return cases


class Mutator(ast.NodeTransformer):
    def __init__(self, target: int) -> None:
        self.target = target
        self.seen = 0
        self.changed = False

    def candidate(self) -> bool:
        current = self.seen
        self.seen += 1
        if current == self.target:
            self.changed = True
            return True
        return False

    def visit_Compare(self, node: ast.Compare) -> ast.AST:
        self.generic_visit(node)
        replacements = {ast.Eq: ast.NotEq, ast.NotEq: ast.Eq, ast.Lt: ast.LtE, ast.LtE: ast.Lt, ast.Gt: ast.GtE, ast.GtE: ast.Gt}
        if node.ops and type(node.ops[0]) in replacements and self.candidate():
            node.ops[0] = replacements[type(node.ops[0])]()
        return node

    def visit_BinOp(self, node: ast.BinOp) -> ast.AST:
        self.generic_visit(node)
        replacements = {ast.Add: ast.Sub, ast.Sub: ast.Add, ast.Mult: ast.FloorDiv, ast.FloorDiv: ast.Mult}
        if type(node.op) in replacements and self.candidate():
            node.op = replacements[type(node.op)]()
        return node

    def visit_Constant(self, node: ast.Constant) -> ast.AST:
        if isinstance(node.value, bool) and self.candidate():
            return ast.copy_location(ast.Constant(not node.value), node)
        if isinstance(node.value, int) and not isinstance(node.value, bool) and self.candidate():
            return ast.copy_location(ast.Constant(node.value + 1), node)
        return node


def mutation_candidates(source: str, limit: int = 12) -> list[str]:
    candidates: list[str] = []
    for target in range(limit * 4):
        try:
            tree = ast.parse(source)
        except SyntaxError:
            break
        mutator = Mutator(target)
        mutated = mutator.visit(tree)
        if not mutator.changed:
            if target > limit:
                break
            continue
        ast.fix_missing_locations(mutated)
        text = ast.unparse(mutated) + "\n"
        if text != source and text not in candidates:
            candidates.append(text)
        if len(candidates) >= limit:
            break
    return candidates


def generate_mutap(
    fixed: Path,
    fixed_env: Path,
    modules: list[tuple[str, str]],
    suite: Path,
    timeout: int,
    log_dir: Path,
) -> dict[str, Any]:
    suite.mkdir(parents=True, exist_ok=True)
    test_file = suite / "test_mutap_generated.py"
    source_blocks = []
    for filename, module in modules:
        source = (fixed / filename).read_text(encoding="utf-8", errors="replace")
        source_blocks.append(f"# module {module} ({filename})\n{source[:60000]}")
    prompt = """Generate a complete pytest test file for the Python modules below. Import the modules by their stated module names. Create deterministic tests with meaningful assertions derived from the implementation and docstrings. Do not copy the implementation into the test file. Do not use network access. Return only Python code.\n\n""" + "\n\n".join(source_blocks)
    calls = 0
    try:
        test_file.write_text(code_only(call_model(prompt)), encoding="utf-8")
        calls += 1
    except Exception as error:
        return {"status": "generation_failed", "error": str(error), "model_calls": calls}

    validation = run_suite(fixed, fixed_env, suite, timeout, log_dir / "validate-0.log")
    for repair in range(1, 3):
        if validation["returncode"] == 0:
            break
        repair_prompt = f"""Repair this generated pytest file so all tests pass on the correct reference implementation. Preserve useful valid assertions and return the complete replacement Python file only.\n\nTEST FILE:\n{test_file.read_text(encoding='utf-8')[:50000]}\n\nPYTEST OUTPUT:\n{validation['tail']}"""
        try:
            test_file.write_text(code_only(call_model(repair_prompt)), encoding="utf-8")
            calls += 1
        except Exception as error:
            return {"status": "generation_failed", "error": str(error), "model_calls": calls, "validation": validation}
        validation = run_suite(fixed, fixed_env, suite, timeout, log_dir / f"validate-{repair}.log")
    if validation["returncode"] != 0:
        return {"status": "invalid_suite", "model_calls": calls, "validation": validation, "test_files": 1}

    survivors: list[str] = []
    killed = 0
    attempted = 0
    for filename, _ in modules:
        path = fixed / filename
        original = path.read_text(encoding="utf-8", errors="replace")
        for index, mutant in enumerate(mutation_candidates(original)):
            attempted += 1
            path.write_text(mutant, encoding="utf-8")
            result = run_suite(fixed, fixed_env, suite, timeout, log_dir / f"mutant-{attempted:03d}.log")
            path.write_text(original, encoding="utf-8")
            if result["returncode"] == 0:
                diff = "".join(difflib.unified_diff(original.splitlines(True), mutant.splitlines(True), fromfile=filename, tofile=filename + ".mutant"))
                survivors.append(diff[:8000])
            elif result["returncode"] == 1:
                killed += 1
        path.write_text(original, encoding="utf-8")

    if survivors:
        augment_prompt = f"""Improve the pytest file by adding tests that distinguish the correct implementation from the surviving mutants. All tests must pass on the correct implementation. Return the complete replacement Python file only.\n\nCURRENT TEST FILE:\n{test_file.read_text(encoding='utf-8')[:50000]}\n\nSURVIVING MUTANT DIFFS:\n{''.join(survivors[:5])}"""
        try:
            candidate = code_only(call_model(augment_prompt))
            calls += 1
            prior = test_file.read_text(encoding="utf-8")
            test_file.write_text(candidate, encoding="utf-8")
            augmented = run_suite(fixed, fixed_env, suite, timeout, log_dir / "validate-augmented.log")
            if augmented["returncode"] != 0:
                test_file.write_text(prior, encoding="utf-8")
        except Exception as error:
            (log_dir / "augment-error.log").write_text(str(error), encoding="utf-8")

    return {
        "status": "done",
        "test_files": 1,
        "model_calls": calls,
        "mutants_attempted": attempted,
        "mutants_killed_before_augmentation": killed,
        "survivors_before_augmentation": len(survivors),
        "protocol": "MuTAP core-loop adaptation: initial LLM suite, reference repair, first-order AST mutants, survivor-guided augmentation",
    }


def classify(generation: dict[str, Any], fixed: dict[str, Any] | None, buggy: dict[str, Any] | None) -> dict[str, int | bool | str]:
    if generation.get("status") not in {"done", "invalid_suite"} or fixed is None or buggy is None:
        return {"tp": 0, "fn": 1, "fp": 0, "tn": 1, "strict_tp": 0, "invalid": True, "reason": "no_executable_suite"}
    fixed_rc = fixed.get("returncode")
    buggy_rc = buggy.get("returncode")
    fixed_positive = fixed_rc != 0
    buggy_positive = buggy_rc == 1
    invalid = fixed_rc not in (0, 1) or buggy_rc not in (0, 1)
    return {
        "tp": int(buggy_positive),
        "fn": int(not buggy_positive),
        "fp": int(fixed_positive),
        "tn": int(not fixed_positive),
        "strict_tp": int(buggy_positive and fixed_rc == 0),
        "invalid": invalid,
        "reason": "paired_pytest_outcome",
    }


def summarize(root: Path) -> dict[str, Any]:
    payload: dict[str, Any] = {"methods": {}, "environment": {}}
    selection_path = root / "results" / "selection.json"
    selected_samples: set[str] | None = None
    if selection_path.is_file():
        selection = json.loads(selection_path.read_text(encoding="utf-8"))
        selected_samples = {f"{item['project']}__{item['bug_id']}" for item in selection}

    def selected_records(directory: Path) -> list[dict[str, Any]]:
        records = [json.loads(path.read_text(encoding="utf-8")) for path in directory.glob("*.json")]
        if selected_samples is not None:
            records = [record for record in records if record.get("sample") in selected_samples]
        return records

    environment_records = selected_records(root / "results" / "environment")
    payload["environment"] = {
        "attempted": len(environment_records),
        "eligible": sum(item.get("status") == "eligible" for item in environment_records),
        "status_counts": dict(Counter(str(item.get("status")) for item in environment_records)),
    }
    for method in METHODS:
        records = selected_records(root / "results" / method)
        test_totals = Counter()
        bug_totals = Counter()
        for record in records:
            if "case_totals" in record:
                record_totals = {
                    key: int(record["case_totals"].get(key, 0))
                    for key in ("tp", "fn", "fp", "tn", "strict_tp")
                }
            else:
                record_totals = {
                    key: int(record.get("classification", {}).get(key, 0))
                    for key in ("tp", "fn", "fp", "tn", "strict_tp")
                }
            test_totals.update(record_totals)

            buggy_detected = bool(record_totals["tp"])
            fixed_failed = bool(record_totals["fp"])
            bug_totals.update({
                "tp": int(buggy_detected),
                "fn": int(not buggy_detected),
                "fp": int(fixed_failed),
                "tn": int(not fixed_failed),
            })

        bug_precision = (
            bug_totals["tp"] / (bug_totals["tp"] + bug_totals["fp"])
            if bug_totals["tp"] + bug_totals["fp"] else None
        )
        bug_recall = (
            bug_totals["tp"] / (bug_totals["tp"] + bug_totals["fn"])
            if bug_totals["tp"] + bug_totals["fn"] else None
        )
        bug_f1 = (
            2 * bug_precision * bug_recall / (bug_precision + bug_recall)
            if bug_precision is not None and bug_recall is not None and bug_precision + bug_recall else None
        )
        test_precision = (
            test_totals["tp"] / (test_totals["tp"] + test_totals["fp"])
            if test_totals["tp"] + test_totals["fp"] else None
        )
        test_recall = (
            test_totals["tp"] / (test_totals["tp"] + test_totals["fn"])
            if test_totals["tp"] + test_totals["fn"] else None
        )
        test_f1 = (
            2 * test_precision * test_recall / (test_precision + test_recall)
            if test_precision is not None and test_recall is not None and test_precision + test_recall else None
        )
        strict_detected_bugs = sum(
            bool(record.get("strict_bug_detected", record.get("classification", {}).get("strict_tp")))
            for record in records
        )
        payload["methods"][method] = {
            "bugs": len(records),
            "test_cases": test_totals["tp"] + test_totals["fn"],
            "detected_bugs": bug_totals["tp"],
            "bug_recall": bug_recall,
            **dict(bug_totals),
            "precision": bug_precision,
            "recall": bug_recall,
            "f1": bug_f1,
            "strict_detected_bugs": strict_detected_bugs,
            "strict_bug_recall": strict_detected_bugs / len(records) if records else None,
            "test_level": {
                **dict(test_totals),
                "precision": test_precision,
                "recall": test_recall,
                "f1": test_f1,
            },
            "test_hit_rate": test_recall,
            "invalid_test_cases": sum(
                bool(case.get("classification", {}).get("invalid"))
                for record in records
                for case in record.get("test_cases", [])
            ),
            "generation_status_counts": dict(Counter(str(record.get("generation", {}).get("status")) for record in records)),
        }
    atomic_json(root / "results" / "summary.json", payload)
    return payload


def main() -> int:
    args = parse_args()
    if args.shard_count < 1 or not 0 <= args.shard_index < args.shard_count:
        raise SystemExit("--shard-index must be in [0, --shard-count)")
    root = args.root.resolve()
    dataset = root / "dataset" / "BugsInPy"
    if args.projects is None:
        args.projects = sorted(path.name for path in (dataset / "projects").iterdir() if (path / "bugs").is_dir())
    for key, value in (("RQ1_MODEL", args.model), ("RQ1_COVERUP_MODEL", args.coverup_model),
                       ("OPENAI_BASE_URL", args.base_url), ("OPENAI_REASONING_EFFORT", args.reasoning_effort)):
        if value:
            os.environ[key] = value
    if args.base_url:
        os.environ["OPENAI_API_BASE"] = args.base_url
    if args.mirror_root:
        os.environ["BUGSINPY_FULL_MIRROR_ROOT"] = str(args.mirror_root.resolve())
    if "mutap" in args.methods and not args.model:
        raise SystemExit("--model or RQ1_MODEL is required for mutap")
    if "coverup" in args.methods and not args.coverup_model:
        raise SystemExit("--coverup-model or RQ1_COVERUP_MODEL is required for coverup")
    if any(method != "pynguin" for method in args.methods):
        if not args.base_url or not os.environ.get("OPENAI_API_KEY"):
            raise SystemExit("--base-url and OPENAI_API_KEY are required for model generation")
    uv = root / "bin" / "uv"
    work_root = (args.work_root or root / "work").resolve()
    work_root.mkdir(parents=True, exist_ok=True)
    temp_root = work_root / "_tmp" / str(os.getpid())
    temp_root.mkdir(parents=True, exist_ok=True)
    os.environ["TMPDIR"] = str(temp_root)
    os.environ["TMP"] = str(temp_root)
    os.environ["TEMP"] = str(temp_root)
    os.environ["UV_CACHE_DIR"] = str(root / "cache" / "uv")
    os.environ["UV_PYTHON_INSTALL_DIR"] = str(root / "tools" / "python")
    os.environ["PIP_CACHE_DIR"] = str(root / "cache" / "pip")
    os.environ["UV_LINK_MODE"] = "copy"

    all_selected = selected_bugs(dataset, args.projects, args.limit)
    if args.restrict_selection:
        if not args.samples:
            raise SystemExit("--restrict-selection requires --samples")
        requested = set(args.samples)
        known = {f"{p}__{i}" for p, i, _ in all_selected}
        if requested - known:
            raise SystemExit("requested samples are not in the benchmark selection")
        all_selected = [item for item in all_selected if f"{item[0]}__{item[1]}" in requested]
    save_config(root, {"model": args.model, "coverup_model": args.coverup_model,
                       "base_url": args.base_url, "reasoning_effort": args.reasoning_effort,
                       "environment_python": args.environment_python,
                       "selection": [{"project": p, "bug_id": i} for p, i, _ in all_selected]})
    atomic_json(root / "results" / "selection.json", [{"project": p, "bug_id": i} for p, i, _ in all_selected])
    selected = all_selected[args.shard_index::args.shard_count]
    if args.samples:
        requested_samples = set(args.samples)
        known_samples = {f"{project}__{bug_id}" for project, bug_id, _ in all_selected}
        unknown_samples = sorted(requested_samples - known_samples)
        if unknown_samples:
            raise SystemExit(f"requested samples are not in the selection: {unknown_samples}")
        selected = [
            item for item in selected
            if f"{item[0]}__{item[1]}" in requested_samples
        ]
    for ordinal, (project, bug_id, bug_dir) in enumerate(selected, 1):
        sample = f"{project}__{bug_id}"
        env_record_path = root / "results" / "environment" / f"{sample}.json"
        method_paths = {method: root / "results" / method / f"{sample}.json" for method in args.methods}
        prior_environment: dict[str, Any] | None = None
        if (
            args.methods
            and not args.rerun
            and env_record_path.is_file()
            and all(path.is_file() for path in method_paths.values())
        ):
            print(f"[{ordinal}/{len(selected)}] resume skip {sample}", flush=True)
            continue
        if not args.rerun and env_record_path.is_file():
            prior_environment = json.loads(env_record_path.read_text(encoding="utf-8"))
            prior_status = str(prior_environment.get("status"))
            retry_prior = args.retry_excluded or prior_status in args.retry_status
            if not args.methods and not retry_prior:
                print(f"[{ordinal}/{len(selected)}] resume environment skip {sample}: {prior_status}", flush=True)
                summarize(root)
                continue
            if args.methods and not retry_prior and prior_status != "eligible":
                print(f"[{ordinal}/{len(selected)}] resume environment skip {sample}: {prior_environment.get('status')}", flush=True)
                summarize(root)
                continue
        print(f"[{ordinal}/{len(selected)}] prepare {sample}", flush=True)
        work = work_root / sample
        fixed, buggy = work / "fixed", work / "buggy"
        fixed_env, buggy_env = work / "fixed-env", work / "buggy-env"
        reuse_fixed = bool(
            args.reuse_fixed_work
            and prior_environment
            and prior_environment.get("status") == "eligible"
            and fixed.is_dir()
            and (fixed_env / "bin" / "python").is_file()
        )
        if reuse_fixed:
            shutil.rmtree(buggy, ignore_errors=True)
            shutil.rmtree(buggy_env, ignore_errors=True)
        else:
            shutil.rmtree(work, ignore_errors=True)
        log_dir = root / "logs" / sample
        info = bug_info(bug_dir)
        files = changed_python_files(bug_dir / "bug_patch.txt", args.max_modules)
        environment_record: dict[str, Any] = {
            "sample": sample,
            "project": project,
            "bug_id": bug_id,
            "declared_python": info.get("python_version"),
            "runtime_python": args.environment_python,
            "changed_python_files": files,
            "status": "preparing",
        }
        try:
            mirror = ensure_mirror(root, project, project_url(dataset / "projects" / project), log_dir)
            if reuse_fixed:
                fixed_ok = True
                fixed_build = {"reused": True, "work": str(work)}
            else:
                checkout(mirror, info["fixed_commit_id"], fixed, log_dir / "checkout-fixed.log")
                fixed_ok, fixed_build = build_environment(
                    root, uv, project, bug_dir, fixed, fixed_env,
                    args.environment_timeout, log_dir / "fixed-build", args.environment_python,
                )
            checkout(mirror, info["buggy_commit_id"], buggy, log_dir / "checkout-buggy.log")
            copy_fixed_trigger_tests(fixed, buggy, info)
            buggy_ok, buggy_build = build_environment(
                root, uv, project, bug_dir, buggy, buggy_env,
                args.environment_timeout, log_dir / "buggy-build", args.environment_python,
            )
            environment_record["build"] = {"fixed": fixed_build, "buggy": buggy_build}
            if not fixed_ok or not buggy_ok:
                environment_record["status"] = "environment_build_failed"
                atomic_json(env_record_path, environment_record)
                summarize(root)
                print(f"[{ordinal}/{len(selected)}] skip {sample}: environment build", flush=True)
                continue
            modules = importable_modules(uv, fixed, buggy, fixed_env, buggy_env, files, 60, log_dir)
            environment_record["modules"] = [{"file": filename, "module": module} for filename, module in modules]
            if not modules:
                environment_record["status"] = "no_common_importable_changed_module"
                atomic_json(env_record_path, environment_record)
                summarize(root)
                print(f"[{ordinal}/{len(selected)}] skip {sample}: no importable target", flush=True)
                continue
            trigger = validate_trigger(uv, bug_dir, fixed, buggy, fixed_env, buggy_env, args.test_timeout, log_dir)
            environment_record["trigger"] = trigger
            if not trigger["valid"]:
                environment_record["status"] = "ground_truth_validation_failed"
                atomic_json(env_record_path, environment_record)
                summarize(root)
                print(f"[{ordinal}/{len(selected)}] skip {sample}: trigger mismatch", flush=True)
                continue
            environment_record["status"] = "eligible"
            atomic_json(env_record_path, environment_record)

            for method in args.methods:
                path = method_paths[method]
                if path.is_file() and not args.rerun:
                    continue
                suite = root / "results" / "generated" / method / sample
                shutil.rmtree(suite, ignore_errors=True)
                method_log = log_dir / method
                print(f"[{ordinal}/{len(selected)}] {sample} generate {method}", flush=True)
                source_snapshot = snapshot_modules(fixed, modules)
                try:
                    if method == "pynguin":
                        generation = generate_pynguin(root, fixed, fixed_env, modules, suite, args.pynguin_budget, method_log)
                    elif method == "coverup":
                        generation = generate_coverup(
                            root,
                            fixed,
                            fixed_env,
                            modules,
                            suite,
                            args.coverup_timeout,
                            args.coverup_concurrency,
                            method_log,
                        )
                    else:
                        generation = generate_mutap(fixed, fixed_env, modules, suite, args.test_timeout, method_log)
                except Exception as method_error:
                    generation = {
                        "status": "generation_failed",
                        "test_files": 0,
                        "error": repr(method_error),
                        "traceback": traceback.format_exc(),
                    }
                finally:
                    restore_modules(source_snapshot)
                cases = evaluate_test_cases(
                    fixed,
                    buggy,
                    fixed_env,
                    buggy_env,
                    suite,
                    args.test_timeout,
                    method_log / "cases",
                )
                case_totals = Counter()
                for case in cases:
                    case_totals.update({
                        key: int(case["classification"].get(key, 0))
                        for key in ("tp", "fn", "fp", "tn", "strict_tp")
                    })
                record = {
                    "sample": sample,
                    "project": project,
                    "bug_id": bug_id,
                    "method": method,
                    "modules": environment_record["modules"],
                    "generation": generation,
                    "test_cases": cases,
                    "case_totals": dict(case_totals),
                    "strict_bug_detected": bool(case_totals["strict_tp"]),
                }
                atomic_json(path, record)
                summarize(root)
                print(
                    f"[{ordinal}/{len(selected)}] {sample} {method} "
                    f"cases={len(cases)} totals={dict(case_totals)}",
                    flush=True,
                )
        except Exception as error:
            environment_record["status"] = "orchestrator_error"
            environment_record["error"] = repr(error)
            environment_record["traceback"] = traceback.format_exc()
            atomic_json(env_record_path, environment_record)
            summarize(root)
            print(f"[{ordinal}/{len(selected)}] error {sample}: {error!r}", flush=True)
        finally:
            if args.keep_fixed_work and environment_record.get("status") == "eligible":
                shutil.rmtree(buggy, ignore_errors=True)
                shutil.rmtree(buggy_env, ignore_errors=True)
            else:
                shutil.rmtree(work, ignore_errors=True)
    shutil.rmtree(temp_root, ignore_errors=True)
    final = summarize(root)
    print(json.dumps(final, indent=2), flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
