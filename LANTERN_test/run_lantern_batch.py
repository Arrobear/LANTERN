import argparse
import ctypes
import json
import os
import queue
import re
import shlex
import shutil
import subprocess
import sys
import threading
import time
import uuid
from contextlib import contextmanager
from pathlib import Path

from test_environment import (
    DEFAULT_INDEX_URL,
    StrictTestEnvironment,
    TestEnvironmentError,
    assert_exact_python,
    normalize_python_version,
    prepare_requirements,
)


ROOT = Path(os.environ.get("LANTERN_ROOT", str(Path(__file__).resolve().parent.parent))).resolve()
DATABASE_DIR = ROOT / "documentation" / "database"
RESULTS_DIR = ROOT / "documentation" / "results"
LANTERN_DIR = ROOT / "LANTERN_test"
DL_LIB_DIR = ROOT / "documentation" / "dl_lib"
BUGSINPY_DIR = DATABASE_DIR / "BugsInPy" / "projects"
SKIPPED_DIR = DATABASE_DIR / "skipped_entries"
RUNTIME_DIR = Path(os.environ.get("LANTERN_RUNTIME_DIR", str(ROOT / ".lantern_runtime"))).resolve()
JOERN_WORKSPACE = RUNTIME_DIR / "workspace"

JOERN_EXE = ROOT / "joern-cli" / ("joern.bat" if os.name == "nt" else "joern")
if not JOERN_EXE.exists():
    JOERN_EXE = ROOT / "joern-cli" / "bin" / (
        "joern-cli.bat" if os.name == "nt" else "joern-cli"
    )

LIB_FILE = "pandas.txt"
LIB_GITNAME = "pandas"
LIB_NAME = "pandas"
START = 147
END = None
BUG_IDS = []
DEFAULT_K = 1
DEFAULT_MAX_REPAIR_ROUNDS = 8
BASE_PYTHON = Path(os.path.abspath(sys.executable))
DEFAULT_TEST_ENV_PROVIDER = "conda"
DEFAULT_TEST_PYTHON = None
DEFAULT_LLM_WORKERS = 4
DEFAULT_MAX_PATHS_PER_BUG = 16
DEFAULT_CONDA_ENV_ROOT = RUNTIME_DIR / "conda-envs"
DEFAULT_CONDA_ENV_NAME_TEMPLATE = "lantern-py{version}"


def _default_conda_subdir():
    if sys.platform != "darwin" or not hasattr(os, "uname"):
        return None
    return "osx-64" if os.uname().machine == "arm64" else None


DEFAULT_CONDA_SUBDIR = _default_conda_subdir()

# Disabled by default because both options mutate the selected Python environment.
INSTALL_DEPENDENCIES = False
INSTALL_TARGET_PACKAGE = False


INTERMEDIATE_PATTERNS = {
    "api_guards": ["{lib}_api_guards.json"],
    "api_input": ["{lib}_default_inputs_*.json", "{lib}_inputs_*.json"],
    "api_src_code": ["{lib}_api_sources.json"],
    "arg_boundary": ["cut_{lib}_boundary_*.json", "{lib}_boundary_*.json"],
    "arg_combinations": [
        "{lib}_cut_combinations_*.json",
        "{lib}_combinations_*.json",
    ],
    "arg_space": ["{lib}_arg_space_*.json"],
    "error_combinations": ["error_{lib}_combinations.json"],
    "conditions": ["{lib}_conditions.json"],
    "test_cases": ["{lib}_case_*.json"],
}

RESULT_PATTERNS = [
    "{lib}_v1_baseline*.json",
    "{lib}_diff_report*.json",
    "{lib}_recursion_bugs*.json",
    "{lib}_timeout_bugs*.json",
    "{lib}_crash_bugs*.json",
]


def is_admin():
    if os.name != "nt":
        return True
    try:
        return bool(ctypes.windll.shell32.IsUserAnAdmin())
    except (AttributeError, OSError):
        return False


def relaunch_as_admin():
    script = Path(__file__).resolve()
    args = " ".join([f'"{script}"', *[f'"{arg}"' for arg in sys.argv[1:]]])
    result = ctypes.windll.shell32.ShellExecuteW(
        None, "runas", sys.executable, args, str(LANTERN_DIR), 1
    )
    if result <= 32:
        raise RuntimeError(f"Administrator relaunch failed; ShellExecuteW returned: {result}")
    print('Requested administrator relaunch; exiting the current process.')
    sys.exit(0)


def _display_command(command):
    if isinstance(command, str):
        return command
    try:
        return shlex.join(str(part) for part in command)
    except AttributeError:
        return " ".join(shlex.quote(str(part)) for part in command)


def run(command, cwd=None, env=None, check=True, timeout=None):
    print(f"\n>>> {_display_command(command)}", flush=True)
    return subprocess.run(
        command,
        cwd=cwd,
        shell=isinstance(command, str),
        check=check,
        env=env,
        timeout=timeout,
    )


def run_no_check(command, cwd=None, env=None, timeout=None):
    return run(command, cwd=cwd, env=env, check=False, timeout=timeout).returncode == 0


def run_python(script, args=None, cwd=None, env=None, python_executable=BASE_PYTHON):
    command = [str(python_executable), "-u", str(script)]
    if args:
        command.extend(str(arg) for arg in args)
    run(command, cwd=cwd, env=env)


def _conda_command(options):
    configured = getattr(options, "conda_executable", None)
    if configured:
        configured = Path(configured).expanduser()
        if configured.exists():
            return str(configured)
        resolved = shutil.which(str(configured))
        if resolved:
            return resolved
        raise FileNotFoundError(f"Conda executable not found: {configured}")

    executable = os.environ.get("CONDA_EXE") or shutil.which("conda")
    if not executable:
        raise FileNotFoundError(
            'Conda not found. Activate conda or provide --conda-executable.'
        )
    return executable


def _version_template_values(required_version):
    major, minor, patch = normalize_python_version(required_version).split(".")
    return {
        "version": f"{major}.{minor}.{patch}",
        "major": major,
        "minor": minor,
        "patch": patch,
        "major_minor": f"{major}.{minor}",
        "digits": f"{major}{minor}{patch}",
    }


def _conda_env_python(prefix):
    prefix = Path(prefix)
    if os.name == "nt":
        return prefix / "python.exe"
    return prefix / "bin" / "python"


def _conda_env_prefixes(conda_executable):
    try:
        output = subprocess.check_output(
            [conda_executable, "env", "list", "--json"],
            text=True,
            stderr=subprocess.STDOUT,
        )
        data = json.loads(output)
    except (OSError, subprocess.CalledProcessError, json.JSONDecodeError) as error:
        raise TestEnvironmentError(f"Cannot read conda environment list: {error}")
    return [Path(path) for path in data.get("envs", []) if path]


def _matching_conda_python(required_version, options, conda_executable):
    if options.test_python is not None:
        assert_exact_python(options.test_python, required_version)
        return Path(options.test_python).resolve()

    values = _version_template_values(required_version)
    preferred_name = options.conda_env_name_template.format(**values)
    preferred_suffixes = {
        preferred_name,
        "python-%s" % values["version"],
        "py%s" % values["digits"],
        "py%s.%s.%s" % (values["major"], values["minor"], values["patch"]),
        "py%s.%s" % (values["major"], values["minor"]),
    }
    exact_matches = []
    for prefix in _conda_env_prefixes(conda_executable):
        python = _conda_env_python(prefix)
        if not python.exists():
            continue
        try:
            assert_exact_python(python, required_version)
        except TestEnvironmentError:
            continue
        if prefix.name in preferred_suffixes:
            return python.resolve()
        exact_matches.append(python.resolve())

    if exact_matches:
        return exact_matches[0]
    return None


def _create_conda_python(required_version, options, conda_executable):
    if not options.create_conda_envs:
        return None
    values = _version_template_values(required_version)
    env_root = Path(options.conda_env_root).expanduser()
    env_prefix = env_root / ("python-%s" % values["version"])
    python = _conda_env_python(env_prefix)
    if python.exists():
        assert_exact_python(python, required_version)
        return python.resolve()

    env_root.mkdir(parents=True, exist_ok=True)
    command = [
        conda_executable,
        "create",
        "-y",
        "-p",
        str(env_prefix),
        f"python={values['version']}",
        "pip",
    ]
    if options.conda_channel:
        command.extend(["-c", options.conda_channel])
    env = None
    if options.conda_subdir:
        env = {**os.environ, "CONDA_SUBDIR": options.conda_subdir}
    run(command, env=env, timeout=3600)
    assert_exact_python(python, required_version)
    return python.resolve()


def resolve_test_python_for_record(required_version, options):
    if options.test_env_provider != "conda":
        return options.test_env_provider, options.test_python

    conda_executable = _conda_command(options)
    python = _matching_conda_python(required_version, options, conda_executable)
    if python is None:
        python = _create_conda_python(required_version, options, conda_executable)
    if python is None:
        raise TestEnvironmentError(
            'No conda environment with Python %s. Run '
            '`conda create -n %s python=%s pip` or enable --create-conda-envs.'
            % (
                required_version,
                options.conda_env_name_template.format(
                    **_version_template_values(required_version)
                ),
                required_version,
            )
        )
    print(f"Conda Python for {required_version}: {python}")
    return "local", python


def make_base_env():
    cache_dir = RUNTIME_DIR / "cache"
    config_dir = RUNTIME_DIR / "config"
    joern_home = RUNTIME_DIR / "joern"
    for path in (
        RUNTIME_DIR,
        cache_dir,
        config_dir,
        joern_home,
        JOERN_WORKSPACE,
    ):
        path.mkdir(parents=True, exist_ok=True)

    return {
        **os.environ,
        "LANTERN_ROOT": str(ROOT),
        "LANTERN_RUNTIME_DIR": str(RUNTIME_DIR),
        "JOERN_PATH": str(JOERN_EXE),
        "XDG_CACHE_HOME": str(cache_dir),
        "XDG_CONFIG_HOME": str(config_dir),
        "JOERN_HOME": str(joern_home),
    }


def make_runtime_env(repo_dir, lib_name, lib_gitname, joern_project):
    python_paths = [
        str(repo_dir),
        str(repo_dir / "src"),
        str(repo_dir / "lib"),
        str(LANTERN_DIR),
    ]
    existing = os.environ.get("PYTHONPATH")
    if existing:
        python_paths.append(existing)

    env = make_base_env()
    env.update(
        {
            "PYTHONPATH": os.pathsep.join(python_paths),
            "PYTHONDONTWRITEBYTECODE": "1",
            "PYTHONHASHSEED": "0",
            "LANTERN_LIB_NAME": lib_name,
            "LANTERN_LIB_GITNAME": lib_gitname,
            "LANTERN_TARGET_REPO": str(Path(repo_dir).resolve()),
            "LANTERN_JOERN_PROJECT": joern_project,
            "LANTERN_USE_SOURCE_RESOLVER": "1",
        }
    )
    return env


def parse_lib_file(path):
    text = Path(path).read_text(encoding="utf-8")
    records = []

    for block_index, block in enumerate(
        re.split(r"^--------\s*$", text, flags=re.MULTILINE), start=1
    ):
        lines = block.splitlines()
        if not any(line.strip() for line in lines):
            continue

        bug_id = None
        python_version = ""
        bug_hash = None
        fix_hash = None
        apis = []
        in_api_section = False
        invalid = False

        for line in lines:
            stripped = line.strip()
            if not stripped:
                continue

            match = re.match(r"^bug_id:\s*(.+)$", line)
            if match:
                try:
                    bug_id = int(match.group(1).strip())
                except ValueError:
                    print(f"Warning: block {block_index} has a non-integer bug_id; skipped.")
                    invalid = True
                in_api_section = False
                continue

            match = re.match(r"^python_version:\s*(.+)$", line)
            if match:
                python_version = match.group(1).strip()
                in_api_section = False
                continue

            match = re.match(r"^buggy:\s*(.+)$", line)
            if match:
                bug_hash = match.group(1).strip()
                in_api_section = False
                continue

            match = re.match(r"^fixed:\s*(.+)$", line)
            if match:
                fix_hash = match.group(1).strip()
                in_api_section = False
                continue

            if re.match(r"^bug_api:\s*$", line):
                in_api_section = True
                continue

            if in_api_section and stripped != "(none)":
                apis.append(stripped)

        if invalid or bug_id is None or not bug_hash or not fix_hash or not apis:
            print(
                'Warning: skipping entry with missing fields '
                f"(bug_id={bug_id}, buggy={bug_hash}, fixed={fix_hash}, apis={len(apis)})"
            )
            continue

        records.append(
            {
                "bug_id": bug_id,
                "python_version": python_version,
                "bug_version": bug_hash,
                "fix_version": fix_hash,
                "bug_api": apis,
            }
        )

    return records


def parse_shell_metadata(path):
    data = {}
    path = Path(path)
    if not path.exists():
        return data
    text = path.read_text(encoding="utf-8-sig", errors="replace")
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if "=" not in line:
            continue
        key, value = line.split("=", 1)
        key = key.strip()
        if key.isidentifier():
            data[key] = value.strip().strip("\"'")
    return data


def bugsinpy_record_metadata(lib_gitname, record):
    bug_dir = BUGSINPY_DIR / lib_gitname / "bugs" / str(record["bug_id"])
    bug_info = parse_shell_metadata(bug_dir / "bug.info")
    required_version = normalize_python_version(record["python_version"])
    info_version = bug_info.get("python_version")
    if info_version and normalize_python_version(info_version) != required_version:
        raise TestEnvironmentError(
            "LIB_FILE python_version=%s differs from bug.info python_version=%s"
            % (required_version, info_version)
        )
    return {
        "bug_dir": bug_dir,
        "required_python": required_version,
        "pythonpath": bug_info.get("pythonpath", ""),
        "test_file": bug_info.get("test_file", ""),
        "requirements": bug_dir / "requirements.txt",
        "setup": bug_dir / "setup.sh",
        "run_test": bug_dir / "run_test.sh",
    }


def _merge_json_files(directory, pattern):
    merged = {}
    for path in sorted(Path(directory).glob(pattern)):
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as error:
            raise RuntimeError("invalid JSON artifact %s: %s" % (path, error))
        if isinstance(data, dict):
            merged.update(data)
    return merged


def prepare_test_bundle(run_dir, lib_name, record):
    bundle_dir = Path(run_dir) / "bundle"
    bundle_dir.mkdir(parents=True, exist_ok=True)
    api_names = []
    for definition in record["bug_api"]:
        api_names.append(definition.split("(", 1)[0].strip())

    bundle_record = {
        "lib_name": lib_name,
        "bug_id": record["bug_id"],
        "required_python": record["python_version"],
        "bug_version": record["bug_version"],
        "fix_version": record["fix_version"],
        "api_names": api_names,
    }
    (bundle_dir / "record.json").write_text(
        json.dumps(bundle_record, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    inputs = _merge_json_files(
        ROOT / "documentation" / "api_input",
        f"{lib_name}_inputs_*.json",
    )
    test_cases = _merge_json_files(
        ROOT / "documentation" / "test_cases",
        f"{lib_name}_case_*.json",
    )
    (bundle_dir / "inputs.json").write_text(
        json.dumps(inputs, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    (bundle_dir / "test_cases.json").write_text(
        json.dumps(test_cases, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    path_case_apis = {
        name
        for name, api_cases in test_cases.items()
        if isinstance(api_cases, list)
        and api_cases
        and isinstance(api_cases[0], dict)
        and api_cases[0].get("schema_version") == 2
    }
    if path_case_apis:
        missing_cases = [name for name in api_names if name not in path_case_apis]
        if missing_cases:
            raise RuntimeError(
                "test bundle is missing path cases for: %s" % missing_cases
            )
    else:
        missing_inputs = [name for name in api_names if name not in inputs]
        if missing_inputs:
            raise RuntimeError(
                "test bundle is missing inputs for: %s" % missing_inputs
            )
    return bundle_dir


def expected_api_names(record):
    return [definition.split("(", 1)[0].strip() for definition in record["bug_api"]]


def require_artifact_apis(stage_name, api_names, produced_names):
    produced = set(produced_names)
    missing = [api_name for api_name in api_names if api_name not in produced]
    if missing:
        raise RuntimeError(
            "%s output is missing APIs: %s; produced APIs: %s"
            % (
                stage_name,
                missing,
                sorted(produced),
            )
        )


def prune_unvalidated_path_cases(bundle_dir):
    bundle_dir = Path(bundle_dir)
    cases_path = bundle_dir / "test_cases.json"
    try:
        cases = json.loads(cases_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as error:
        raise RuntimeError(
            "invalid test_cases bundle %s: %s" % (cases_path, error)
        )
    if not isinstance(cases, dict):
        raise RuntimeError(
            "test_cases bundle top level is not an object: %s" % cases_path
        )

    (bundle_dir / "generated_test_cases.json").write_text(
        json.dumps(cases, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    summary = {
        "total": 0,
        "validated": 0,
        "pruned": 0,
        "apis": {},
    }
    for api_name, api_cases in list(cases.items()):
        if not isinstance(api_cases, list):
            continue

        kept_cases = []
        api_summary = {
            "total": 0,
            "validated": 0,
            "pruned": 0,
            "retained_case_ids": [],
            "pruned_case_ids": [],
        }
        path_case_seen = False
        for case_data in api_cases:
            is_path_case = (
                isinstance(case_data, dict) and case_data.get("schema_version") == 2
            )
            if not is_path_case:
                kept_cases.append(case_data)
                continue

            path_case_seen = True
            summary["total"] += 1
            api_summary["total"] += 1
            case_id = case_data.get("case_id")
            if case_data.get("validated"):
                kept_cases.append(case_data)
                summary["validated"] += 1
                api_summary["validated"] += 1
                api_summary["retained_case_ids"].append(case_id)
            else:
                summary["pruned"] += 1
                api_summary["pruned"] += 1
                api_summary["pruned_case_ids"].append(case_id)

        if path_case_seen:
            cases[api_name] = [
                case_data
                for case_data in kept_cases
                if isinstance(case_data, dict)
                and case_data.get("schema_version") == 2
                and case_data.get("validated")
            ]
            summary["apis"][api_name] = api_summary

    cases_path.write_text(
        json.dumps(cases, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    (bundle_dir / "pruned_cases.json").write_text(
        json.dumps(summary, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    return summary


def publish_executor_results(lib_name, executor_results):
    executor_results = Path(executor_results)
    mapping = {
        "v1_baseline.json": f"{lib_name}_v1_baseline.json",
        "diff_report.json": f"{lib_name}_diff_report.json",
        "recursion_bugs.json": f"{lib_name}_recursion_bugs.json",
        "timeout_bugs.json": f"{lib_name}_timeout_bugs.json",
    }
    for source_name, destination_name in mapping.items():
        source = executor_results / source_name
        if not source.exists():
            if source_name in ("recursion_bugs.json", "timeout_bugs.json"):
                source.write_text("{}", encoding="utf-8")
            else:
                raise RuntimeError("test executor did not produce %s" % source)
        shutil.copy2(source, RESULTS_DIR / destination_name)


def _is_prerelease_version(line):
    return bool(
        re.search(r"==[^;]*\.dev\d+", line.lower())
        or re.search(
            r"==[^;]*(?:alpha|beta|rc)\d*", line.lower(), re.IGNORECASE
        )
    )


def install_requirements(bug_id, lib_gitname, python_executable):
    req_path = BUGSINPY_DIR / lib_gitname / "bugs" / str(bug_id) / "requirements.txt"
    if not req_path.exists():
        print(f"requirements.txt not found: {req_path}; skipping dependency installation.")
        return

    print(f"Installing dependencies: {req_path}")
    known_broken = {
        "accessify",
        "funcsigs",
        "pathlib2",
        "scandir",
        "functools32",
        "typing",
    }
    raw = req_path.read_bytes()
    try:
        text = raw.decode("utf-8-sig")
    except UnicodeDecodeError:
        text = raw.decode("utf-16-le")

    filtered = []
    for line in text.splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            filtered.append(line)
            continue
        if stripped.startswith("-e"):
            print(f"Skipping editable dependency: {stripped}")
            continue
        pkg_name = re.split(r"==|>=|<=|>|<", stripped, maxsplit=1)[0].strip()
        if pkg_name.lower() in known_broken:
            print(f"Skipping known incompatible package: {stripped}")
        elif _is_prerelease_version(stripped):
            print(f"Skipping prerelease: {stripped}")
        else:
            filtered.append(line)

    filtered_text = "\n".join(filtered)
    if not filtered_text.strip():
        print('No valid dependencies after filtering; skipping installation.')
        return

    temp_dir = RUNTIME_DIR / "requirements"
    temp_dir.mkdir(parents=True, exist_ok=True)
    temp_req = temp_dir / f"{lib_gitname}_{bug_id}.txt"
    temp_req.write_text(filtered_text, encoding="utf-8")
    try:
        if not run_no_check(
            [str(python_executable), "-m", "pip", "install", "-r", str(temp_req)]
        ):
            print('Warning: some dependencies failed to install; continuing with the current environment.')
    finally:
        if temp_req.exists():
            temp_req.unlink()


def install_target_package(repo_dir, env, python_executable):
    normal = [
        str(python_executable),
        "-m",
        "pip",
        "install",
        ".",
    ]
    editable = [
        str(python_executable),
        "-m",
        "pip",
        "install",
        "-e",
        ".",
    ]
    if run_no_check(normal, cwd=repo_dir, env=env):
        return True
    print('Regular installation failed; trying editable installation.')
    if run_no_check(editable, cwd=repo_dir, env=env):
        return True
    print('Warning: target-library installation failed; continuing with PYTHONPATH.')
    return False


def _venv_python(venv_dir):
    if os.name == "nt":
        return venv_dir / "Scripts" / "python.exe"
    return venv_dir / "bin" / "python"


def _has_runner_dependencies(python_executable):
    result = subprocess.run(
        [
            str(python_executable),
            "-c",
            "import openai; import yaml; import psutil; import json_repair",
        ],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    return result.returncode == 0


def ensure_runner_python(python_executable, bootstrap=True):
    if _has_runner_dependencies(python_executable):
        return Path(os.path.abspath(str(python_executable)))
    if not bootstrap:
        raise RuntimeError(
            'Runner is missing core dependencies. Run '
            f"{python_executable} -m pip install -r "
            f"{LANTERN_DIR / 'requirements-runner.txt'}"
        )

    version = subprocess.check_output(
        [
            str(python_executable),
            "-c",
            "import sys; print(f'{sys.version_info[0]}.{sys.version_info[1]}')",
        ],
        text=True,
    ).strip()
    venv_dir = RUNTIME_DIR / f"runner-py{version}"
    worker_python = _venv_python(venv_dir)
    if not worker_python.exists():
        print(f"Creating isolated runner environment: {venv_dir}")
        run([str(python_executable), "-m", "venv", str(venv_dir)])

    requirements = LANTERN_DIR / "requirements-runner.txt"
    print(f"Installing runner dependencies: {requirements}")
    run(
        [
            str(worker_python),
            "-m",
            "pip",
            "install",
            "--timeout",
            "30",
            "--retries",
            "2",
            "-r",
            str(requirements),
        ],
        timeout=600,
    )
    if not _has_runner_dependencies(worker_python):
        raise RuntimeError(f"Runner dependencies remain unavailable after installation: {worker_python}")
    return Path(os.path.abspath(str(worker_python)))


def write_api_defs(lib_name, apis):
    api_dir = ROOT / "documentation" / "lib_api"
    api_dir.mkdir(parents=True, exist_ok=True)
    api_path = api_dir / f"{lib_name}_APIdef.txt"
    api_path.write_text("\n".join(apis) + "\n", encoding="utf-8")
    print(f"Wrote {api_path}")


class JoernShell:
    def __init__(self, joern_path):
        RUNTIME_DIR.mkdir(parents=True, exist_ok=True)
        self.process = subprocess.Popen(
            [str(joern_path)],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            encoding="gbk" if os.name == "nt" else "utf-8",
            errors="replace",
            shell=False,
            cwd=RUNTIME_DIR,
            env=make_base_env(),
        )
        self.output_queue = queue.Queue()
        self.reader = threading.Thread(target=self._read_output, daemon=True)
        self.reader.start()

    def _read_output(self):
        try:
            for line in iter(self.process.stdout.readline, ""):
                self.output_queue.put(line)
        finally:
            self.output_queue.put(None)

    def send_command(self, command, timeout=1800):
        if self.process.poll() is not None:
            raise RuntimeError(f"Joern exited with code: {self.process.returncode}")

        marker = f"__JOERN_CMD_DONE_{uuid.uuid4().hex}__"
        self.process.stdin.write(f"{command}\n")
        self.process.stdin.write(f'println("{marker}")\n')
        self.process.stdin.flush()

        output_lines = []
        deadline = time.monotonic() + timeout
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError(f"Joern command exceeded {timeout} seconds: {command}")
            try:
                line = self.output_queue.get(timeout=remaining)
            except queue.Empty:
                raise TimeoutError(f"Joern command exceeded {timeout} seconds: {command}")
            if line is None:
                break
            if marker in line:
                break
            output_lines.append(line)

        output = "".join(output_lines)
        if output.strip():
            print(output, end="" if output.endswith("\n") else "\n")
        return output

    def close(self):
        if self.process.poll() is None:
            try:
                self.send_command("exit", timeout=15)
            except (RuntimeError, TimeoutError):
                pass
        if self.process.poll() is None:
            self.process.terminate()
            try:
                self.process.wait(timeout=10)
            except subprocess.TimeoutExpired:
                self.process.kill()
                self.process.wait(timeout=10)


def import_with_joern(repo_dir, project_name):
    project_dir = JOERN_WORKSPACE / project_name
    if project_dir.exists():
        print(f"Joern project already exists, skip import: {project_name}")
        return

    input_path = str(Path(repo_dir).resolve()).replace("\\", "\\\\").replace('"', '\\"')
    joern = JoernShell(JOERN_EXE)
    try:
        output = joern.send_command(
            f'importCode(inputPath="{input_path}", projectName="{project_name}")'
        )
        if not project_dir.exists():
            raise RuntimeError(
                f"Joern import finished but project was not created: {project_dir}\n{output}"
            )
    finally:
        joern.close()


def _is_git_repository(repo_dir):
    result = subprocess.run(
        ["git", "-C", str(repo_dir), "rev-parse", "--git-dir"],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    return result.returncode == 0


def _project_repo_url(lib_gitname):
    project_info = BUGSINPY_DIR / lib_gitname / "project.info"
    if not project_info.exists():
        return None
    for line in project_info.read_text(encoding="utf-8").splitlines():
        match = re.match(r'\s*github_url\s*=\s*["\']([^"\']+)["\']\s*$', line)
        if match:
            return match.group(1)
    return None


def _snapshot_backup_path(repo_dir):
    base = repo_dir.with_name(f"{repo_dir.name}.source-snapshot")
    if not base.exists():
        return base
    suffix = time.strftime("%Y%m%d-%H%M%S")
    return repo_dir.with_name(f"{repo_dir.name}.source-snapshot-{suffix}")


def ensure_repo(lib_gitname, repo_url=None):
    repo_dir = DL_LIB_DIR / lib_gitname
    repo_url = repo_url or _project_repo_url(lib_gitname)
    if repo_dir.exists():
        if not _is_git_repository(repo_dir):
            if not repo_url:
                raise RuntimeError(
                    f"Target directory is not a Git repository: {repo_dir}. Use --repo-url to "
                    'provide the target-library repository URL.'
                )
            backup_dir = _snapshot_backup_path(repo_dir)
            print(
                'Target directory is not a Git repository; preserving the source snapshot and cloning again: '
                f"{repo_dir} -> {backup_dir}"
            )
            shutil.move(str(repo_dir), str(backup_dir))
            run(["git", "clone", repo_url, str(repo_dir)])
        return repo_dir

    if not repo_url:
        raise FileNotFoundError(
            f"Repository does not exist: {repo_dir}. Provide the target-library repository URL with --repo-url."
        )
    repo_dir.parent.mkdir(parents=True, exist_ok=True)
    run(["git", "clone", repo_url, str(repo_dir)])
    return repo_dir


def verify_commit(repo_dir, commit_hash):
    result = subprocess.run(
        ["git", "-C", str(repo_dir), "cat-file", "-e", f"{commit_hash}^{{commit}}"],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    if result.returncode != 0:
        raise ValueError(f"Commit not found in repository: {commit_hash}")


def restore_git_symlinks(worktree_path):
    """Restore symlink entries when Git materializes them as plain files."""
    worktree_path = Path(worktree_path).resolve()
    output = subprocess.check_output(
        ["git", "-C", str(worktree_path), "ls-files", "-s"],
        text=True,
    )
    restored = []
    for line in output.splitlines():
        parts = line.split(None, 3)
        if len(parts) != 4 or parts[0] != "120000":
            continue

        rel_path = parts[3]
        path = worktree_path / rel_path
        link_target = subprocess.check_output(
            ["git", "-C", str(worktree_path), "show", "HEAD:%s" % rel_path],
            text=True,
        ).strip()
        if path.is_symlink():
            continue
        if path.exists():
            try:
                materialized = path.read_text(encoding="utf-8").strip()
            except OSError as error:
                raise RuntimeError(
                    "cannot inspect materialized symlink %s: %s" % (path, error)
                )
            if materialized != link_target:
                raise RuntimeError(
                    "refusing to replace symlink entry with unexpected contents: %s"
                    % path
                )
            path.unlink()
        os.symlink(link_target, str(path))
        restored.append(rel_path)
    return restored


@contextmanager
def managed_worktree(repo_dir, commit_hash, label, keep=False):
    worktree_root = RUNTIME_DIR / "worktrees"
    shared = os.environ.get("LANTERN_ABLATION_SHARED_DIR")
    if shared:
        worktree_root = Path(shared) / "worktrees"
    worktree_root.mkdir(parents=True, exist_ok=True)
    worktree_path = worktree_root / f"{label}-{uuid.uuid4().hex[:8]}"
    if shared:
        worktree_path = worktree_root / (label + "-" + commit_hash[:12])
        if worktree_path.exists():
            head = subprocess.check_output(["git", "-C", str(worktree_path), "rev-parse", "HEAD"], text=True).strip()
            expected_head = subprocess.check_output(["git", "-C", str(repo_dir), "rev-parse", commit_hash + "^{commit}"], text=True).strip()
            if head != expected_head:
                raise RuntimeError("shared ablation worktree has an unexpected revision")
            yield worktree_path
            return

    run(
        [
            "git",
            "-C",
            str(repo_dir),
            "worktree",
            "add",
            "--detach",
            str(worktree_path),
            commit_hash,
        ]
    )
    restored_symlinks = restore_git_symlinks(worktree_path)
    if restored_symlinks:
        print(
            "Restored Git symlinks in worktree: %s"
            % ", ".join(restored_symlinks)
        )
    try:
        yield worktree_path
    finally:
        if not keep:
            subprocess.run(
                [
                    "git",
                    "-C",
                    str(repo_dir),
                    "worktree",
                    "remove",
                    "--force",
                    str(worktree_path),
                ],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
            if worktree_path.exists():
                shutil.rmtree(worktree_path, ignore_errors=True)
            subprocess.run(
                ["git", "-C", str(repo_dir), "worktree", "prune"],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
        else:
            print(f"Preserving worktree: {worktree_path}")


def _unlink_patterns(base_dir, patterns):
    if not base_dir.exists():
        return
    for pattern in patterns:
        for path in base_dir.glob(pattern):
            if path.is_file() or path.is_symlink():
                path.unlink()
                print(f"Deleted {path}")


def cleanup_intermediate_files(lib_name):
    documentation = ROOT / "documentation"
    for subdir, patterns in INTERMEDIATE_PATTERNS.items():
        formatted = [pattern.format(lib=lib_name) for pattern in patterns]
        _unlink_patterns(documentation / subdir, formatted)


def cleanup_transient_results(lib_name):
    patterns = [pattern.format(lib=lib_name) for pattern in RESULT_PATTERNS]
    _unlink_patterns(RESULTS_DIR, patterns)


def summarize_static_paths(lib_name):
    paths_by_api = _merge_json_files(
        ROOT / "documentation" / "arg_space",
        f"{lib_name}_arg_space_*.json",
    )
    counts = {
        api_name: len(paths)
        for api_name, paths in paths_by_api.items()
        if isinstance(paths, list)
    }
    return {
        "total": sum(counts.values()),
        "apis": counts,
    }


def summarize_baseline(baseline_paths):
    summary = {
        "apis": 0,
        "cases": 0,
        "framework_load_failures": 0,
        "harness_failures": 0,
        "executed_cases": 0,
        "statuses": {},
    }
    seen_apis = set()
    for baseline_path in baseline_paths:
        try:
            data = json.loads(baseline_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as error:
            raise RuntimeError(f"Cannot read V1 baseline: {baseline_path}: {error}")
        if not isinstance(data, dict):
            raise RuntimeError(f"V1 baseline must be a JSON object: {baseline_path}")
        for api_name, cases in data.items():
            seen_apis.add(api_name)
            if not isinstance(cases, list):
                continue
            for case in cases:
                if not isinstance(case, dict):
                    continue
                summary["cases"] += 1
                status = str(case.get('execution_status', "unknown"))
                summary["statuses"][status] = summary["statuses"].get(status, 0) + 1
                result = str(case.get('function_result', ""))
                if status == "error" and 'Failed to load run_api function' in result:
                    summary["framework_load_failures"] += 1
                if status == "harness_error":
                    summary["harness_failures"] += 1
                if status in {
                    "success",
                    "error",
                    "timeout",
                    "recursion_bug",
                    "library_bug",
                }:
                    summary["executed_cases"] += 1
    summary["apis"] = len(seen_apis)
    return summary


def move_results(lib_name, bug_id, record, metadata):
    target_dir = RESULTS_DIR / lib_name / f"{lib_name}_{bug_id}"
    target_dir.mkdir(parents=True, exist_ok=True)

    baseline_sources = sorted(RESULTS_DIR.glob(f"{lib_name}_v1_baseline*.json"))
    if not baseline_sources:
        raise RuntimeError(f"Record {bug_id} did not produce a V1 baseline; execution cannot be marked successful.")
    baseline_summary = summarize_baseline(baseline_sources)
    if baseline_summary["cases"] == 0:
        raise RuntimeError(f"Record {bug_id} V1 baseline has no test cases.")
    if (
        baseline_summary["framework_load_failures"]
        + baseline_summary["harness_failures"]
        == baseline_summary["cases"]
    ):
        raise RuntimeError(
            f"Record {bug_id} has {baseline_summary['cases']} cases"
            ' containing only test-framework errors; refusing to mark success.'
        )
    if baseline_summary["executed_cases"] == 0:
        raise RuntimeError(
            f"Record {bug_id} has no cases that entered the target API; refusing to mark success."
        )

    for pattern in RESULT_PATTERNS:
        for old_path in target_dir.glob(pattern.format(lib=lib_name)):
            if old_path.is_file():
                old_path.unlink()

    moved = []
    for pattern in RESULT_PATTERNS:
        formatted = pattern.format(lib=lib_name)
        for source in sorted(RESULTS_DIR.glob(formatted)):
            if not source.is_file():
                continue
            destination = target_dir / source.name
            if destination.exists():
                destination.unlink()
            shutil.move(str(source), str(destination))
            moved.append(destination.name)
            print(f"Moved {source} -> {destination}")

    failure_path = target_dir / "failure.json"
    if failure_path.exists():
        failure_path.unlink()
    metadata = dict(metadata)
    metadata["baseline_summary"] = baseline_summary
    manifest = {
        "status": "success",
        "record": record,
        "metadata": metadata,
        "artifacts": moved,
    }
    (target_dir / "run_manifest.json").write_text(
        json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8"
    )


def write_failure(lib_name, record, error):
    target_dir = RESULTS_DIR / lib_name / f"{lib_name}_{record['bug_id']}"
    target_dir.mkdir(parents=True, exist_ok=True)
    for pattern in RESULT_PATTERNS:
        for old_path in target_dir.glob(pattern.format(lib=lib_name)):
            if old_path.is_file():
                old_path.unlink()
    manifest_path = target_dir / "run_manifest.json"
    if manifest_path.exists():
        manifest_path.unlink()
    payload = {
        "status": "failed",
        "record": record,
        "error_type": type(error).__name__,
        "error": str(error),
    }
    (target_dir / "failure.json").write_text(
        json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8"
    )


def write_skipped(lib_name, record, reason):
    target_dir = RESULTS_DIR / lib_name / f"{lib_name}_{record['bug_id']}"
    target_dir.mkdir(parents=True, exist_ok=True)
    for pattern in RESULT_PATTERNS:
        for old_path in target_dir.glob(pattern.format(lib=lib_name)):
            if old_path.is_file():
                old_path.unlink()
    failure_path = target_dir / "failure.json"
    if failure_path.exists():
        failure_path.unlink()
    payload = {
        "status": "skipped",
        "record": record,
        "reason": reason,
    }
    (target_dir / "run_manifest.json").write_text(
        json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8"
    )


def should_use_joern(mode, lib_name, apis):
    if mode == "always":
        return True
    if mode == "never":
        return False
    return lib_name == "torch" or any(api.split("(", 1)[0].startswith("torch.") for api in apis)


def process_record(record, repo_dir, options):
    from strict_ablation import active as strict_active, load as strict_load, checkpoint_run
    bug_id = record["bug_id"]
    bug_hash = record["bug_version"]
    fix_hash = record["fix_version"]
    project_name = f"{options.lib_name}_{re.sub(r'[^A-Za-z0-9_.-]', '_', bug_hash)}"
    environment_metadata = bugsinpy_record_metadata(options.lib_gitname, record)
    required_python = environment_metadata["required_python"]
    run_dir = RUNTIME_DIR / "runs" / options.lib_name / str(bug_id)
    if run_dir.exists() and not strict_active():
        shutil.rmtree(run_dir)
    run_dir.mkdir(parents=True, exist_ok=True)
    checkpoint_path = run_dir / "strict_checkpoint.json"
    resume_state = strict_load(checkpoint_path) if strict_active() and checkpoint_path.exists() else {}
    resume_bundle = bool(resume_state.get("generated") and (run_dir / "bundle/test_cases.json").exists())
    executor_results = run_dir / "results"
    normalized_requirements = run_dir / "environment" / "requirements.txt"
    requirements_metadata = prepare_requirements(
        environment_metadata["requirements"],
        normalized_requirements,
        target_package_names(options.lib_name, options.lib_gitname),
        extra_requirements=project_extra_requirements(
            options.lib_name,
            options.lib_gitname,
        ),
    )
    completed = False
    skipped = False
    repair_rounds_used = 0
    pruning_summary = None

    print("\n" + "=" * 80)
    print(json.dumps(record, ensure_ascii=False, indent=2))
    print("Strict test Python: %s" % required_python)
    cleanup_intermediate_files(options.lib_name)
    cleanup_transient_results(options.lib_name)
    api_names = expected_api_names(record)

    try:
        write_api_defs(options.lib_name, record["bug_api"])
        test_env_provider, test_python = resolve_test_python_for_record(
            required_python,
            options,
        )
        print("\n--- create strict Bug/Fix test environments ---")
        environment_root = Path(os.environ.get("LANTERN_ABLATION_SHARED_DIR", str(run_dir))) / "envs"
        bug_test_environment = StrictTestEnvironment(
            required_python,
            environment_root / "bug",
            options.python,
            provider=test_env_provider,
            explicit_python=test_python,
            index_url=options.index_url,
        ).create()
        fix_test_environment = StrictTestEnvironment(
            required_python,
            environment_root / "fix",
            options.python,
            provider=test_env_provider,
            explicit_python=test_python,
            index_url=options.index_url,
        ).create()
        bug_test_environment.install_requirements(
            normalized_requirements,
            requirements_metadata,
        )
        fix_test_environment.install_requirements(
            normalized_requirements,
            requirements_metadata,
        )
        compatibility_requirements = project_no_deps_requirements(
            options.lib_name,
            options.lib_gitname,
        )
        bug_test_environment.install_requirements_without_dependencies(
            compatibility_requirements
        )
        fix_test_environment.install_requirements_without_dependencies(
            compatibility_requirements
        )

        with managed_worktree(
            repo_dir,
            bug_hash,
            f"{options.lib_name}-{bug_id}-bug",
            keep=options.keep_worktrees,
        ) as bug_repo:
            bug_env = make_runtime_env(
                bug_repo,
                options.lib_name,
                options.lib_gitname,
                project_name,
            )
            bug_env["LANTERN_REQUIRED_PYTHON"] = required_python
            bug_env["LANTERN_BUG_ID"] = str(bug_id)
            bug_env["LANTERN_BUG_DIR"] = str(environment_metadata["bug_dir"])
            bug_env["LANTERN_LLM_WORKERS"] = str(options.llm_workers)

            if should_use_joern(options.joern, options.lib_name, record["bug_api"]):
                print("\n--- Joern importCode ---")
                import_with_joern(bug_repo, project_name)
            else:
                print("\n--- Joern skipped (Python-only library) ---")

            write_api_defs(options.lib_name, record["bug_api"])
            print("\n--- stage_2_function.py (bug version) ---")
            if not resume_bundle:
                run_python(
                    "stage_2_function.py",
                    cwd=LANTERN_DIR,
                    env=bug_env,
                    python_executable=options.python,
                )
            path_summary = resume_state["static_paths"] if resume_bundle else summarize_static_paths(options.lib_name)
            if strict_active() and os.environ.get("LANTERN_ABLATION_API_SLOTS"):
                reference_slots = json.loads(os.environ["LANTERN_ABLATION_API_SLOTS"])
                if path_summary["apis"] != reference_slots:
                    raise RuntimeError("strict ablation initial per-API budget differs from the locked reference")
            require_artifact_apis(
                "stage_2_function.py",
                api_names,
                path_summary["apis"].keys(),
            )
            print(
                "Static paths for bug %s: %s (%s)"
                % (
                    bug_id,
                    path_summary["total"],
                    ", ".join(
                        "%s=%s" % item
                        for item in sorted(path_summary["apis"].items())
                    ),
                )
            )
            if path_summary["total"] > options.max_paths_per_bug:
                skipped = True
                print(
                    'Skipping bug %s: %s static paths exceed --max-paths-per-bug=%s.'
                    % (
                        bug_id,
                        path_summary["total"],
                        options.max_paths_per_bug,
                    )
                )
                return False

            print("\n--- main.py --phase algo (bug version) ---")
            write_api_defs(options.lib_name, record["bug_api"])
            if not resume_bundle:
                run_python(
                    "main.py",
                    args=["--phase", "algo", "--k", str(options.k)],
                    cwd=LANTERN_DIR,
                    env=bug_env,
                    python_executable=options.python,
                )
                bundle_dir = prepare_test_bundle(run_dir, options.lib_name, record)
                if strict_active():
                    checkpoint_run(run_dir, generated=True, static_paths=path_summary,
                                   rounds_completed=0, pending=None)
            else:
                bundle_dir = run_dir / "bundle"
                print("Resuming persisted generated/repaired cases; generation skipped.", flush=True)
            bundle_cases = json.loads(
                (bundle_dir / "test_cases.json").read_text(encoding="utf-8")
            )
            require_artifact_apis(
                "main.py --phase algo",
                api_names,
                bundle_cases.keys() if isinstance(bundle_cases, dict) else [],
            )

            prepare_target_worktree_for_install(
                options.lib_name,
                options.lib_gitname,
                bug_repo,
            )
            if should_run_project_setup(options.lib_name, options.lib_gitname):
                bug_test_environment.run_setup(
                    environment_metadata["setup"],
                    bug_repo,
                    environment_metadata["pythonpath"],
                )
            else:
                print("Skipped redundant Sanic BugsInPy setup.sh.")
            prepare_target_worktree_for_install(
                options.lib_name,
                options.lib_gitname,
                bug_repo,
            )
            bug_test_environment.install_target(bug_repo)
            bug_test_env = bug_test_environment.runtime_env(
                bug_repo,
                environment_metadata["pythonpath"],
            )
            attempts_path = executor_results / "v1_attempts.json"
            repair_status_path = run_dir / "repair_status.json"
            pending_cases = resume_state.get("pending") if resume_bundle else None
            first_round = int(resume_state.get("rounds_completed", 0)) + 1 if resume_bundle else 1
            repair_rounds_used = first_round - 1
            for repair_round in range(first_round, options.max_repair_rounds + 1):
                if pending_cases == 0:
                    break
                repair_rounds_used = repair_round
                print(
                    "\n--- path test probe and LLM repair "
                    f"(round {repair_round}/{options.max_repair_rounds}) ---"
                )
                run(
                    [
                        str(bug_test_environment.python),
                        str(LANTERN_DIR / "test_executor.py"),
                        "--mode",
                        "probe",
                        "--bundle",
                        str(bundle_dir),
                        "--results",
                        str(executor_results),
                        "--expected-python",
                        required_python,
                        "--timeout",
                        str(options.case_timeout),
                    ],
                    cwd=bug_repo,
                    env=bug_test_env,
                )
                run_python(
                    "test_case_refiner.py",
                    args=[
                        "--bundle",
                        str(bundle_dir),
                        "--attempts",
                        str(attempts_path),
                        "--round",
                        str(repair_round),
                        "--status",
                        str(repair_status_path),
                    ],
                    cwd=LANTERN_DIR,
                    env=bug_env,
                    python_executable=options.python,
                )
                repair_status = json.loads(
                    repair_status_path.read_text(encoding="utf-8")
                )
                pending_cases = int(repair_status.get("pending", 0))
                total_cases = int(repair_status.get("total", 0))
                if strict_active():
                    checkpoint_run(run_dir, rounds_completed=repair_round, pending=pending_cases)
                if total_cases == 0:
                    raise RuntimeError(
                        "algorithm did not generate any path test cases"
                    )
                print(
                    "Path cases validated: "
                    f"{total_cases - pending_cases}/{total_cases}"
                )
                if pending_cases == 0:
                    break

            pruning_summary = prune_unvalidated_path_cases(bundle_dir)
            if pruning_summary["validated"] == 0:
                print(
                    "No path test cases validated after "
                    f"{options.max_repair_rounds} repair rounds; "
                    "skipping this bug."
                )
                return False
            if pruning_summary["pruned"]:
                print(
                    "Discarded invalid path cases after repair budget: "
                    f"{pruning_summary['pruned']}; continuing with "
                    f"{pruning_summary['validated']} validated cases."
                )

            print("\n--- materialize validated V1 baseline (bug version) ---")
            run(
                [
                    str(bug_test_environment.python),
                    str(LANTERN_DIR / "test_executor.py"),
                    "--mode",
                    "v1",
                    "--bundle",
                    str(bundle_dir),
                    "--results",
                    str(executor_results),
                    "--expected-python",
                    required_python,
                    "--k",
                    str(options.k),
                    "--timeout",
                    str(options.case_timeout),
                ],
                cwd=bug_repo,
                env=bug_test_env,
            )

        with managed_worktree(
            repo_dir,
            fix_hash,
            f"{options.lib_name}-{bug_id}-fix",
            keep=options.keep_worktrees,
        ) as fix_repo:
            prepare_target_worktree_for_install(
                options.lib_name,
                options.lib_gitname,
                fix_repo,
            )
            if should_run_project_setup(options.lib_name, options.lib_gitname):
                fix_test_environment.run_setup(
                    environment_metadata["setup"],
                    fix_repo,
                    environment_metadata["pythonpath"],
                )
            else:
                print("Skipped redundant Sanic BugsInPy setup.sh.")
            prepare_target_worktree_for_install(
                options.lib_name,
                options.lib_gitname,
                fix_repo,
            )
            fix_test_environment.install_target(fix_repo)
            fix_test_env = fix_test_environment.runtime_env(
                fix_repo,
                environment_metadata["pythonpath"],
            )
            print("\n--- test_executor.py --mode v2 (fix version) ---")
            run(
                [
                    str(fix_test_environment.python),
                    str(LANTERN_DIR / "test_executor.py"),
                    "--mode",
                    "v2",
                    "--bundle",
                    str(bundle_dir),
                    "--results",
                    str(executor_results),
                    "--expected-python",
                    required_python,
                    "--timeout",
                    str(options.case_timeout),
                ],
                cwd=fix_repo,
                env=fix_test_env,
            )

        publish_executor_results(options.lib_name, executor_results)
        metadata = {
            "controller_python": str(BASE_PYTHON),
            "algorithm_python": str(options.python),
            "requested_python_version": required_python,
            "bug_test_environment": bug_test_environment.manifest(),
            "fix_test_environment": fix_test_environment.manifest(),
            "joern_mode": options.joern,
            "test_cases_per_path": options.k,
            "max_paths_per_bug": options.max_paths_per_bug,
            "static_paths": path_summary,
            "repair_rounds_used": repair_rounds_used,
            "max_repair_rounds": options.max_repair_rounds,
            "path_case_pruning": pruning_summary,
            "case_timeout": options.case_timeout,
            "test_bundle": str(bundle_dir),
        }
        move_results(options.lib_name, bug_id, record, metadata)
        completed = True
        return True
    finally:
        cleanup_intermediate_files(options.lib_name)
        cleanup_transient_results(options.lib_name)
        if (completed or skipped) and not options.keep_test_envs:
            shutil.rmtree(run_dir, ignore_errors=True)


def _validate_name(value, option_name):
    if not re.match(r"^[A-Za-z0-9_.-]+$", value):
        raise ValueError(f"{option_name} contains invalid characters: {value}")


def parse_bug_ids(value):
    if value is None:
        value = BUG_IDS
    if isinstance(value, str):
        raw_items = re.split(r"[,\s]+", value.strip())
    else:
        raw_items = list(value)
    bug_ids = []
    for item in raw_items:
        if item in (None, ""):
            continue
        try:
            bug_id = int(item)
        except (TypeError, ValueError):
            raise ValueError(f"Invalid bug_id: {item!r}") from None
        if bug_id not in bug_ids:
            bug_ids.append(bug_id)
    return bug_ids


def select_records(records, start, end, bug_ids=None):
    selected_bug_ids = parse_bug_ids(bug_ids)
    if not selected_bug_ids:
        return records[start:end]
    record_by_id = {record["bug_id"]: record for record in records}
    missing = [bug_id for bug_id in selected_bug_ids if bug_id not in record_by_id]
    if missing:
        raise ValueError(f"Requested bug_id does not exist: {missing}")
    return [record_by_id[bug_id] for bug_id in selected_bug_ids]


def target_package_names(lib_name, lib_gitname):
    names = {lib_name, lib_gitname}
    if "ansible" in names:
        names.update({"ansible-base", "ansible-core"})
    return sorted(name for name in names if name)


def project_extra_requirements(lib_name, lib_gitname):
    names = {lib_name, lib_gitname}
    if "matplotlib" in names:
        return [
            "numpy==1.19.5",
            "cycler>=0.10",
            "kiwisolver>=1.0.1",
            "pyparsing>=2.0.1,<3",
            "python-dateutil>=2.1",
            "pillow>=6.2.0",
        ]
    if "sanic" in names:
        return [
            "httptools>=0.0.10",
            "uvloop>=0.5.3",
            "ujson==4.3.0",
            "aiofiles>=0.3.0",
            "websockets>=7.0,<9.0",
            "multidict>=4.0,<5.0",
        ]
    return []


def project_no_deps_requirements(lib_name, lib_gitname):
    if "sanic" in {lib_name, lib_gitname}:
        return [
            (
                "git+https://github.com/encode/requests-async.git"
                "@614f40f77f19e6c6da8a212ae799107b0384dbf9"
            )
        ]
    return []


def should_run_project_setup(lib_name, lib_gitname):
    # Sanic's BugsInPy setup only repeats target/extras installation and pins
    # requests-async==0.5.0, whose release is no longer available from PyPI.
    return "sanic" not in {lib_name, lib_gitname}


def prepare_target_worktree_for_install(lib_name, lib_gitname, worktree):
    names = {lib_name, lib_gitname}
    worktree = Path(worktree)
    setup_cfg = worktree / "setup.cfg"
    if "matplotlib" in names:
        if setup_cfg.exists():
            return setup_cfg
        setup_cfg.write_text(
            "[libs]\n"
            "system_freetype = True\n"
            "system_qhull = False\n\n"
            "[packages]\n"
            "tests = False\n"
            "sample_data = True\n",
            encoding="utf-8",
        )
        print(f"Wrote matplotlib build config: {setup_cfg}")
        return setup_cfg
    if "pandas" in names:
        setup_py = worktree / "setup.py"
        if not setup_py.exists():
            return None
        text = setup_py.read_text(encoding="utf-8")
        original = text
        werror_marker = "# LANTERN: disabled -Werror for modern clang compatibility"
        clang_marker = "# LANTERN: suppress modern clang incompatible function pointer errors"
        if clang_marker in text:
            return setup_py
        text = text.replace(
            'extra_compile_args = ["-Werror"]',
            f"extra_compile_args = []  {werror_marker}",
        )
        text = text.replace(
            'extra_compile_args = ["-Wno-unused-function"]',
            (
                'extra_compile_args = [\n'
                '        "-Wno-unused-function",\n'
                '        "-Wno-incompatible-function-pointer-types",\n'
                f"    ]  {clang_marker}"
            ),
        )
        if text == original:
            return None
        setup_py.write_text(text, encoding="utf-8")
        print(f"Patched pandas build warnings: {setup_py}")
        return setup_py
    return None


def validate_local_layout(options, lib_file, joern_required):
    required_paths = [DATABASE_DIR, LANTERN_DIR, DL_LIB_DIR, lib_file, options.python]
    if options.test_python is not None:
        required_paths.append(options.test_python)
    if joern_required:
        required_paths.append(JOERN_EXE)
    missing = [Path(path) for path in required_paths if not Path(path).exists()]
    if missing:
        raise FileNotFoundError(
            'Required paths are missing from the project layout:\n' + "\n".join(str(path) for path in missing)
        )
    if shutil.which("git") is None:
        raise FileNotFoundError('Git executable not found.')
    if options.k <= 0:
        raise ValueError('--k must be positive.')
    if options.max_repair_rounds <= 0:
        raise ValueError('--max-repair-rounds must be positive.')
    if options.llm_workers <= 0:
        raise ValueError('--llm-workers must be positive.')
    if options.max_paths_per_bug <= 0:
        raise ValueError('--max-paths-per-bug must be positive.')
    _validate_name(options.lib_name, "--lib-name")
    _validate_name(options.lib_gitname, "--lib-gitname")


def build_parser():
    parser = argparse.ArgumentParser(
        description="Run source-guided differential tests for a Python third-party library."
    )
    parser.add_argument("--lib-file", default=LIB_FILE)
    parser.add_argument("--lib-name", default=LIB_NAME)
    parser.add_argument("--lib-gitname", default=LIB_GITNAME)
    parser.add_argument("--repo-url", default=None)
    parser.add_argument("--start", type=int, default=START)
    parser.add_argument(
        "--end",
        type=int,
        default=END,
        help="Exclusive record index. Omit to run through the end of the lib file.",
    )
    parser.add_argument(
        "--bug-ids",
        default=None,
        help=(
            "Comma/space separated bug_id list. Overrides --start/--end, "
            "for example: --bug-ids 2,5,7."
        ),
    )
    parser.add_argument(
        "--k",
        type=int,
        default=DEFAULT_K,
        help="Number of complete test cases generated for each static path.",
    )
    parser.add_argument(
        "--max-repair-rounds",
        type=int,
        default=DEFAULT_MAX_REPAIR_ROUNDS,
        help="Maximum V1 execute-review-repair rounds before the record fails.",
    )
    parser.add_argument(
        "--llm-workers",
        type=int,
        default=DEFAULT_LLM_WORKERS,
        help="Parallel LLM workers inside generation and repair stages.",
    )
    parser.add_argument(
        "--max-paths-per-bug",
        type=int,
        default=DEFAULT_MAX_PATHS_PER_BUG,
        help=(
            "Skip a bug before LLM generation when its total static paths "
            "exceed this limit."
        ),
    )
    parser.add_argument(
        "--python",
        type=Path,
        default=BASE_PYTHON,
        help="Python interpreter for the algorithm environment only.",
    )
    parser.add_argument(
        "--test-env-provider",
        choices=["conda", "auto", "local", "uv", "pyenv"],
        default=DEFAULT_TEST_ENV_PROVIDER,
        help="Provider used to create exact-version Bug/Fix test environments.",
    )
    parser.add_argument(
        "--test-python",
        type=Path,
        default=DEFAULT_TEST_PYTHON,
        help=(
            "Optional exact-version Python. With --test-env-provider=conda, "
            "this conda Python is validated against each record."
        ),
    )
    parser.add_argument(
        "--conda-executable",
        type=Path,
        default=None,
        help="Optional conda executable path. Defaults to CONDA_EXE or PATH.",
    )
    parser.add_argument(
        "--conda-env-root",
        type=Path,
        default=DEFAULT_CONDA_ENV_ROOT,
        help="Directory for auto-created conda seed environments.",
    )
    parser.add_argument(
        "--conda-env-name-template",
        default=DEFAULT_CONDA_ENV_NAME_TEMPLATE,
        help=(
            "Preferred conda env name pattern when selecting existing envs. "
            "Available fields: {version}, {major}, {minor}, {patch}, "
            "{major_minor}, {digits}."
        ),
    )
    parser.add_argument(
        "--conda-channel",
        default=None,
        help="Optional channel used when --create-conda-envs creates envs.",
    )
    parser.add_argument(
        "--conda-subdir",
        default=DEFAULT_CONDA_SUBDIR,
        help=(
            "Optional CONDA_SUBDIR for created conda envs. "
            "Defaults to osx-64 on Apple Silicon."
        ),
    )
    parser.add_argument(
        "--create-conda-envs",
        action="store_true",
        default=False,
        help="Create missing conda seed envs for python_version values.",
    )
    parser.add_argument(
        "--no-create-conda-envs",
        action="store_false",
        dest="create_conda_envs",
        help="Only use existing conda envs; fail when a version is missing.",
    )
    parser.add_argument("--index-url", default=DEFAULT_INDEX_URL)
    parser.add_argument("--case-timeout", type=float, default=5.0)
    parser.add_argument("--keep-test-envs", action="store_true")
    parser.add_argument(
        "--joern",
        choices=["auto", "always", "never"],
        default="auto",
        help="auto only enables Joern for currently supported native-code libraries.",
    )
    parser.add_argument("--fail-fast", action="store_true")
    parser.add_argument("--keep-worktrees", action="store_true")
    parser.add_argument(
        "--no-bootstrap-runner",
        action="store_false",
        dest="bootstrap_runner",
        default=True,
        help="Do not create an isolated runner venv when core dependencies are missing.",
    )
    parser.add_argument(
        "--preflight-only",
        action="store_true",
        help="Validate input, repository and commits without running the pipeline.",
    )
    return parser


@contextmanager
def ablation_record_lock(options, record):
    shared = os.environ.get("LANTERN_ABLATION_SHARED_DIR")
    group = os.environ.get("LANTERN_ABLATION")
    if not shared or not group:
        yield False
        return
    inherited = os.environ.get("LANTERN_ABLATION_LOCK_FD")
    if inherited is not None:
        os.fstat(int(inherited))
        yield False
        return
    import fcntl
    lock = Path(shared) / ".execution.lock"
    lock.parent.mkdir(parents=True, exist_ok=True)
    with lock.open("a") as stream:
        print("Waiting for exclusive ablation task environment: %s" % lock.parent.name, flush=True)
        fcntl.flock(stream, fcntl.LOCK_EX)
        try:
            key = "%s_%s" % (options.lib_name, record["bug_id"])
            published = DATABASE_DIR.resolve().parent / "results" / group / options.lib_name / key
            checkpoint = published / "ablation_task_status.json"
            ready = False
            if checkpoint.exists():
                status = json.loads(checkpoint.read_text(encoding="utf-8"))
                ready = status.get("status") in {"done", "skipped"}
            archive = RESULTS_DIR / options.lib_name / key / "run_manifest.json"
            raw = RUNTIME_DIR / "runs" / options.lib_name / str(record["bug_id"]) / "results"
            if not ready and archive.exists() and all((raw / name).exists() for name in ("v1_baseline.json", "v2_results.json")):
                ready = json.loads(archive.read_text(encoding="utf-8")).get("status") == "success"
            yield ready
        finally:
            fcntl.flock(stream, fcntl.LOCK_UN)


def main(argv=None):
    options = build_parser().parse_args(argv)
    options.python = Path(
        os.path.abspath(str(options.python.expanduser()))
    )
    if options.test_python is not None:
        options.test_python = Path(
            os.path.abspath(str(options.test_python.expanduser()))
        )
    if options.conda_executable is not None:
        options.conda_executable = Path(
            os.path.abspath(str(options.conda_executable.expanduser()))
        )
    options.conda_env_root = Path(
        os.path.abspath(str(options.conda_env_root.expanduser()))
    )

    lib_file = Path(options.lib_file)
    if not lib_file.is_absolute():
        lib_file = DATABASE_DIR / lib_file

    records = parse_lib_file(lib_file)
    selected_bug_ids = parse_bug_ids(options.bug_ids)
    selected = select_records(
        records,
        options.start,
        options.end,
        selected_bug_ids,
    )
    joern_required = any(
        should_use_joern(options.joern, options.lib_name, record["bug_api"])
        for record in selected
    )
    validate_local_layout(options, lib_file, joern_required)
    repo_dir = ensure_repo(options.lib_gitname, options.repo_url)
    options.python = ensure_runner_python(
        options.python, bootstrap=options.bootstrap_runner
    )

    for record in selected:
        verify_commit(repo_dir, record["bug_version"])
        verify_commit(repo_dir, record["fix_version"])
        bugsinpy_record_metadata(options.lib_gitname, record)

    print(f"Loaded {len(records)} records from {lib_file}")
    if selected_bug_ids:
        print(f"Selected {len(selected)} records by bug_id: {selected_bug_ids}")
    else:
        print(f"Selected {len(selected)} records [{options.start}:{options.end}]")
    print(json.dumps(selected, ensure_ascii=False, indent=2))

    if options.preflight_only:
        print("Preflight passed.")
        return 0

    failures = []
    skipped = []
    for index, record in enumerate(selected, start=options.start):
        print(f"\nProcessing record #{index} (bug_id={record['bug_id']})")
        try:
            with ablation_record_lock(options, record) as ready:
                if ready:
                    print("Reusing completed isolated ablation record: %s" % record["bug_id"], flush=True)
                    continue
                if process_record(record, repo_dir, options) is False:
                    skipped.append(record["bug_id"])
                    write_skipped(
                        options.lib_name,
                        record,
                        "pipeline skipped this record before producing validated results",
                    )
        except Exception as error:
            failures.append(record["bug_id"])
            write_failure(options.lib_name, record, error)
            print(
                f"Record {record['bug_id']} execution failed: "
                f"{type(error).__name__}: {error}",
                file=sys.stderr,
            )
            if options.fail_fast:
                raise

    print(f"\n{'=' * 80}")
    print(
        "Done. Processed: %s, skipped: %s, failed: %s"
        % (len(selected), len(skipped), len(failures))
    )
    if skipped:
        print(f"Skipped bug IDs: {skipped}")
    if failures:
        print(f"Failed bug IDs: {failures}")
        return 1
    return 0


if __name__ == "__main__":
    if os.name == "nt" and not is_admin():
        relaunch_as_admin()
    try:
        sys.exit(main())
    except KeyboardInterrupt:
        print('Execution interrupted by the user.', file=sys.stderr)
        sys.exit(130)
    except Exception as error:
        print(f"Startup failed: {type(error).__name__}: {error}", file=sys.stderr)
        sys.exit(1)
