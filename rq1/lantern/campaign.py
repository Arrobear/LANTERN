#!/usr/bin/env python3
import ast
import argparse
import importlib.util
import itertools
import json
import math
import os
import re
import shutil
import subprocess
import sys
import time
import traceback
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from pathlib import Path

from lantern import base as rf
from runtime_config import save_config

ROOT = OUT = WORK = RESULTS = LOGS = TMP = EXEC_ROOT = DEPS_ROOT = None
REPLAY_PY = MIRROR_ROOT = T4P_SRC = None
PROJECT_PYTHONS = {}
CACHE_ROOTS = []
TARGET_LIMIT = 0
CHECKOUT_TIMEOUT = 120
PROJECT_CHECKOUT_TIMEOUTS = {
    'cookiecutter': 120,
    'httpie': 120,
    'matplotlib': 180,
    'pandas': 180,
    'scrapy': 300,
}
CHECKOUT_RETRIES = 1
FORCE_REBUILD_PROJECTS = {'expression', 'scrapy'}
MAX_DONE_SAMPLES = 0
BACKFILL_EXISTING_PRECISION = True
TEMP_SKIP_PROJECTS = set()
PROJECT_BATCH_SKIP_AFTER = {}
TEMP_SKIP_BUGS = set()


def configure(args):
    global ROOT, OUT, WORK, RESULTS, LOGS, TMP, EXEC_ROOT, DEPS_ROOT
    global REPLAY_PY, MIRROR_ROOT, T4P_SRC, PROJECT_PYTHONS, TARGETS, TARGET_LIMIT, MAX_DONE_SAMPLES, MANUAL_TARGETS
    ROOT = args.root.resolve()
    OUT = ROOT
    WORK = (args.work_root or ROOT / 'work').resolve()
    RESULTS, LOGS, TMP = OUT / 'results', OUT / 'logs', OUT / 'tmp'
    EXEC_ROOT = (args.exec_root or ROOT / 'exec').resolve()
    DEPS_ROOT = (args.deps_root or ROOT / 'deps').resolve()
    T4P_SRC = (args.tests4py_root.resolve() / 'src')
    if not (T4P_SRC / 'tests4py').is_dir():
        raise ValueError('--tests4py-root must contain src/tests4py')
    REPLAY_PY = args.test_python.resolve()
    MIRROR_ROOT = (args.mirror_root or ROOT / 'repos').resolve()
    PROJECT_PYTHONS = json.loads(args.python_map.read_text()) if args.python_map else {}
    PROJECT_PYTHONS = {key: str(Path(value).expanduser().resolve()) for key, value in PROJECT_PYTHONS.items()}
    selection = json.loads(args.samples.read_text())
    TARGETS = [(str(item['project']), int(item['bug_id'])) for item in selection]
    if not TARGETS or len(set(TARGETS)) != len(TARGETS):
        raise ValueError('samples must be nonempty and unique')
    MANUAL_TARGETS = {(str(item['project']), int(item['bug_id'])): item
                      for item in selection if item.get('targets') and item.get('paths')}
    TARGET_LIMIT = len(TARGETS)
    MAX_DONE_SAMPLES = args.max_done or TARGET_LIMIT
    save_config(ROOT, {"model": args.model, "coverup_model": args.coverup_model,
                       "base_url": args.base_url, "selection": selection,
                       "test_python": str(REPLAY_PY), "python_map": PROJECT_PYTHONS,
                       "tests4py_root": str(args.tests4py_root.resolve())})
    for directory in (WORK, RESULTS, LOGS, TMP, EXEC_ROOT):
        directory.mkdir(parents=True, exist_ok=True)
    rf.ROOT, rf.OUT, rf.WORK, rf.RESULTS, rf.LOGS = ROOT, OUT, WORK, RESULTS, LOGS
    rf.T4P_SRC, rf.PY, rf.COVERUP_PY = T4P_SRC, args.runner_python.resolve(), args.coverup_python.resolve()
    rf.BASE_URL, rf.MODEL, rf.MODEL_FOR_LANTERN = args.base_url, args.model, args.model
    rf.MODEL_FOR_COVERUP = args.coverup_model
    rf.TARGETS = TARGETS
    write_json(ROOT / 'selection.json', selection)


def parse_args():
    parser = argparse.ArgumentParser(description='Run LANTERN and CoverUp on selected Tests4Py samples.')
    parser.add_argument('--root', type=Path, required=True)
    parser.add_argument('--samples', type=Path, required=True)
    parser.add_argument('--tests4py-root', type=Path, required=True)
    parser.add_argument('--work-root', type=Path)
    parser.add_argument('--exec-root', type=Path)
    parser.add_argument('--deps-root', type=Path)
    parser.add_argument('--mirror-root', type=Path)
    parser.add_argument('--test-python', type=Path, default=Path(sys.executable))
    parser.add_argument('--runner-python', type=Path, default=Path(sys.executable))
    parser.add_argument('--coverup-python', type=Path, required=True)
    parser.add_argument('--python-map', type=Path, help='JSON mapping project names to Python executables')
    parser.add_argument('--max-done', type=int)
    parser.add_argument('--model', default=os.environ.get('RQ1_MODEL'))
    parser.add_argument('--coverup-model', default=os.environ.get('RQ1_COVERUP_MODEL'))
    parser.add_argument('--base-url', default=os.environ.get('OPENAI_BASE_URL'))
    args = parser.parse_args()
    if not args.model or not args.coverup_model or not args.base_url:
        parser.error('--model, --coverup-model and --base-url are required (or their environment variables)')
    if not (os.environ.get('RQ1_API_KEY') or os.environ.get('OPENAI_API_KEY')):
        parser.error('OPENAI_API_KEY or RQ1_API_KEY is required')
    return args
FAST_CHECKOUT_CODE = r'''
import importlib
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

from tests4py.projects import get_project

project_name, bug_id, kind, work_dir, mirror = sys.argv[1:]
bug_id = int(bug_id)
project_module = importlib.import_module(f'tests4py.projects.{project_name}')
project_module.register()
project = get_project(project_name, int(bug_id))
project.buggy = kind == 'buggy'
work_location = Path(work_dir) / project.get_identifier()
mirror = Path(mirror).resolve()

if work_location.exists():
    shutil.rmtree(work_location)
work_location.mkdir(parents=True, exist_ok=True)


def bare_git(*args):
    return subprocess.run(
        ['git', '--git-dir', str(mirror), *args],
        check=True,
        text=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
    ).stdout


def repo_git(*args, env=None, capture=False):
    result = subprocess.run(
        ['git', *args],
        cwd=work_location,
        env=env,
        check=True,
        text=True,
        stdout=subprocess.PIPE if capture else subprocess.DEVNULL,
        stderr=subprocess.STDOUT if capture else subprocess.DEVNULL,
    )
    return result.stdout if capture else ''


def archive(commit, pathspecs):
    if not pathspecs:
        return
    archive_command = ['git', '--git-dir', str(mirror), 'archive', commit]
    # A bare-repository archive with `.` can yield an empty tree on the NAS.
    # Omit pathspecs for projects that explicitly request a full archive.
    if pathspecs != ['.']:
        archive_command.extend(pathspecs)
    archive_process = subprocess.Popen(
        archive_command,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    extract = subprocess.run(
        ['tar', '-xf', '-', '-C', str(work_location)],
        stdin=archive_process.stdout,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.PIPE,
    )
    archive_process.stdout.close()
    archive_stderr = archive_process.stderr.read().decode('utf-8', errors='replace')
    archive_rc = archive_process.wait()
    if archive_rc != 0 or extract.returncode != 0:
        extract_error = extract.stderr.decode('utf-8', errors='replace')
        raise RuntimeError(
            f'archive failed rc={archive_rc}, tar rc={extract.returncode}: '
            f'{archive_stderr[-1000:]} {extract_error[-1000:]}'
        )


# Keep only a tiny Git history for the source files that LANTERN actually reads.
# The full extracted project remains available in the working tree for imports
# and pytest, but is not indexed by Git on the NAS.
repo_git('init', '-q')
repo_git('config', 'user.name', 'RQ1 Runner')
repo_git('config', 'user.email', 'rq1@local')
repo_git('config', 'status.showUntrackedFiles', 'no')
commit_env = os.environ.copy()
commit_env.update({
    'GIT_AUTHOR_DATE': '2000-01-01T00:00:00+0000',
    'GIT_COMMITTER_DATE': '2000-01-01T00:00:00+0000',
})
repo_git(
    'commit', '-q', '--allow-empty', '-m', 'tests4py buggy source base',
    env=commit_env,
)
base_commit = repo_git('rev-parse', 'HEAD', capture=True).strip()

included = list(project.included_files) or [str(path) for path in project.source_base]
normalized_included = [
    str(path).replace('\\', '/').strip('/') for path in included
    if str(path).replace('\\', '/').strip('/') not in {'', '.'}
]
for attr in ('test_files', 'relevant_test_files'):
    for item in getattr(project, attr, []) or []:
        normalized = str(item).split('::', 1)[0].replace('\\', '/').strip('/')
        if normalized and normalized not in normalized_included:
            normalized_included.append(normalized)
top_level_files = []
for line in bare_git('ls-tree', project.buggy_commit_id).splitlines():
    metadata, name = line.split('\t', 1)
    if metadata.split()[1] == 'blob':
        top_level_files.append(name)
base_pathspecs = top_level_files + normalized_included
if project_name == 'matplotlib':
        base_pathspecs.extend(['extern/', 'src/', 'lib/mpl_toolkits/'])
if project_name == 'expression':
    base_pathspecs.extend([
        'src/expression/evaluate.py',
        'src/expression/expr/arithmetic.py',
    ])
for path in project.excluded_files:
    normalized = str(path).replace('\\', '/').strip('/')
    if normalized:
        base_pathspecs.append(f':(exclude){normalized}')
def commit_has_path(path):
    path = path.replace('\\', '/').strip('/')
    if not path:
        return False
    return subprocess.run(
        ['git', '--git-dir', str(mirror), 'cat-file', '-e', f'{project.buggy_commit_id}:{path}'],
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    ).returncode == 0

if project_name in {'scrapy', 'expression'}:
    base_pathspecs = ['.']
else:
    base_pathspecs = [
        path for path in base_pathspecs
        if path.startswith(':(exclude)') or commit_has_path(path)
    ]
    if not base_pathspecs:
        base_pathspecs = ['.']
archive(project.buggy_commit_id, base_pathspecs)

repo_git('add', '-A')
base_tree = repo_git('write-tree', capture=True).strip()
base_commit = subprocess.run(
    ['git', 'commit-tree', base_tree],
    cwd=work_location,
    env=commit_env,
    input='tests4py buggy source base\n',
    text=True,
    check=True,
    stdout=subprocess.PIPE,
    stderr=subprocess.PIPE,
).stdout.strip()

project.patch(work_location)

parents = bare_git(
    'rev-list', '--parents', '-n', '1', project.fixed_commit_id,
).split()
if len(parents) > 2:
    changed_output = bare_git(
        'diff', '--name-only', project.buggy_commit_id, project.fixed_commit_id,
    )
else:
    changed_output = bare_git(
        'show', '--name-only', '--format=', project.fixed_commit_id,
    )
changed_files = [line for line in changed_output.splitlines() if line]
if kind == 'fixed':
    excluded = [
        str(path).replace('\\', '/').strip('/') + '/'
        for path in project.excluded_files
    ]
    fixed_files = [
        path for path in changed_files
        if not any(path.startswith(prefix) for prefix in excluded)
    ]
    statuses = bare_git(
        'diff', '--name-status', project.buggy_commit_id,
        project.fixed_commit_id,
    ).splitlines()
    deleted = set()
    for line in statuses:
        parts = line.split('\t')
        if parts and parts[0].startswith('D') and len(parts) > 1:
            deleted.add(parts[-1])
    for relative in deleted:
        target = work_location / relative
        if target.is_file() or target.is_symlink():
            target.unlink()
        elif target.is_dir():
            shutil.rmtree(target)
    restorable = [path for path in fixed_files if path not in deleted]
    if restorable:
        archive(project.fixed_commit_id, restorable)
    project.patch(work_location)
    tracked_fixed = [
        path for path in restorable
        if (work_location / path).is_file()
    ]
    if tracked_fixed:
        repo_git('add', '-f', '--', *tracked_fixed)
    fixed_tree = repo_git('write-tree', capture=True).strip()
    commit_result = subprocess.run(
        ['git', 'commit-tree', fixed_tree, '-p', base_commit],
        cwd=work_location,
        env=commit_env,
        input='tests4py fixed source state\n',
        text=True,
        check=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    fixed_commit = commit_result.stdout.strip()
    repo_git('update-ref', 'HEAD', fixed_commit)
else:
    fixed_files = []
    fixed_commit = base_commit

project.write_bug_info(work_location / 'tests4py_info.ini')
(work_location / 'tests4py_files.txt').write_text(';'.join(fixed_files))
(work_location / '.rq1_checkout.json').write_text(json.dumps({
    'base_commit': base_commit,
    'fixed_commit': fixed_commit,
    'changed_files': changed_files,
}))

# Copy small benchmark metadata used for diagnostics. Diversity test generation
# is intentionally omitted because RQ1 evaluates LANTERN/CoverUp generated tests.
resource_root = (
    Path(__import__('tests4py').__file__).resolve().parent
    / 'projects' / 'resources' / project_name / f'bug_{bug_id}'
)
for source_name, target_name in (
    ('requirements.txt', 'tests4py_requirements.txt'),
    ('harness.py', 'tests4py_harness.py'),
    ('fix.patch', 'tests4py_fix.patch'),
    ('explanation.md', 'tests4py_explanation.md'),
):
    source = resource_root / source_name
    if not source.exists() and source_name in {'requirements.txt', 'harness.py'}:
        source = resource_root.parent / source_name
    if source.exists():
        shutil.copy2(source, work_location / target_name)

print(work_location)
'''
MANUAL_TARGETS = {}


HUNK_RE = re.compile(r'^@@ -\d+(?:,\d+)? \+(\d+)(?:,\d+)? @@')


def patch_changed_lines(patch_path):
    changed = {}
    current = None
    new_line = None
    if not patch_path.exists():
        return changed
    for line in patch_path.read_text(encoding='utf-8', errors='replace').splitlines():
        if line.startswith('+++ '):
            name = line[4:].split('\t', 1)[0]
            current = name[2:] if name.startswith('b/') else None
            new_line = None
            continue
        match = HUNK_RE.match(line)
        if match:
            new_line = int(match.group(1))
            continue
        if current is None or new_line is None or not line:
            continue
        marker = line[0]
        if marker == '+':
            changed.setdefault(current, set()).add(new_line)
            new_line += 1
        elif marker == '-':
            changed.setdefault(current, set()).add(max(1, new_line))
        elif marker == ' ':
            new_line += 1
    return changed


def infer_patch_targets(repo_fixed, changed_files):
    line_map = patch_changed_lines(repo_fixed/'tests4py_fix.patch')
    targets = {}
    used_files = []
    for rel in changed_files:
        lines = line_map.get(rel, set())
        path = repo_fixed/rel
        if not lines or not path.exists():
            continue
        try:
            tree = ast.parse(path.read_text(encoding='utf-8', errors='replace'))
        except Exception:
            continue
        module = rf.module_name_for(rel)
        for node in tree.body:
            if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                continue
            if not any(node.lineno <= line <= getattr(node, 'end_lineno', node.lineno)
                       for line in lines):
                continue
            params = [arg.arg for arg in (*node.args.posonlyargs, *node.args.args)
                      if arg.arg not in {'self', 'cls'}]
            if not params:
                continue
            targets[f'{module}.{node.name}'] = params[:5]
            if rel not in used_files:
                used_files.append(rel)
            if len(targets) >= 3:
                return targets, used_files
    return targets, used_files


def project_test_python(project):
    return Path(PROJECT_PYTHONS.get(project, REPLAY_PY))


def project_test_env(project, run_id, repo):
    pythonpath = f'{repo}/lib:{repo}' if project == 'matplotlib' else f'{repo}/src:{repo}'
    env = native_build_env({'PYTHONPATH': pythonpath})
    if project == 'matplotlib':
        config_dir = EXEC_ROOT/f'{run_id}_mplconfig'
        config_dir.mkdir(parents=True, exist_ok=True)
        env.update({'MPLBACKEND': 'Agg', 'MPLCONFIGDIR': str(config_dir), 'MPLLOCALFREETYPE': '1'})
    return env


def native_build_env(env=None):
    """Inject the shared user-local C dependency prefix when it exists."""
    result = dict(env or {})
    include = DEPS_ROOT/'include'
    lib = DEPS_ROOT/'lib'
    if include.exists():
        result['CPPFLAGS'] = f'-I{include} {result.get("CPPFLAGS", "")}'.strip()
    if lib.exists():
        result['LDFLAGS'] = f'-L{lib} {result.get("LDFLAGS", "")}'.strip()
        result['LD_LIBRARY_PATH'] = f'{lib}:{result.get("LD_LIBRARY_PATH", "")}'.rstrip(':')
        result['PKG_CONFIG_PATH'] = f'{lib}/pkgconfig:{result.get("PKG_CONFIG_PATH", "")}'.rstrip(':')
    return result


def native_preflight(project):
    if os.environ.get('RQ1_ENV_PREFLIGHT', '1') == '0':
        return None
    if project == 'matplotlib':
        png_headers = [DEPS_ROOT/'include/png.h', Path('/usr/include/png.h')]
        if not any(path.exists() for path in png_headers):
            return 'missing native dependency: png.h; run setup_rq1_native_deps.sh first'
    return None


def patch_matplotlib_build(repo):
    import configparser

    setup_cfg = repo/'setup.cfg'
    config = configparser.ConfigParser()
    if setup_cfg.exists():
        config.read(setup_cfg)
    if not config.has_section('libs'):
        config.add_section('libs')
    # Tests4Py's system-FreeType workaround is macOS-specific.  The Linux
    # server has no FreeType development headers, so use Matplotlib's bundled
    # build instead.
    config.set('libs', 'system_freetype', 'False')
    with setup_cfg.open('w') as handle:
        config.write(handle)

    ft2font = repo/'src/ft2font.cpp'
    if ft2font.exists():
        content = ft2font.read_text(encoding='utf-8', errors='replace')
        content = content.replace(
            'tags = outline.tags + first;',
            'tags = (char *)(outline.tags + first);',
        )
        ft2font.write_text(content, encoding='utf-8')

    setup_py = repo/'setup.py'
    if setup_py.exists():
        content = setup_py.read_text(encoding='utf-8', errors='replace')
        content = content.replace(
            'namespace_packages=["mpl_toolkits"]',
            'namespace_packages=[]',
        )
        setup_py.write_text(content, encoding='utf-8')


def prepare_runtime_side(project, run_id, kind, repo):
    python = project_test_python(project)
    env = project_test_env(project, run_id, repo)
    preflight_error = native_preflight(project)
    if preflight_error:
        return {'rc': 125, 'python': str(python), 'env': env, 'error': preflight_error}
    marker = repo/'.rq1_runtime_ready.json'
    if marker.exists():
        try:
            cached = json.loads(marker.read_text())
            if cached.get('python') == str(python) and cached.get('project') == project:
                return {'rc': 0, 'python': str(python), 'env': env, 'cached': True}
        except Exception:
            pass

    if not python.exists():
        return {'rc': 127, 'python': str(python), 'env': env,
                'error': f'project test interpreter missing: {python}'}

    if project not in {'pandas', 'matplotlib'}:
        return {'rc': 0, 'python': str(python), 'env': env, 'cached': True}

    setup = {'rc': 0, 'out': '', 'seconds': 0}
    if project == 'pandas':
        shutil.rmtree(repo/'build', ignore_errors=True)
        for artifact in (repo/'pandas').rglob('*.so'):
            artifact.unlink(missing_ok=True)
        setup = run(
            [str(python), 'setup.py', 'build_ext', '--inplace', '--force', '--parallel', '8'],
            cwd=repo,
            timeout=1200,
            env=native_build_env({**env, 'CC': 'gcc'}),
            log=LOGS/f'{run_id}_{kind}_runtime_build.log',
        )
    elif project == 'matplotlib':
        shutil.rmtree(repo/'build', ignore_errors=True)
        for artifact in (repo/'lib').rglob('*.so'):
            artifact.unlink(missing_ok=True)
        patch_matplotlib_build(repo)
        setup = run(
            [str(python), 'setup.py', 'build_ext', '--inplace'],
            cwd=repo,
            timeout=1200,
            env=native_build_env(env),
            log=LOGS/f'{run_id}_{kind}_runtime_build.log',
        )
    if setup['rc'] != 0:
        return {'rc': setup['rc'], 'python': str(python), 'env': env,
                'error': setup['out'][-2000:], 'seconds': setup['seconds']}

    package = 'matplotlib' if project == 'matplotlib' else project
    preflight = run(
        [str(python), '-B', '-c', f'import {package}; print({package}.__file__)'],
        cwd=repo,
        timeout=120,
        env=env,
        log=LOGS/f'{run_id}_{kind}_runtime_import.log',
    )
    if preflight['rc'] != 0:
        return {'rc': preflight['rc'], 'python': str(python), 'env': env,
                'error': preflight['out'][-2000:], 'seconds': preflight['seconds']}

    marker.write_text(json.dumps({'project': project, 'python': str(python)}) + '\n')
    return {'rc': 0, 'python': str(python), 'env': env,
            'cached': False, 'seconds': setup['seconds'] + preflight['seconds']}


def classify_coverup_failure(run_id, coverup):
    log_path = LOGS/f'{run_id}_coverup.log'
    text = log_path.read_text(encoding='utf-8', errors='replace') if log_path.exists() else ''
    lowered = text.lower()
    if 'unrecognized arguments: --strict-data-files' in lowered:
        return 'pytest_plugin_error: pytest-remotedata missing'
    if 'modulenotfounderror' in lowered or 'importerror' in lowered or 'some modules seem to be missing' in lowered:
        return 'import_error: project dependency or compiled extension missing'
    if 'timeout' in lowered or coverup.get('coverup_rc') == 124:
        return 'timeout: CoverUp generation or coverage execution timed out'
    if 'error measuring coverage' in lowered:
        return 'coverage_error: initial pytest/slipcover run failed'
    return f"coverup_error: rc={coverup.get('coverup_rc')}"


def discover_targets(limit=TARGET_LIMIT):
    resources = T4P_SRC/'tests4py/projects/resources'
    targets = []
    for project_dir in sorted(path for path in resources.iterdir() if path.is_dir()):
        if project_dir.name in TEMP_SKIP_PROJECTS:
            continue
        for bug_dir in sorted(project_dir.glob('bug_*'), key=lambda p: int(p.name.split('_')[1])):
            bug_id = int(bug_dir.name.split('_')[1])
            if (project_dir.name, bug_id) in TEMP_SKIP_BUGS:
                continue
            targets.append((project_dir.name, bug_id))
            if len(targets) >= limit:
                return targets
    return targets


TARGETS = []


def now():
    return datetime.now(timezone.utc).isoformat()


def write_json(path, obj):
    tmp = path.with_suffix(path.suffix + '.tmp')
    tmp.write_text(json.dumps(obj, ensure_ascii=False, indent=2) + '\n')
    tmp.replace(path)


def progress(event):
    with (OUT/'progress.jsonl').open('a', encoding='utf-8') as f:
        f.write(json.dumps({'time': now(), **event}, ensure_ascii=False) + '\n')


def run(cmd, cwd=ROOT, timeout=300, env=None, log=None, input_data=None):
    cwd = ROOT if cwd is None else cwd
    merged = os.environ.copy()
    merged.update({
        'PYTHONDONTWRITEBYTECODE': '1',
        'PYTHONPATH': str(T4P_SRC),
        'PIP_DEFAULT_TIMEOUT': '120',
        'PIP_DISABLE_PIP_VERSION_CHECK': '1',
    })
    if env:
        merged.update(env)
    started = time.time()
    try:
        p = subprocess.run(cmd, cwd=str(cwd), env=merged, text=True,
                           input=input_data,
                           stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                           timeout=timeout)
        rc = p.returncode
        out = p.stdout or ''
    except subprocess.TimeoutExpired as exc:
        rc = 124
        out = (exc.stdout or '') if isinstance(exc.stdout, str) else ''
        out += f'\nTIMEOUT after {timeout}s\n'
    if log:
        Path(log).write_text(out, encoding='utf-8', errors='replace')
    return {'rc': rc, 'out': out, 'seconds': time.time() - started}


def cache_roots():
    roots = []
    for root in CACHE_ROOTS:
        roots.append(root/'work')
        roots.extend(sorted(root.glob('archive*/work'), reverse=True))
    return roots


def find_cached(run_id, kind):
    for root in cache_roots():
        src = root/f'{run_id}_{kind}'
        if not src.exists():
            continue
        try:
            rf.locate_repo(src)
            return src
        except Exception:
            continue
    return None


def has_project_mirror(project):
    return (MIRROR_ROOT/f'{project}.git').exists()


def get_checkout(project, bug_id, kind, dest):
    run_id = f'{project}_{bug_id}'
    force_rebuild = project in FORCE_REBUILD_PROJECTS
    if dest.exists() and not force_rebuild:
        try:
            existing_repo = rf.locate_repo(dest)
            metadata_path = existing_repo/'.rq1_checkout.json'
            if metadata_path.exists():
                metadata = json.loads(metadata_path.read_text())
                if project == 'matplotlib' and not (
                    (existing_repo/'extern/agg24-svn').exists()
                    and (existing_repo/'src/_backend_agg.cpp').exists()
                ):
                    raise RuntimeError('legacy matplotlib build assets missing; rebuilding checkout')
                return {
                    'rc': 0,
                    'source': 'existing_archive_checkout',
                    'repo': str(existing_repo),
                    'seconds': 0,
                    **metadata,
                }
        except Exception:
            pass
    src = None if force_rebuild else find_cached(run_id, kind)
    if dest.exists():
        shutil.rmtree(dest)
    if src:
        shutil.copytree(src, dest)
        return {'rc': 0, 'source': str(src), 'repo': str(rf.locate_repo(dest)), 'seconds': 0}
    if not has_project_mirror(project):
        return {'rc': 125, 'source': 'precheck',
                'error': f'no cached checkout and no local mirror for {project}',
                'seconds': 0}
    checkout_timeout = PROJECT_CHECKOUT_TIMEOUTS.get(project, CHECKOUT_TIMEOUT)
    mirror = MIRROR_ROOT/f'{project}.git'
    result = run(
        [str(rf.PY), '-c', FAST_CHECKOUT_CODE,
         project, str(bug_id), kind, str(dest), str(mirror)],
        timeout=checkout_timeout,
        env={
            'PYTHONDONTWRITEBYTECODE': '',
            'PYTHONPYCACHEPREFIX': str(OUT/'pycache'),
        },
        log=LOGS/f'{run_id}_checkout_{kind}.log',
    )
    if result['rc'] == 0 and not dest.exists():
        return {'rc': 126, 'source': 'checkout',
                'error': 'checkout returned success but destination directory is missing',
                'seconds': result['seconds']}
    for attempt in range(CHECKOUT_RETRIES):
        if result['rc'] == 0:
            break
        result = run(
            [str(rf.PY), '-c', FAST_CHECKOUT_CODE,
             project, str(bug_id), kind, str(dest), str(mirror)],
            timeout=checkout_timeout,
            env={
                'PYTHONDONTWRITEBYTECODE': '',
                'PYTHONPYCACHEPREFIX': str(OUT/'pycache'),
            },
            log=LOGS/f'{run_id}_checkout_{kind}_retry{attempt + 1}.log',
        )
    if result['rc'] != 0:
        return {'rc': result['rc'], 'source': 'checkout',
                'error': result['out'][-1000:], 'seconds': result['seconds']}
    try:
        repo = rf.locate_repo(dest)
    except Exception as exc:
        return {'rc': 126, 'source': 'checkout',
                'error': f'checkout completed but repo not found: {exc}',
                'seconds': result['seconds']}
    metadata = {}
    metadata_path = repo/'.rq1_checkout.json'
    if metadata_path.exists():
        metadata = json.loads(metadata_path.read_text())
    return {'rc': 0, 'source': 'archive_checkout', 'repo': str(repo),
            'seconds': result['seconds'], **metadata}


def stage_execution_repos(run_id, fixed_repo, buggy_repo):
    staged = {}
    for kind, source in (('fixed', fixed_repo), ('buggy', buggy_repo)):
        destination = EXEC_ROOT/f'{run_id}_{kind}'
        source_marker = source/'.rq1_checkout.json'
        signature = source_marker.read_text() if source_marker.exists() else str(source)
        stage_marker = destination/'.rq1_stage_source'
        reuse = False
        if destination.exists() and stage_marker.exists():
            try:
                reuse = stage_marker.read_text() == signature
            except Exception:
                reuse = False
        if run_id.startswith('matplotlib_') and not (
            (destination/'extern/agg24-svn').exists()
            and (destination/'src/_backend_agg.cpp').exists()
        ):
            reuse = False
        if not reuse:
            if destination.exists():
                shutil.rmtree(destination)
            shutil.copytree(source, destination, symlinks=True)
            stage_marker.write_text(signature)
        staged[kind] = destination
    return staged['fixed'], staged['buggy']


def call_api_batch(repo, api, args_batch, python=REPLAY_PY, env=None, per_call_timeout=5):
    python = python or REPLAY_PY
    if len(args_batch) > 200:
        results = []
        for offset in range(0, len(args_batch), 200):
            results.extend(call_api_batch(
                repo, api, args_batch[offset:offset + 200], python=python,
                env=env, per_call_timeout=per_call_timeout,
            ))
        return results
    parts = api.split('.')
    module = '.'.join(parts[:-1])
    func = parts[-1]
    code = r'''
import importlib, json, multiprocessing as mp, sys
module_name = sys.argv[1]
func_name = sys.argv[2]
args_batch = json.loads(sys.stdin.read())
per_call_timeout = float(sys.argv[3])

try:
    mod = importlib.import_module(module_name)
    obj = getattr(mod, func_name)
    import_error = None
except Exception as exc:
    obj = None
    import_error = {'kind': 'exception', 'type': type(exc).__name__, 'message': str(exc)}


def invoke(send_conn, args):
    try:
        value = obj(*args)
        try:
            json.dumps(value)
            result = {'kind': 'return', 'value': value}
        except Exception:
            result = {'kind': 'return_repr', 'value': repr(value)}
    except Exception as exc:
        result = {'kind': 'exception', 'type': type(exc).__name__, 'message': str(exc)}
    try:
        send_conn.send(result)
    finally:
        send_conn.close()


results = []
if import_error is not None:
    results = [import_error for _ in args_batch]
else:
    context = mp.get_context('fork')
    for args in args_batch:
        receive_conn, send_conn = context.Pipe(duplex=False)
        process = context.Process(target=invoke, args=(send_conn, args))
        process.start()
        send_conn.close()
        process.join(per_call_timeout)
        if process.is_alive():
            process.terminate()
            process.join(1)
            result = {'kind': 'runner_error', 'rc': 124, 'output': 'per-input timeout'}
        elif receive_conn.poll():
            result = receive_conn.recv()
        else:
            result = {'kind': 'runner_error', 'rc': process.exitcode, 'output': 'worker exited without result'}
        receive_conn.close()
        results.append(result)

print('__RQ1_BATCH__' + json.dumps(results, ensure_ascii=False))
'''
    timeout = min(900, max(60, 60 + len(args_batch) * (per_call_timeout + 1)))
    result = run([str(python), '-B', '-c', code, module, func,
                  str(per_call_timeout)],
                 cwd=repo, timeout=timeout,
                 env={'PYTHONPATH': f'{repo}/src:{repo}', **(env or {})},
                 input_data=json.dumps(args_batch))
    if result['rc'] != 0:
        error = {'kind': 'runner_error', 'rc': result['rc'], 'output': result['out'][-500:]}
        return [error for _ in args_batch]
    try:
        marker = next(
            line for line in reversed(result['out'].splitlines())
            if line.startswith('__RQ1_BATCH__')
        )
        values = json.loads(marker[len('__RQ1_BATCH__'):])
        if len(values) != len(args_batch):
            raise ValueError('batch result length mismatch')
        return values
    except Exception:
        error = {'kind': 'runner_parse_error', 'output': result['out'][-500:]}
        return [error for _ in args_batch]


def acceptable_fixed(result):
    return result.get('kind') in {'return', 'return_repr'}


MEMORY_ADDRESS_RE = re.compile(r'0x[0-9a-fA-F]+')


def comparable_value(result):
    def normalize(value):
        if isinstance(value, float) and math.isnan(value):
            return ('__rq1_float__', 'nan')
        if isinstance(value, list):
            return [normalize(item) for item in value]
        if isinstance(value, dict):
            return {key: normalize(item) for key, item in value.items()}
        return value

    value = result.get('value')
    if result.get('kind') == 'return_repr' and isinstance(value, str):
        value = MEMORY_ADDRESS_RE.sub('0xADDR', value)
    return normalize(value)


def differs(fixed, buggy):
    if buggy.get('kind') in {'runner_error', 'runner_parse_error'}:
        return False
    if fixed.get('kind') != buggy.get('kind'):
        return True
    if fixed.get('kind') == 'exception':
        return fixed.get('type') != buggy.get('type') or fixed.get('message') != buggy.get('message')
    return comparable_value(fixed) != comparable_value(buggy)


def has_stale_lantern_hits(row):
    for hit in (row.get('lantern') or {}).get('hits', []):
        if not differs(hit.get('fixed') or {}, hit.get('buggy') or {}):
            return True
    return False


def replay_lantern(run_id, repo_fixed, repo_buggy, artifact,
                fixed_python=REPLAY_PY, buggy_python=REPLAY_PY,
                fixed_env=None, buggy_env=None):
    hits = []
    invalid_fixed = 0
    total = 0
    valid = 0
    for api, params in artifact['input_seeds'].items():
        names = list(params)
        values = [params[name] for name in names]
        remaining = 2000 - total
        args_batch = [list(combo) for combo in itertools.islice(
            itertools.product(*values), remaining
        )]
        total += len(args_batch)
        fixed_results = call_api_batch(
            repo_fixed, api, args_batch, python=fixed_python, env=fixed_env
        )
        valid_args = []
        valid_fixed = []
        for args, fixed in zip(args_batch, fixed_results):
            if not acceptable_fixed(fixed):
                invalid_fixed += 1
                continue
            valid += 1
            valid_args.append(args)
            valid_fixed.append(fixed)
        buggy_results = call_api_batch(
            repo_buggy, api, valid_args, python=buggy_python, env=buggy_env
        )
        for args, fixed, buggy in zip(valid_args, valid_fixed, buggy_results):
            if differs(fixed, buggy):
                hits.append({'api': api, 'args': args, 'fixed': fixed, 'buggy': buggy})
        if total >= 2000:
            break
    precision = len(hits) / valid if valid else None
    recall = {
        'method': 'lantern',
        'combination_count_checked': total,
        'valid_test_count': valid,
        'invalid_fixed_count': invalid_fixed,
        'hit_count': len(hits),
        'hits': hits[:10],
        'bug_recalled': bool(hits),
        'recall': 1 if hits else 0,
        'precision': precision,
        'f1': (2 * precision / (1 + precision)) if precision is not None and hits else 0,
    }
    write_json(RESULTS/f'{run_id}_lantern_recall.json', recall)
    return recall


def collect_coverup_nodes(test_python, repo, test_file, env):
    try:
        relative = test_file.relative_to(repo)
    except ValueError:
        relative = Path('coverup_tests') / test_file.name
    result = run([str(test_python), '-B', '-m', 'pytest', '--collect-only', '-q', '-o', 'addopts=', str(relative)], cwd=repo, timeout=60, env={'PYTHONPATH': f'{repo}/src:{repo}', **(env or {})})
    if result['rc'] != 0:
        return []
    return [line.strip().split()[0] for line in result['out'].splitlines() if '::' in line and '.py::' in line and not line.strip().startswith('=')]


def score_coverup_precision(run_id, repo_fixed, repo_buggy, coverup,
                            fixed_python=REPLAY_PY, buggy_python=REPLAY_PY,
                            fixed_env=None, buggy_env=None):
    fixed_python = fixed_python or REPLAY_PY
    buggy_python = buggy_python or REPLAY_PY
    files = [Path(path) for path in coverup.get('accepted_test_files') or []]
    revealing = []
    valid = 0
    valid_files = 0
    for test_file in files:
        nodes = collect_coverup_nodes(fixed_python, repo_fixed, test_file, fixed_env)
        if not nodes: continue
        valid_files += 1
        for node in nodes:
            fixed = run([str(fixed_python), '-m', 'pytest', '-q', '-o', 'addopts=', node], cwd=repo_fixed, timeout=45, env={'PYTHONPATH': f'{repo_fixed}/src:{repo_fixed}', **(fixed_env or {})})
            if fixed['rc'] != 0: continue
            valid += 1
            buggy = run([str(buggy_python), '-m', 'pytest', '-q', '-o', 'addopts=', node], cwd=repo_buggy, timeout=45, env={'PYTHONPATH': f'{repo_buggy}/src:{repo_buggy}', **(buggy_env or {})})
            if buggy['rc'] != 0: revealing.append({'test_node': node, 'buggy_rc': buggy['rc'], 'buggy_tail': buggy['out'][-500:]})
    precision = len(revealing) / valid if valid else 0.0
    coverup['valid_test_count'] = valid
    coverup['valid_test_file_count'] = valid_files
    coverup['bug_revealing_test_count'] = len(revealing)
    coverup['bug_revealing_tests'] = revealing[:10]
    coverup['precision'] = precision
    coverup['f1'] = (2 * precision / (1 + precision)) if precision is not None and coverup.get('bug_recalled') else 0
    write_json(RESULTS/f'{run_id}_coverup_precision.json', {
        'run_id': run_id,
        'valid_test_count': valid,
        'bug_revealing_test_count': len(revealing),
        'precision': precision,
        'revealing': revealing,
    })
    return coverup


def persist_coverup_tests(run_id, coverup):
    persistent_dir = RESULTS/f'{run_id}_coverup_tests'
    if persistent_dir.exists():
        shutil.rmtree(persistent_dir)
    persistent_dir.mkdir(parents=True)
    persisted = []
    for source_path in coverup.get('accepted_test_files') or []:
        source = Path(source_path)
        if not source.exists():
            continue
        destination = persistent_dir/source.name
        shutil.copy2(source, destination)
        persisted.append(str(destination))
    coverup['execution_test_files'] = coverup.get('accepted_test_files') or []
    coverup['accepted_test_files'] = persisted
    return coverup


def ensure_precision_metrics(row):
    if row.get('status') != 'done' or not row.get('fixed_repo') or not row.get('buggy_repo'):
        return row
    fixed_repo = Path(row['fixed_repo'])
    buggy_repo = Path(row['buggy_repo'])
    run_id = row.get('run_id') or f"{row.get('project')}_{row.get('bug_id')}"
    if row.get('lantern') and row['lantern'].get('precision') is None and row.get('lantern_seed_path'):
        seed_path = Path(row['lantern_seed_path'])
        if seed_path.exists():
            try:
                artifact = json.loads(seed_path.read_text())
                row['lantern'] = replay_lantern(run_id, fixed_repo, buggy_repo, artifact)
            except Exception as exc:
                row['lantern_precision_error'] = str(exc)
    if row.get('coverup') and (row['coverup'].get('precision') is None or os.environ.get('RQ1_RECALC_COVERUP_NODES') == '1'):
        try:
            sources=[Path(path) for path in row['coverup'].get('accepted_test_files') or []]
            fixed_tests,buggy_tests=fixed_repo/'coverup_tests',buggy_repo/'coverup_tests'; fixed_tests.mkdir(exist_ok=True); buggy_tests.mkdir(exist_ok=True); restored=[]
            for source in sources:
                if source.exists():
                    destination=fixed_tests/source.name; shutil.copy2(source,destination); shutil.copy2(source,buggy_tests/source.name); restored.append(str(destination))
            if restored: row['coverup']['accepted_test_files']=restored
            row['coverup'] = score_coverup_precision(run_id, fixed_repo, buggy_repo, row['coverup'])
        except Exception as exc:
            row['coverup_precision_error'] = str(exc)
    if row.get('lantern') and not row['lantern'].get('valid_test_count'):
        row.update(
            status='skipped',
            note='paired skip: LANTERN produced no inputs that execute successfully on fixed version',
        )
    return row


def update_summary(rows):
    valid = [row for row in rows if row.get('status') == 'done'
             and row.get('lantern') and row.get('coverup')]
    lantern_hits = sum(1 for row in valid if row['lantern'].get('bug_recalled'))
    coverup_hits = sum(1 for row in valid if row['coverup'].get('bug_recalled'))
    lantern_valid_tests = sum(row['lantern'].get('valid_test_count') or 0 for row in valid)
    lantern_revealing_tests = sum(row['lantern'].get('hit_count') or 0 for row in valid)
    coverup_valid_tests = sum(row['coverup'].get('valid_test_count') or 0 for row in valid)
    coverup_revealing_tests = sum(row['coverup'].get('bug_revealing_test_count') or 0 for row in valid)
    lantern_recall = lantern_hits / len(valid) if valid else None
    coverup_recall = coverup_hits / len(valid) if valid else None
    lantern_precision_complete = all(
        row['lantern'].get('precision') is not None for row in valid
    )
    coverup_precision_complete = all(
        row['coverup'].get('precision') is not None for row in valid
    )
    lantern_precision = (
        lantern_revealing_tests / lantern_valid_tests
        if lantern_precision_complete and lantern_valid_tests else None
    )
    coverup_precision = (
        coverup_revealing_tests / coverup_valid_tests
        if coverup_precision_complete and coverup_valid_tests else None
    )
    lantern_f1 = (
        None if lantern_precision is None else
        2 * lantern_precision * lantern_recall / (lantern_precision + lantern_recall)
        if lantern_recall else 0
    )
    coverup_f1 = (
        None if coverup_precision is None else
        2 * coverup_precision * coverup_recall / (coverup_precision + coverup_recall)
        if coverup_recall else 0
    )
    agg = {
        'paired_total': len(valid),
        'lantern': {
            'hits': lantern_hits,
            'recall': lantern_recall,
            'bug_revealing_tests': lantern_revealing_tests,
            'valid_tests': lantern_valid_tests,
            'precision': lantern_precision,
            'precision_complete': lantern_precision_complete,
            'f1': lantern_f1,
        },
        'coverup': {
            'hits': coverup_hits,
            'recall': coverup_recall,
            'bug_revealing_tests': coverup_revealing_tests,
            'valid_tests': coverup_valid_tests,
            'precision': coverup_precision,
            'precision_complete': coverup_precision_complete,
            'f1': coverup_f1,
        },
    }
    summary = {
        'updated_at': now(),
        'scope': f'paired first-{TARGET_LIMIT}; resume enabled; checkout timeout {CHECKOUT_TIMEOUT}s; sample counted only if both methods can run',
        'model': rf.MODEL_FOR_LANTERN,
        'base_url': rf.BASE_URL,
        'aggregate': agg,
        'rows': rows,
    }
    write_json(OUT/'summary.json', summary)
    lines = [
        '# Paired LANTERN vs CoverUp',
        '',
        f'Updated: {summary["updated_at"]}',
        '',
        '| Bug | Status | LANTERN R | LANTERN P | LANTERN F1 | CoverUp R | CoverUp P | CoverUp F1 | CoverUp Tests | Note |',
        '|---|---|---:|---:|---:|---:|---:|---:|---:|---|',
    ]
    for row in rows:
        lantern = row.get('lantern') or {}
        coverup = row.get('coverup') or {}
        lines.append(
            f"| {row.get('project')}#{row.get('bug_id')} | {row.get('status')} | "
            f"{lantern.get('recall')} | {lantern.get('precision')} | {lantern.get('f1')} | "
            f"{coverup.get('recall')} | {coverup.get('precision')} | {coverup.get('f1')} | "
            f"{coverup.get('accepted_test_count')} | {str(row.get('note', ''))[:120]} |"
        )
    lines += ['', f'Aggregate Paired: {agg}']
    (OUT/'summary.md').write_text('\n'.join(lines) + '\n')


def process(project, bug_id):
    run_id = f'{project}_{bug_id}'
    progress({'event': 'start_bug', 'project': project, 'bug_id': bug_id})
    row = {'project': project, 'bug_id': bug_id, 'run_id': run_id,
           'status': 'started', 'started_at': now()}
    fixed = WORK/f'{run_id}_fixed'
    buggy = WORK/f'{run_id}_buggy'
    with ThreadPoolExecutor(max_workers=2) as executor:
        fixed_future = executor.submit(get_checkout, project, bug_id, 'fixed', fixed)
        buggy_future = executor.submit(get_checkout, project, bug_id, 'buggy', buggy)
        fixed_checkout = fixed_future.result()
        buggy_checkout = buggy_future.result()
    row['checkout'] = {'fixed': fixed_checkout, 'buggy': buggy_checkout}
    if fixed_checkout['rc'] != 0 or buggy_checkout['rc'] != 0:
        row.update(status='skipped', note='paired skip: checkout failed for at least one side')
        return row

    fixed_repo = Path(fixed_checkout['repo'])
    buggy_repo = Path(buggy_checkout['repo'])
    row['persistent_fixed_repo'] = str(fixed_repo)
    row['persistent_buggy_repo'] = str(buggy_repo)
    if 'changed_files' in fixed_checkout:
        buggy_commit = fixed_checkout['base_commit']
        fixed_commit = fixed_checkout['fixed_commit']
        changed = fixed_checkout['changed_files']
    else:
        buggy_commit = rf.git(buggy_repo, 'rev-parse', 'HEAD')
        fixed_commit = rf.ensure_clean_commit(
            fixed_repo, f'tests4py fixed state for paired {run_id}'
        )
        changed = rf.git(
            fixed_repo, 'diff', '--name-only', buggy_commit, fixed_commit
        ).splitlines()
        if not changed:
            changed = rf.git(
                fixed_repo, 'diff', '--name-only', 'HEAD~1', 'HEAD'
            ).splitlines()
    changed = [path for path in changed if rf.is_impl_py(path)]
    row['changed_files'] = changed
    if not changed:
        row.update(status='skipped', note='paired skip: no changed implementation Python files')
        return row

    targets, used_files = infer_patch_targets(fixed_repo, changed)
    manual = MANUAL_TARGETS.get((project, bug_id))
    if manual and (not targets or not used_files):
        targets = manual['targets']
        used_files = manual['paths']
        row['manual_target_reason'] = manual['reason']
    row['targets'] = targets
    if not targets or not used_files:
        row.update(status='skipped', note='paired skip: no simple LANTERN-compatible function target')
        return row

    paths = used_files[:3]
    row['paths'] = paths
    fixed_repo, buggy_repo = stage_execution_repos(run_id, fixed_repo, buggy_repo)
    row['fixed_repo'] = str(fixed_repo)
    row['buggy_repo'] = str(buggy_repo)
    seed_path = RESULTS/f'{run_id}_lantern_seeds.json'
    artifact = None
    error = None
    if seed_path.exists():
        try:
            artifact = json.loads(seed_path.read_text())
            row['lantern_seed_source'] = 'reused existing artifact'
        except Exception as exc:
            error = f'invalid existing artifact: {exc}'
    if artifact is None:
        seed_path, artifact, error = rf.generate_lantern(
            run_id, fixed_repo, buggy_commit, fixed_commit, targets, paths
        )
        row['lantern_seed_source'] = 'generated'
    row['lantern_seed_path'] = str(seed_path) if seed_path else None
    if not artifact:
        row.update(status='skipped', note=f'paired skip: LANTERN generation failed: {error}')
        return row

    fixed_runtime = prepare_runtime_side(project, run_id, 'fixed', fixed_repo)
    buggy_runtime = prepare_runtime_side(project, run_id, 'buggy', buggy_repo)
    row['runtime'] = {'fixed': fixed_runtime, 'buggy': buggy_runtime}
    if fixed_runtime['rc'] != 0 or buggy_runtime['rc'] != 0:
        details = fixed_runtime.get('error') or buggy_runtime.get('error') or 'unknown runtime error'
        row.update(
            status='skipped',
            note=f'paired skip: project runtime build/import failed: {details[-500:]}',
        )
        return row

    fixed_python = Path(fixed_runtime['python'])
    buggy_python = Path(buggy_runtime['python'])
    fixed_env = fixed_runtime['env']
    buggy_env = buggy_runtime['env']
    row['lantern'] = replay_lantern(
        run_id,
        fixed_repo,
        buggy_repo,
        artifact,
        fixed_python=fixed_python,
        buggy_python=buggy_python,
        fixed_env=fixed_env,
        buggy_env=buggy_env,
    )
    if not row['lantern'].get('valid_test_count'):
        row.update(
            status='skipped',
            note='paired skip: LANTERN produced no inputs that execute successfully on fixed version',
        )
        return row

    coverup_env = fixed_env.copy()
    row['coverup'] = rf.run_coverup(
        run_id,
        fixed_repo,
        buggy_repo,
        paths,
        test_python=fixed_python,
        test_env=coverup_env,
    )
    if row['coverup'].get('coverup_rc') != 0 and not row['coverup'].get('accepted_test_files'):
        row['coverup'] = score_coverup_precision(
            run_id, fixed_repo, buggy_repo, row['coverup'],
            fixed_python=fixed_python, buggy_python=buggy_python,
            fixed_env=fixed_env, buggy_env=buggy_env,
        )
        row.update(
            status='done', finished_at=now(),
            note=f'paired skip: {classify_coverup_failure(run_id, row["coverup"])}',
        )
        return row
    row['coverup'] = score_coverup_precision(
        run_id,
        fixed_repo,
        buggy_repo,
        row['coverup'],
        fixed_python=fixed_python,
        buggy_python=buggy_python,
        fixed_env=fixed_env,
        buggy_env=buggy_env,
    )
    row['coverup'] = persist_coverup_tests(run_id, row['coverup'])
    row.update(status='done', finished_at=now())
    return row


def main():
    configure(parse_args())
    rows = []
    if (OUT/'summary.json').exists():
        try:
            rows = json.loads((OUT/'summary.json').read_text()).get('rows', [])
        except Exception:
            rows = []
    retryable_notes = (
        'paired skip: checkout failed for at least one side',
        'paired skip: project-level batch skip after repeated checkout failures',
        'paired skip: CoverUp execution/environment failed',
    )
    retry_projects = {
        item.strip() for item in os.environ.get('RQ1_RETRY_PROJECTS', '').split(',')
        if item.strip()
    }
    retry_bugs = {
        tuple(item.strip().split('#', 1)) for item in os.environ.get('RQ1_RETRY_BUGS', '').split(',')
        if '#' in item
    }
    retry_coverup_timeouts = os.environ.get('RQ1_RETRY_COVERUP_TIMEOUTS') == '1'
    retry_stale_lantern_hits = os.environ.get('RQ1_RETRY_STALE_LANTERN_HITS') == '1'
    rows = [
        row for row in rows
        if row.get('project') not in retry_projects
        and (str(row.get('project')), str(row.get('bug_id'))) not in retry_bugs
        and not (
            retry_coverup_timeouts
            and (row.get('coverup') or {}).get('coverup_rc') == 124
        )
        and row.get('note') not in retryable_notes
        and not str(row.get('note', '')).startswith('fatal: bad object')
        and not (retry_stale_lantern_hits and has_stale_lantern_hits(row))
    ]
    if BACKFILL_EXISTING_PRECISION:
        rows = [ensure_precision_metrics(row) for row in rows]
    complete = {(row.get('project'), row.get('bug_id'))
                for row in rows if row.get('status') in {'done', 'skipped'}}
    checkout_failures = {}
    for row in rows:
        if row.get('status') == 'skipped' and 'checkout failed' in str(row.get('note', '')):
            checkout_failures[row.get('project')] = checkout_failures.get(row.get('project'), 0) + 1
    update_summary(rows)
    for project, bug_id in TARGETS:
        valid = [row for row in rows if row.get('status') == 'done'
                 and row.get('lantern') and row.get('coverup')]
        if len(valid) >= MAX_DONE_SAMPLES:
            break
        if (project, bug_id) in complete:
            continue
        if checkout_failures.get(project, 0) >= PROJECT_BATCH_SKIP_AFTER.get(project, float('inf')):
            row = {
                'project': project,
                'bug_id': bug_id,
                'run_id': f'{project}_{bug_id}',
                'status': 'skipped',
                'note': 'paired skip: project-level batch skip after repeated checkout failures',
                'finished_at': now(),
            }
            rows.append(row)
            complete.add((project, bug_id))
            update_summary(rows)
            progress({'event': 'finish_bug', 'project': project, 'bug_id': bug_id,
                      'status': row.get('status'), 'lantern': None,
                      'coverup': None, 'note': row.get('note')})
            continue
        try:
            row = process(project, bug_id)
        except Exception as exc:
            row = {
                'project': project,
                'bug_id': bug_id,
                'run_id': f'{project}_{bug_id}',
                'status': 'error',
                'note': str(exc),
                'traceback': traceback.format_exc(),
                'finished_at': now(),
            }
        rows.append(row)
        if row.get('status') == 'skipped' and 'checkout failed' in str(row.get('note', '')):
            checkout_failures[project] = checkout_failures.get(project, 0) + 1
        update_summary(rows)
        progress({'event': 'finish_bug', 'project': project, 'bug_id': bug_id,
                  'status': row.get('status'), 'lantern': row.get('lantern'),
                  'coverup': row.get('coverup'), 'note': row.get('note')})
    progress({'event': 'all_done'})


if __name__ == '__main__':
    main()
