# Running the experiments

Run commands from the package directory. A new experiment makes API calls and
downloads target-library dependencies. The offline commands in the README only
read the included summaries. Runner requirements are compatible version ranges,
not a recovered historical environment lockfile. Target Python versions and
benchmark dependencies are recorded in `documentation/database/`.

## Environment

Install Git, Python 3.12, and Conda. Activate the runner environment and set
`LANTERN_API_KEY`, `LANTERN_BASE_URL`, and `LANTERN_MODEL` as shown in the README. An API
provider must support the requested model names. Use Linux x86-64 when running
the baselines or reproducing old native dependencies. Apple Silicon may need
Conda's `osx-64` environments and Rosetta for old Python versions.

The wrapper passes explicit task IDs, so the source runner's default starting
index is not used. Reuse a work directory only to resume the same experiment.
Use a fresh work directory after changing the model, package code, or task scope.

## RQ1: LANTERN

```bash
python scripts/run_experiments.py rq1-lantern --work-dir work/rq1-lantern
```

This runs `manifests/rq1_samples.json`: 335 tasks. Settings are one generated
test per static path, eight repair rounds, a five-second case timeout, four LLM
workers, seed 42, and `--max-paths-per-bug 16`. The last option skips a whole bug
with more than 16 enumerated paths. It does not select 16 paths from a larger set.
The runner resolves exact Bug/Fix commits and Python versions from benchmark
metadata. Python source analysis is used; Joern is disabled for these tasks.
Four locked IDs have no executable target-API record: thefuck 2, sanic 5,
pandas 93, and luigi 32. The wrapper records them as skipped and retains them
in the 335-task denominator. It does not invent replacement target APIs.

Results are in `work/rq1-lantern/jobs/<project>/documentation/results/`.
Calculate a combined new-run report with the locked 335-task denominator:

```bash
python scripts/summarize_lantern_run.py --work-dir work/rq1-lantern \
  --output work/rq1-lantern/summary.json
```

Missing or unrun tasks remain in the denominator. For a project-only report,
create a CSV containing that project's rows and pass it to
`scripts/calculate_metrics.py --excel`, with that project's results/repository
directories as `--results-dir` and `--repos-dir`.

## RQ1: Pynguin, MuTAP, CoverUp

Run on Linux x86-64. Download the pinned public source archives first:

```bash
python -m pip install uv
python scripts/fetch_third_party.py
python scripts/run_experiments.py rq1-baselines --work-dir work/rq1-baselines
```

The setup creates separate Python 3.10 tool/target environments. The campaign
uses the same 335 task IDs, Pynguin's 60-second search budget, CoverUp's
900-second timeout, and GPT-5.5 for the LLM baselines. MuTAP is the local
initial-generation, repair, mutation, and survivor-feedback implementation in
`rq1/baselines/campaign.py`. This is the adapter used by the saved experiment;
it is not a bundled upstream MuTAP repository.

`--restrict-selection` keeps the requested tasks in the baseline report
denominator. Use it together with `--samples` when running the campaign directly.

After generation, measure coverage and build a report:

```bash
work/rq1-baselines/tools/runner/bin/python rq1/rq1.py coverage \
  --root work/rq1-baselines
work/rq1-baselines/tools/runner/bin/python rq1/rq1.py report \
  --runs work/rq1-baselines --methods pynguin mutap coverup \
  --output-dir work/rq1-baselines/report
```

Baseline case counts are collected pytest items, including parametrization.
They are not directly equivalent to LANTERN's saved baseline entries.
Setup saves installed tool package versions in the work directory.

## RQ2: three ablations

```bash
python scripts/run_experiments.py rq2 --work-dir work/rq2
```

The wrapper uses `manifests/rq2_tasks.json`, with 57 tasks and each task's
historical initial per-API budget, exact Python version, one test per path,
eight repair rounds, seed 42, and a five-second timeout. The ablation campaign
uses the original `--max-paths-per-bug 4096` to avoid RQ1's 16-path task filter.
The model defaults to GPT-5.6.

The independent-regeneration variant runs first:

- `independent_regeneration`: regenerate independently instead of refining the
  preceding failed test.

The strict information-source variants follow:

- `without_doc_constraints`: code, interfaces, and code paths; comments and
  docstrings are removed, and documentation processing is bypassed.
- `without_code`: documentation, document constraints, boundaries, and
  interfaces; implementation/path analysis is bypassed. Only historical
  per-API initial slot counts are reused.

Use `--groups search` for independent regeneration or `--groups sources` for
the two information-source variants. A source-only run compares with the
included historical independent-regeneration summary.
No historical tests are supplied to generation or repair. Strict feedback
contains target hits, call counts, and execution phases.

Search outputs are under `work/rq2/documentation/results/<variant>/`.
Strict outputs are under `work/rq2/documentation/results/ablation_source_isolation_v2/`.
The final four-group comparison retains the included full-method reference.
It is not a same-model comparison. Main coverage is the historical bug-version
trace proxy; fixed-version runtime arc coverage is reported separately.

## RQ3: real-library experiments

The summary covers mimesis, boolean.py, and glom. Exact historical revision
pairs and the historical installed environment are absent from the saved
summaries, so an exact new-generation replay cannot be promised. Create a new
manifest from the template and replace both revision fields for each library
with explicit commits or tags. Do not use the placeholder values.

```bash
mkdir -p work/rq3/repos
git clone https://github.com/lk-geimfari/mimesis.git work/rq3/repos/mimesis
git clone https://github.com/bastikr/boolean.py.git work/rq3/repos/boolean.py
git clone https://github.com/mahmoud/glom.git work/rq3/repos/glom
cp manifests/rq3_runs.template.json work/rq3/runs.json
# Edit work/rq3/runs.json to set the reference and candidate revisions.
PYTHONPATH="$PWD/rq3" python -m rq3.run \
  --manifest work/rq3/runs.json --run glom \
  --root work/rq3/output --repository-root work/rq3/repos --k 500
```

Use a dedicated experiment environment because the runner installs both
library versions into the selected Python environment. Pass `--python` to
select that interpreter. Change `--run` to `mimesis` or `boolean` for the other
libraries. A run extracts APIs, analyzes source, generates inputs, records V1,
then replays the same inputs on V2. Both refs are resolved to full hashes and
recorded in the new run's `run.json`. The source repository remains unchanged.

Optional glom metamorphic testing on a newly generated run:

```bash
LANTERN_ROOT_PATH="$PWD/work/rq3/output/rq3_runs/glom" \
LANTERN_LIB_NAME=glom PYTHONPATH="$PWD/rq3" \
  python rq3/metamorphic_test.py --lib glom --samples 15 --llm-decompose
```

The current environment must have the intended glom revision installed.
The saved metamorphic summary is independently checkable without this rerun.

## Local runner checks

```bash
python -m unittest discover -s rq1/tests -p 'test_*.py'
PYTHONPATH="$PWD/rq3" python -m unittest discover -s rq3/rq3/tests -t rq3
```

These synthetic tests check adapters, manifests, seed integration, and stage
isolation. They do not run the full benchmark or establish model reproducibility.
