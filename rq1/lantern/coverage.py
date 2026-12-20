#!/usr/bin/env python3
"""Measure LANTERN line/branch coverage with CoverUp's SlipCover protocol."""
import itertools
import argparse
import json
import os
import shutil
import statistics
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path

RUNS = []
OUT = WORK = RESULTS = None
PY_DEFAULT = Path(sys.executable)


def configure(args):
    global RUNS, OUT, WORK, RESULTS, PY_DEFAULT
    RUNS = [path.resolve() for path in args.runs]
    OUT = args.output_dir.resolve()
    WORK, RESULTS = OUT / 'work', OUT / 'results'
    PY_DEFAULT = args.test_python.resolve()
    for path in (OUT, WORK, RESULTS):
        path.mkdir(parents=True, exist_ok=True)


def run(cmd, cwd, env=None, timeout=900, input_data=None):
    e = os.environ.copy(); e.update(env or {})
    try:
        p = subprocess.run([str(x) for x in cmd], cwd=str(cwd), env=e,
                           text=True, stdout=subprocess.PIPE,
                           stderr=subprocess.STDOUT, timeout=timeout,
                           input=input_data)
        return p.returncode, p.stdout or ''
    except subprocess.TimeoutExpired as exc:
        out = exc.stdout if isinstance(exc.stdout, str) else ''
        return 124, out + f'\nTIMEOUT after {timeout}s\n'


def rows():
    found = {}
    for name in RUNS:
        p = name / 'summary.json'
        if not p.exists():
            continue
        for row in json.loads(p.read_text()).get('rows', []):
            if int((row.get('lantern') or {}).get('valid_test_count') or 0) <= 0:
                continue
            key = (row.get('project'), row.get('bug_id'))
            old = found.get(key)
            if old is None or int((row.get('lantern') or {}).get('valid_test_count') or 0) > int((old[1].get('lantern') or {}).get('valid_test_count') or 0):
                found[key] = (name, row)
    return [found[k] for k in sorted(found)]


def valid_inputs(row, seed):
    repo = Path(row['fixed_repo'])
    fixed = row.get('runtime', {}).get('fixed', {})
    python = Path(fixed.get('python') or PY_DEFAULT)
    env = fixed.get('env') or {}
    cases = []
    for api, params in seed.get('input_seeds', {}).items():
        names = list(params); values = [params[x] for x in names]
        left = 2000 - len(cases)
        if left <= 0:
            break
        cases.extend((api, list(args)) for args in itertools.islice(itertools.product(*values), left))
    if not cases:
        return []
    code = r'''
import importlib, json, multiprocessing as mp, sys
cases=json.loads(sys.stdin.read()); ctx=mp.get_context('fork'); out=[]
def call(conn, api, args):
    try:
        mod, fn=api.rsplit('.',1); value=getattr(importlib.import_module(mod),fn)(*args)
        try: json.dumps(value); kind='return'
        except Exception: kind='return_repr'
        conn.send(kind)
    except Exception: conn.send('exception')
    conn.close()
for api,args in cases:
    recv,send=ctx.Pipe(duplex=False); p=ctx.Process(target=call,args=(send,api,args)); p.start(); send.close(); p.join(8)
    if p.is_alive(): p.terminate(); p.join(1); out.append('timeout')
    elif recv.poll(): out.append(recv.recv())
    else: out.append('runner_error')
    recv.close()
print('__LANTERN_PROBE__'+json.dumps(out))
'''
    rc, text = run([python, '-B', '-c', code], repo,
                   {'PYTHONPATH': f'{repo}/src:{repo}', **env},
                   timeout=min(1800, 120 + len(cases) * 2),
                   input_data=json.dumps(cases, ensure_ascii=False))
    if rc:
        return []
    marker = next((x for x in reversed(text.splitlines()) if x.startswith('__LANTERN_PROBE__')), None)
    if not marker:
        return []
    statuses = json.loads(marker[len('__LANTERN_PROBE__'):])
    return [case for case, status in zip(cases, statuses) if status in ('return', 'return_repr')]


def changed_files(repo):
    marker = repo / '.rq1_checkout.json'
    if not marker.exists():
        return []
    return [str(x).replace('\\', '/') for x in json.loads(marker.read_text()).get('changed_files', []) if str(x).endswith('.py')]


def totals(data, targets):
    if not targets:
        raise ValueError('target files are required for coverage')
    lc = lt = bc = bt = 0; matched = []
    for name, info in (data.get('files') or {}).items():
        name = str(name).replace('\\', '/')
        if not any(name == x or name.endswith('/' + x) for x in targets):
            continue
        s = info.get('summary') or {}
        a = int(s.get('covered_lines') or 0); b = int(s.get('missing_lines') or 0)
        c = int(s.get('covered_branches') or 0); d = int(s.get('missing_branches') or 0)
        lc += a; lt += a + b; bc += c; bt += c + d; matched.append(name)
    return {'line': lc / lt if lt else None, 'branch': bc / bt if bt else None,
            'line_branch': (lc + bc) / (lt + bt) if lt + bt else None,
            'covered_lines': lc, 'total_lines': lt, 'covered_branches': bc,
            'total_branches': bt, 'matched_files': matched}


def measure(run_name, row):
    run_id = row['run_id']; repo = Path(row['fixed_repo'])
    seed_path = run_name / 'results' / f'{run_id}_lantern_seeds.json'
    if not repo.exists() or not seed_path.exists():
        return {'status': 'skipped', 'reason': 'repo or seed missing'}
    fixed = row.get('runtime', {}).get('fixed', {})
    python = Path(fixed.get('python') or PY_DEFAULT); env = fixed.get('env') or {}
    cases = valid_inputs(row, json.loads(seed_path.read_text()))
    if not cases:
        return {'status': 'skipped', 'reason': 'no valid LANTERN inputs'}
    work = WORK / run_id
    if work.exists(): shutil.rmtree(work)
    work.mkdir(parents=True)
    test = work / 'test_lantern_generated.py'
    test.write_text(
        'import importlib\nCASES = ' + repr(cases) + '\n'
        'def test_lantern_generated_inputs():\n'
        '    modules = {}\n'
        '    for api, args in CASES:\n'
        "        module, func = api.rsplit('.', 1)\n"
        '        obj = modules.setdefault(api, getattr(importlib.import_module(module), func))\n'
        '        try: obj(*args)\n'
        '        except BaseException: pass\n', encoding='utf-8')
    out = RESULTS / f'{run_id}.json'; targets = changed_files(repo) or row.get('paths', [])
    if not targets:
        return {'status': 'skipped', 'reason': 'no target files'}
    rc, text = run([python, '-B', '-m', 'slipcover', '--branch', '--json', '--out', out,
                    '-m', 'pytest', '-q', '-o', 'addopts=', str(test)], repo,
                   {'PYTHONPATH': f'{repo}/src:{repo}', **env}, timeout=1200)
    result = {'status': 'done' if out.exists() else 'error', 'rc': rc,
              'valid_inputs': len(cases), 'target_files': targets,
              'output_tail': text[-1000:]}
    if out.exists(): result['coverage'] = totals(json.loads(out.read_text()), targets)
    return result


def aggregate(results):
    vals = [x['coverage'] for x in results.values() if x.get('coverage')]
    def med(k):
        v = [x[k] for x in vals if x.get(k) is not None]
        return statistics.median(v) if v else None
    lc = sum(x['covered_lines'] for x in vals); lt = sum(x['total_lines'] for x in vals)
    bc = sum(x['covered_branches'] for x in vals); bt = sum(x['total_branches'] for x in vals)
    return {'sample_count': len(vals), 'overall': {
        'line': lc / lt if lt else None, 'branch': bc / bt if bt else None,
        'line_branch': (lc + bc) / (lt + bt) if lt + bt else None},
        'median_per_sample': {'line': med('line'), 'branch': med('branch'), 'line_branch': med('line_branch')},
        'weighted_counts': {'covered_lines': lc, 'total_lines': lt, 'covered_branches': bc, 'total_branches': bt}}


def main():
    parser = argparse.ArgumentParser(description='Measure SlipCover coverage for LANTERN run directories.')
    parser.add_argument('--runs', nargs='+', type=Path, required=True)
    parser.add_argument('--output-dir', type=Path, required=True)
    parser.add_argument('--test-python', type=Path, default=Path(sys.executable))
    configure(parser.parse_args())
    result = {}
    all_rows = rows()
    for i, (run_name, row) in enumerate(all_rows, 1):
        key = f"{row['project']}#{row['bug_id']}"; print(f'[{i}/{len(all_rows)}] {key}', flush=True)
        result[key] = {'project': row['project'], 'bug_id': row['bug_id'], **measure(run_name, row)}
        with (OUT / 'progress.jsonl').open('a', encoding='utf-8') as f:
            f.write(json.dumps({'key': key, **result[key]}, ensure_ascii=False) + '\n')
    output = {'generated_at': datetime.now(timezone.utc).isoformat(),
              'protocol': 'CoverUp FSE2025: SlipCover line, branch, line+branch on changed target files',
              'definition': 'LANTERN inputs that execute successfully on fixed version; fixed exceptions excluded',
              'aggregate': aggregate(result), 'rows': result}
    (OUT / 'summary.json').write_text(json.dumps(output, ensure_ascii=False, indent=2) + '\n')
    print(json.dumps(output['aggregate'], ensure_ascii=False, indent=2))


if __name__ == '__main__': main()
