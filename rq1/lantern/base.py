#!/usr/bin/env python3
import ast
import itertools
import json
import os
import signal
import shutil
import subprocess
import sys
import time
import traceback
from datetime import datetime, timezone
from pathlib import Path, PurePosixPath

ROOT = T4P_SRC = PY = COVERUP_PY = OUT = WORK = RESULTS = LOGS = None
LANTERN_SRC = Path(__file__).resolve().parent
MODEL = MODEL_FOR_LANTERN = MODEL_FOR_COVERUP = BASE_URL = None
MAX_LANTERN_SOURCE_CHARS = 24000

TARGETS = []

EXCLUDE_PARTS = {'test', 'tests', 'testing', 'docs', 'doc', 'examples', 'example', '.github'}
EXCLUDE_NAMES = {'setup.py', 'conftest.py'}


def now():
    return datetime.now(timezone.utc).isoformat()


def write_json(path, obj):
    tmp = path.with_suffix(path.suffix + '.tmp')
    tmp.write_text(json.dumps(obj, ensure_ascii=False, indent=2) + '\n')
    tmp.replace(path)


def append_progress(event):
    event = {'time': now(), **event}
    with (OUT/'progress.jsonl').open('a', encoding='utf-8') as f:
        f.write(json.dumps(event, ensure_ascii=False) + '\n')


def run(cmd, cwd=ROOT, timeout=300, env=None, log=None, check=False):
    cwd = ROOT if cwd is None else cwd
    e = os.environ.copy()
    e.update({
        'PYTHONDONTWRITEBYTECODE': '1',
        'PYTHONPATH': str(T4P_SRC),
    })
    if env:
        e.update(env)
    started = time.time()
    process = subprocess.Popen(
        cmd,
        cwd=str(cwd),
        env=e,
        text=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        start_new_session=True,
    )
    try:
        out, _ = process.communicate(timeout=timeout)
        out = out or ''
        rc = process.returncode
    except subprocess.TimeoutExpired as exc:
        out = (exc.stdout or '') if isinstance(exc.stdout, str) else ''
        try:
            os.killpg(process.pid, signal.SIGTERM)
            process.wait(timeout=5)
        except (ProcessLookupError, subprocess.TimeoutExpired):
            try:
                os.killpg(process.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            process.wait()
        out += f'\nTIMEOUT after {timeout}s\n'
        rc = 124
    if log:
        Path(log).write_text(out, encoding='utf-8', errors='replace')
    if check and rc != 0:
        raise RuntimeError(f'command failed rc={rc}: {cmd}\n{out[-2000:]}')
    return {'rc': rc, 'out': out, 'seconds': time.time() - started}


def t4p(*args, timeout=600, log=None):
    code = 'from tests4py.cli import main; import sys; main(*sys.argv[1:])'
    return run([str(PY), '-B', '-c', code, *args], timeout=timeout, log=log)


def locate_repo(work_dir):
    work_dir = Path(work_dir)
    raw_candidates = []
    if work_dir.exists():
        raw_candidates.append(work_dir)
        raw_candidates.extend(child for child in sorted(work_dir.iterdir()) if child.is_dir())
        for child in sorted(work_dir.iterdir()):
            if child.is_dir():
                raw_candidates.extend(grand for grand in sorted(child.iterdir()) if grand.is_dir())
    for candidate in raw_candidates:
        if not (candidate/'.git').exists():
            continue
        probe = run(['git', 'rev-parse', '--is-inside-work-tree'], cwd=candidate, timeout=30)
        if probe['rc'] == 0 and probe['out'].strip() == 'true':
            return candidate
    raise RuntimeError(f'no valid git repo found under {work_dir}')

def git(repo, *args, timeout=120):
    r = run(['git', *args], cwd=repo, timeout=timeout)
    if r['rc'] != 0:
        raise RuntimeError(r['out'][-2000:])
    return r['out'].strip()


def latest_archive_work(run_id, kind):
    archives = sorted(OUT.glob('archive_invalid_*/work'))
    for work in reversed(archives):
        src = work/f'{run_id}_{kind}'
        if src.exists():
            try:
                locate_repo(src)
                return src
            except Exception:
                pass
    return None


def reuse_checkout(run_id, kind, dest):
    src = latest_archive_work(run_id, kind)
    if not src:
        return None
    if dest.exists():
        shutil.rmtree(dest)
    shutil.copytree(src, dest)
    return {'rc': 0, 'out': f'reused checkout from {src}', 'seconds': 0.0}

def is_impl_py(path):
    p = PurePosixPath(path.replace('\\', '/'))
    if p.suffix != '.py':
        return False
    low = [x.lower() for x in p.parts]
    if any(x in EXCLUDE_PARTS for x in low[:-1]):
        return False
    if (
        p.name.lower() in EXCLUDE_NAMES
        or p.name.startswith('test_')
        or p.name.startswith('tests4py_')
        or p.name.endswith('_test.py')
        or p.name.endswith('_tests.py')
    ):
        return False
    return True


def module_name_for(path):
    p = PurePosixPath(path.replace('\\', '/'))
    parts = list(p.parts)
    if parts and parts[0] == 'src':
        parts = parts[1:]
    if len(parts) > 1 and parts[0] == 'lib':
        parts = parts[1:]
    if parts[-1] == '__init__.py':
        parts = parts[:-1]
    else:
        parts[-1] = parts[-1][:-3]
    return '.'.join(parts)


def source_base_for(path):
    p = PurePosixPath(path.replace('\\', '/'))
    return 'src' if p.parts and p.parts[0] == 'src' else '.'


def ensure_clean_commit(repo, message):
    status = git(repo, 'status', '--porcelain')
    if not status:
        return git(repo, 'rev-parse', 'HEAD')
    run(['git', 'add', '-A'], cwd=repo, timeout=120, check=True)
    r = run(['git', '-c', 'user.email=replication', '-c', 'user.name=Replication', 'commit', '-m', message], cwd=repo, timeout=120)
    if r['rc'] != 0 and 'nothing to commit' not in r['out']:
        raise RuntimeError(r['out'][-2000:])
    return git(repo, 'rev-parse', 'HEAD')

def infer_targets(repo_fixed, changed_files):
    targets = {}
    used_files = []
    for rel in changed_files:
        if not is_impl_py(rel):
            continue
        fp = repo_fixed/rel
        if not fp.exists():
            continue
        try:
            tree = ast.parse(fp.read_text(encoding='utf-8', errors='replace'))
        except Exception:
            continue
        mod = module_name_for(rel)
        for node in tree.body:
            if isinstance(node, ast.FunctionDef) and not node.name.startswith('_'):
                params = [a.arg for a in node.args.args if a.arg not in ('self', 'cls')]
                if params:
                    targets[f'{mod}.{node.name}'] = params[:5]
                    if rel not in used_files:
                        used_files.append(rel)
            if len(targets) >= 3:
                break
        if len(targets) >= 3:
            break
    return targets, used_files


def compact_source_text(source_text, targets, max_chars=MAX_LANTERN_SOURCE_CHARS):
    if len(source_text) <= max_chars:
        return source_text

    target_names = {api.rsplit('.', 1)[-1] for api in targets}
    sections = source_text.split('===== FILE: ')
    snippets = []
    remaining = max_chars
    for section in sections:
        if not section.strip() or remaining <= 0:
            continue
        section = '===== FILE: ' + section
        lines = section.splitlines()
        selected = set(range(min(80, len(lines))))
        for index, line in enumerate(lines):
            if any(f'def {name}(' in line or f'class {name}' in line for name in target_names):
                selected.update(range(max(0, index - 30), min(len(lines), index + 180)))
        compact = '\n'.join(lines[index] for index in sorted(selected)) + '\n'
        compact = compact[:remaining]
        snippets.append(compact)
        remaining -= len(compact)
    return '\n'.join(snippets)[:max_chars]


def generate_lantern(run_id, repo_fixed, buggy_commit, fixed_commit, targets, paths):
    sys.path.insert(0, str(LANTERN_SRC))
    import baseline_seed_generator as bsg

    manifest = {
        'schema': 'lantern.tests4py-rq1-auto.v1',
        'runs': [{
            'run_id': run_id,
            'library': run_id,
            'repo_dir': '.',
            'reference': buggy_commit,
            'candidate': fixed_commit,
            'kind': 'tests4py-20-auto',
            'api_include': list(targets),
            'baseline_seed_generation': {
                'targets': targets,
                'paths': paths,
                'max_values_per_parameter': 6,
            },
        }],
    }
    manifest_path = RESULTS/f'{run_id}_manifest.json'
    write_json(manifest_path, manifest)
    run_spec = manifest['runs'][0]
    src = bsg.collect_candidate_sources(repo_fixed, fixed_commit, paths)
    src['text'] = compact_source_text(src['text'], targets)
    prompt = bsg.build_prompt(run_spec, targets, src['text'], 6)
    prompt_path = RESULTS/f'{run_id}_lantern_prompt.txt'
    prompt_path.write_text(prompt)

    from openai import OpenAI
    client = OpenAI(
        base_url=BASE_URL,
        api_key=os.environ.get('RQ1_API_KEY') or os.environ.get('OPENAI_API_KEY', 'dummy'),
        timeout=180,
        max_retries=1,
    )
    hard = 'Return one candidate object per API parameter. Use only allowed API names and parameter names. Strict RFC8259 JSON only; no markdown; no NaN or Infinity.'
    last_error = None
    for attempt in range(3):
        try:
            resp = client.chat.completions.create(
                model=MODEL_FOR_LANTERN,
                messages=[
                    {'role': 'system', 'content': 'Return only strict JSON matching the requested schema.'},
                    {'role': 'user', 'content': hard + '\n' + prompt},
                ],
                temperature=0.0,
                top_p=1.0,
                seed=42 + attempt,
                response_format={'type': 'json_object'},
            )
        except Exception as exc:
            last_error = str(exc)
            if 'maximum context length' in last_error and len(src['text']) > 8000:
                src['text'] = compact_source_text(src['text'], targets, max(8000, len(src['text']) // 2))
                prompt = bsg.build_prompt(run_spec, targets, src['text'], 6)
                prompt_path.write_text(prompt)
                continue
            return None, None, last_error
        text = resp.choices[0].message.content or ''
        (RESULTS/f'{run_id}_lantern_response_attempt{attempt}.json').write_text(text)
        try:
            artifact = bsg.build_artifact(run_spec, src, prompt, text, MODEL_FOR_LANTERN, BASE_URL, 180, 1, targets, 6)
            out = RESULTS/f'{run_id}_lantern_seeds.json'
            write_json(out, artifact)
            return out, artifact, None
        except Exception as exc:
            last_error = str(exc)
            hard += f'\nPrevious response was invalid: {last_error}. Fix it exactly.'
    return None, None, last_error


def call_api(repo, api, args, timeout=10):
    parts = api.split('.')
    module = '.'.join(parts[:-1])
    func = parts[-1]
    code = r'''
import importlib, json, sys, traceback
api_module = sys.argv[1]
api_func = sys.argv[2]
args = json.loads(sys.argv[3])
try:
    mod = importlib.import_module(api_module)
    obj = getattr(mod, api_func)
    val = obj(*args)
    try:
        json.dumps(val)
        print(json.dumps({'kind':'return','value':val}, ensure_ascii=False))
    except Exception:
        print(json.dumps({'kind':'return_repr','value':repr(val)}, ensure_ascii=False))
except Exception as e:
    print(json.dumps({'kind':'exception','type':type(e).__name__,'message':str(e)}, ensure_ascii=False))
'''
    env = {'PYTHONPATH': f'{repo}/src:{repo}'}
    r = run([str(PY), '-B', '-c', code, module, func, json.dumps(args)], cwd=repo, timeout=timeout, env=env)
    if r['rc'] != 0:
        return {'kind': 'runner_error', 'rc': r['rc'], 'output': r['out'][-500:]}
    try:
        return json.loads(r['out'].strip().splitlines()[-1])
    except Exception:
        return {'kind': 'runner_parse_error', 'output': r['out'][-500:]}


def different(a, b):
    if a.get('kind') != b.get('kind'):
        return True
    if a.get('kind') == 'exception':
        return a.get('type') != b.get('type') or a.get('message') != b.get('message')
    return a.get('value') != b.get('value')


def replay_lantern(run_id, repo_fixed, repo_buggy, artifact):
    hits = []
    total = 0
    for api, params in artifact['input_seeds'].items():
        names = list(params)
        values = [params[n] for n in names]
        combos = list(itertools.product(*values))[:2000]
        for combo in combos:
            total += 1
            args = list(combo)
            fo = call_api(repo_fixed, api, args)
            bo = call_api(repo_buggy, api, args)
            if different(fo, bo):
                hits.append({'api': api, 'args': args, 'fixed': fo, 'buggy': bo})
                break
        if hits:
            break
    rec = {'method': 'lantern', 'combination_count_checked': total, 'hit_count': len(hits), 'hits': hits[:10], 'bug_recalled': bool(hits), 'recall': 1 if hits else 0}
    write_json(RESULTS/f'{run_id}_lantern_recall.json', rec)
    return rec


def run_coverup(run_id, repo_fixed, repo_buggy, paths, test_python=None, test_env=None):
    test_python = Path(test_python or COVERUP_PY)
    test_env = dict(test_env or {})
    test_pythonpath = test_env.pop('PYTHONPATH', f'{repo_fixed}/src:{repo_fixed}')
    buggy_pythonpath = test_pythonpath.replace(str(repo_fixed), str(repo_buggy))
    tests_dir = repo_fixed/'coverup_tests'
    if tests_dir.exists():
        shutil.rmtree(tests_dir)
    tests_dir.mkdir()
    package_dir = str(PurePosixPath(paths[0]).parent)
    cov_dir = RESULTS/f'{run_id}_coverup_coverage'
    cov_dir.mkdir(exist_ok=True)
    cmd = [str(COVERUP_PY), str(Path(__file__).with_name('coverup_cli.py')), '--package-dir', package_dir, '--tests-dir', 'coverup_tests', '--model', MODEL_FOR_COVERUP, '--prompt', 'gpt-v2', '--max-attempts', '3', '--max-backoff', '20', '--no-add-to-pythonpath', '--pytest-args=-o addopts=', '--save-coverage-to', str(cov_dir), *paths]
    env = {
        'OPENAI_API_KEY': os.environ.get('RQ1_API_KEY') or os.environ.get('OPENAI_API_KEY', 'dummy'),
        'OPENAI_API_BASE': BASE_URL,
        'COVERUP_FC_MODEL': MODEL_FOR_COVERUP,
        'COVERUP_TEST_PYTHON': str(test_python),
        'COVERUP_TEST_PYTHONPATH': test_pythonpath,
        'PYTHONPATH': test_pythonpath,
        **test_env,
    }
    coverup_timeout = int(os.environ.get('RQ1_COVERUP_TIMEOUT', '900'))
    r = run(cmd, cwd=repo_fixed, timeout=coverup_timeout, env=env, log=LOGS/f'{run_id}_coverup.log')
    if tests_dir.exists():
        for temporary_test in tests_dir.glob('tmp_test_*.py'):
            temporary_test.unlink(missing_ok=True)
        test_files = sorted(tests_dir.glob('test_coverup_*.py'))
    else:
        test_files = []
    fixed_pytest = None
    buggy_pytest = None
    recalled = False
    if test_files:
        fixed_pytest = run([str(test_python), '-B', '-m', 'pytest', '-q', '-o', 'addopts=', 'coverup_tests'], cwd=repo_fixed, timeout=180, env={'PYTHONPATH': test_pythonpath, **test_env}, log=LOGS/f'{run_id}_coverup_fixed_pytest.log')
        btests = repo_buggy/'coverup_tests'
        if btests.exists():
            shutil.rmtree(btests)
        shutil.copytree(tests_dir, btests)
        buggy_pytest = run([str(test_python), '-B', '-m', 'pytest', '-q', '-o', 'addopts=', 'coverup_tests'], cwd=repo_buggy, timeout=180, env={'PYTHONPATH': buggy_pythonpath, **test_env}, log=LOGS/f'{run_id}_coverup_buggy_pytest.log')
        recalled = fixed_pytest['rc'] == 0 and buggy_pytest['rc'] != 0
    rec = {
        'method': f'coverup_default_fc_{MODEL_FOR_COVERUP}_auto20',
        'coverup_rc': r['rc'],
        'accepted_test_count': len(test_files),
        'accepted_test_files': [str(p) for p in test_files],
        'fixed_pytest_rc': None if fixed_pytest is None else fixed_pytest['rc'],
        'buggy_pytest_rc': None if buggy_pytest is None else buggy_pytest['rc'],
        'bug_recalled': recalled,
        'recall': 1 if recalled else 0,
    }
    write_json(RESULTS/f'{run_id}_coverup_recall.json', rec)
    return rec


def update_summary(rows):
    done = [r for r in rows if r.get('status') == 'done']
    def agg(method):
        vals = [r[method] for r in done if method in r and r[method].get('recall') is not None]
        hits = sum(1 for v in vals if v.get('bug_recalled'))
        return {'hits': hits, 'total': len(vals), 'recall': hits / len(vals) if vals else None}
    summary = {
        'updated_at': now(),
        'scope': 'Tests4Py first-20 unattended smoke; generation only, known-bug replay used as evaluation',
        'model': MODEL,
        'base_url': BASE_URL,
        'targets_attempted': [{'project': p, 'bug_id': i} for p, i in TARGETS],
        'aggregate': {'lantern': agg('lantern'), 'coverup': agg('coverup')},
        'rows': rows,
    }
    write_json(OUT/'summary.json', summary)
    lines = ['# Tests4Py RQ1 First-20 Smoke', '', f'Updated: {summary["updated_at"]}', '', '| Bug | Status | LANTERN | CoverUp | Note |', '|---|---|---:|---:|---|']
    for r in rows:
        bug = f"{r.get('project')}#{r.get('bug_id')}"
        m = r.get('lantern', {})
        c = r.get('coverup', {})
        lines.append(f"| {bug} | {r.get('status')} | {m.get('recall')} | {c.get('recall')} | {str(r.get('note',''))[:120]} |")
    lines += ['', 'Aggregate:', f"- LANTERN: {summary['aggregate']['lantern']}", f"- CoverUp: {summary['aggregate']['coverup']}"]
    (OUT/'summary.md').write_text('\n'.join(lines) + '\n')


def process(project, bug_id):
    run_id = f'{project}_{bug_id}'
    row = {'project': project, 'bug_id': bug_id, 'run_id': run_id, 'status': 'started', 'started_at': now()}
    append_progress({'event': 'start_bug', 'project': project, 'bug_id': bug_id})
    fixed = WORK/f'{run_id}_fixed'
    buggy = WORK/f'{run_id}_buggy'
    for d in [fixed, buggy]:
        if d.exists():
            shutil.rmtree(d)
    cf = reuse_checkout(run_id, 'fixed', fixed) or t4p('checkout', '-p', project, '-i', str(bug_id), '-r', '-w', str(fixed), timeout=900, log=LOGS/f'{run_id}_checkout_fixed.log')
    cb = reuse_checkout(run_id, 'buggy', buggy) or t4p('checkout', '-p', project, '-i', str(bug_id), '-w', str(buggy), timeout=900, log=LOGS/f'{run_id}_checkout_buggy.log')
    if cf['rc'] != 0 or cb['rc'] != 0:
        # one retry helps with flaky GitHub/network failures
        cf = t4p('checkout', '-p', project, '-i', str(bug_id), '-r', '-w', str(fixed), timeout=900, log=LOGS/f'{run_id}_checkout_fixed_retry.log') if cf['rc'] != 0 else cf
        cb = t4p('checkout', '-p', project, '-i', str(bug_id), '-w', str(buggy), timeout=900, log=LOGS/f'{run_id}_checkout_buggy_retry.log') if cb['rc'] != 0 else cb
    row['checkout'] = {'fixed_rc': cf['rc'], 'buggy_rc': cb['rc'], 'seconds': cf['seconds'] + cb['seconds']}
    if cf['rc'] != 0 or cb['rc'] != 0:
        row.update(status='skipped', note='checkout failed')
        return row
    fixed_repo = locate_repo(fixed)
    buggy_repo = locate_repo(buggy)
    row['fixed_repo'] = str(fixed_repo)
    row['buggy_repo'] = str(buggy_repo)
    buggy_commit = git(buggy_repo, 'rev-parse', 'HEAD')
    fixed_commit = ensure_clean_commit(fixed_repo, f'tests4py fixed state for {run_id}')
    changed = git(fixed_repo, 'diff', '--name-only', buggy_commit, fixed_commit).splitlines()
    if not changed:
        changed = git(fixed_repo, 'diff', '--name-only', 'HEAD~1', 'HEAD').splitlines()
    changed = [p for p in changed if is_impl_py(p)]
    targets, paths = infer_targets(fixed_repo, changed)
    row['changed_files'] = changed
    row['targets'] = targets
    row['paths'] = paths
    if not targets or not paths:
        row.update(status='skipped', note='no simple top-level function target inferred')
        return row
    lantern_path, artifact, err = generate_lantern(run_id, fixed_repo, buggy_commit, fixed_commit, targets, paths)
    if artifact is None:
        row['lantern'] = {'recall': None, 'bug_recalled': None, 'error': err}
    else:
        row['lantern'] = replay_lantern(run_id, fixed_repo, buggy_repo, artifact)
    try:
        row['coverup'] = run_coverup(run_id, fixed_repo, buggy_repo, paths)
    except Exception as exc:
        row['coverup'] = {'recall': None, 'bug_recalled': None, 'error': str(exc)}
    row.update(status='done', finished_at=now())
    return row


def main():
    rows = []
    if (OUT/'summary.json').exists():
        try:
            rows = json.loads((OUT/'summary.json').read_text()).get('rows', [])
        except Exception:
            rows = []
    done_keys = {(r.get('project'), r.get('bug_id')) for r in rows if r.get('status') in ('done', 'skipped')}
    update_summary(rows)
    for project, bug_id in TARGETS:
        if (project, bug_id) in done_keys:
            continue
        try:
            row = process(project, bug_id)
        except Exception as exc:
            row = {'project': project, 'bug_id': bug_id, 'run_id': f'{project}_{bug_id}', 'status': 'error', 'note': str(exc), 'traceback': traceback.format_exc(), 'finished_at': now()}
            append_progress({'event': 'error_bug', 'project': project, 'bug_id': bug_id, 'error': str(exc)})
        rows = [r for r in rows if not (r.get('project') == project and r.get('bug_id') == bug_id)] + [row]
        update_summary(rows)
        append_progress({'event': 'finish_bug', 'project': project, 'bug_id': bug_id, 'status': row.get('status'), 'lantern': row.get('lantern'), 'coverup': row.get('coverup')})
    append_progress({'event': 'all_done'})
