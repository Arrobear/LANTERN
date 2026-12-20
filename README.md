# LANTERN replication package

[Simplified Chinese](README.zh-CN.md)

This guide explains how to generate LANTERN's RQ1 results and rerun the three
RQ2 ablations, from environment setup to the final summaries. The included
`results/` directory contains saved summaries; new tests, logs, repositories,
and results are written under `work/`. The original generated test suites are
not included.

## 1. Prepare the environment

Install Git and Conda, and use a shell that supports `conda activate`. Linux
x86-64 is recommended because some benchmark tasks require old Python versions
and native dependencies. You also need network access to public Git repositories,
Python package indexes, and an OpenAI-compatible API with your own credentials.
Full runs download dependencies and make paid API calls.

Open a terminal in the package directory, which contains this README and
`scripts/`. Run all commands below from that directory.

```bash
conda create -n lantern-runner python=3.12 pip -y
conda activate lantern-runner
python -m pip install -r requirements-runner.txt
export CONDA_EXE="$(conda info --base)/bin/conda"
```

Configure the API. Replace `YOUR_API_KEY` with your key and change the base URL
if you use another provider. Source `.env.example` first: it clears the key.

```bash
source .env.example
export LANTERN_API_KEY="YOUR_API_KEY"
export LANTERN_BASE_URL="https://api.openai.com/v1"
```

The provider must support the model names used below: `gpt-5.5` for RQ1 and
`gpt-5.6` for RQ2. The commands select the model explicitly with `--model`.
The runner uses Python 3.12 and automatically creates separate Conda environments
with each benchmark task's recorded Python version and dependencies. No manual
benchmark checkout or target-environment setup is required.

## 2. Generate and summarize RQ1 results

### Try one task

Start with `cookiecutter__4`, where a sample ID means `project__bug_id`:

```bash
python scripts/run_experiments.py rq1-lantern \
  --work-dir work/rq1-smoke --samples cookiecutter__4 \
  --model gpt-5.5 --llm-workers 4
```

You can add `--dry-run` to this command to print the planned commands without
starting experiments, cloning repositories, or calling the API. For an actual
run, inspect the task's `run_manifest.json` in the output directory described
below, replacing `work/rq1-lantern` with `work/rq1-smoke` for the trial.
`status: success` means the task completed; `status: skipped` records why it was
skipped. If execution failed, inspect `failure.json` and resolve the reported
problem before proceeding.

### Run the complete task selection

Use a separate work directory for the full experiment:

```bash
python scripts/run_experiments.py rq1-lantern \
  --work-dir work/rq1-lantern \
  --model gpt-5.5 --llm-workers 4
```

Without `--samples`, this selects all 335 tasks in
`manifests/rq1_samples.json`. The runner clones each project, resolves its Bug
and Fix commits, and prepares the required environments. LANTERN analyzes the
target APIs, documentation constraints, and implementation paths, then generates
tests and repairs invalid cases on the Bug version. It saves the accepted Bug
version observations and replays the same tests on the Fix version to produce
difference reports.

The fixed settings are one initial test per static path, up to eight repair
rounds, a five-second timeout per case, and random seed 42. Joern is disabled.
A task with more than 16 enumerated paths is skipped as a whole; the runner does
not truncate it to 16 paths. Tasks with no validated cases after repair are also
skipped.

Four selected IDs lack executable target-API metadata: `thefuck__2`, `sanic__5`,
`pandas__93`, and `luigi__32`. They are recorded as skipped and remain in the
335-task scope. No replacement tasks are added.

### Collect the results

Each task writes to:

```text
work/rq1-lantern/jobs/<project>/documentation/results/<project>/<project>_<bug_id>/
```

| File | Meaning |
| --- | --- |
| `run_manifest.json` | Task status, benchmark versions, and run metadata |
| `<project>_v1_baseline.json` | Accepted tests' observations on the Bug version |
| `<project>_diff_report.json` | Differences from replaying those tests on the Fix version |
| `failure.json` | Execution failure and its cause, if present |

Here, `v1_baseline` is LANTERN's Bug-version observation file. Generate the
combined RQ1 summary from the new outputs:

```bash
python scripts/summarize_lantern_run.py \
  --work-dir work/rq1-lantern \
  --output work/rq1-lantern/summary.json
```

Open `work/rq1-lantern/summary.json`:

| JSON section | Results to read |
| --- | --- |
| `detection` | `task_count`, `recall_count`, `precision_count`, `recall`, `precision`, and `f1` |
| `path_coverage` | `validated_paths`, `static_paths`, and `path_coverage` |
| `coverage` | Measurement `method`, line coverage, branch coverage, and combined coverage |

The RQ1 calculator uses recall = tasks with a difference-report file / 335 and
precision = tasks with a nonempty difference report / tasks with a report.
An empty report contributes to the recall numerator. F1 is the harmonic mean
of recall and precision. JSON ratios are fractions; multiply by 100 for
percentages. These are the saved RQ1 table definitions, rather than counts of
independently confirmed defects.

When native coverage reports are absent, coverage is calculated from saved
Bug-version target-API traces, with branches estimated from source and per-case
line sets. Read the `method` field and resolved-scope details when comparing
coverage; the original historical coverage traces are not shipped.

For reference, the saved LANTERN RQ1 row has 224 report-bearing tasks and 206
tasks with nonempty reports: recall 66.87%, precision 91.96%, and F1 77.43%.
It is in `results/rq1/reported_metrics.csv`. New LLM-generated tests can produce
different results.

If a project subprocess fails, the wrapper can stop before later projects run.
Fix the error and use `--samples` with failed or unrun IDs to run the remaining
tasks in the same `work/rq1-lantern` directory, then regenerate the summary.
RQ1 reruns every selected task; it does not automatically skip previous successes.
Check task manifests against `manifests/rq1_samples.json`: an interrupted run
or a one-task trial still uses 335 as the summary denominator.

## 3. Reproduce the RQ2 ablations

### Variants and task settings

RQ2 runs the following three variants on the 57 tasks in
`manifests/rq2_tasks.json`:

| Variant ID | Change to LANTERN |
| --- | --- |
| `without_doc_constraints` | Keep code, interfaces, and code paths; remove comments and docstrings and bypass documentation processing. |
| `without_code` | Keep documentation, document constraints, boundaries, and interfaces; bypass implementation and static-path analysis. |
| `independent_regeneration` | Generate a new test independently instead of refining the preceding failed test. |

The manifest records exact Bug/Fix commits, Python versions, and historical
per-API initial test budgets. The code-free variant reuses those initial slot
counts, without reusing historical tests or path contents. The campaigns use
seed 42, one test per path, up to eight repair rounds, and a five-second case
timeout. Their path limit is 4,096, rather than RQ1's 16-path filter.
The default ablation model is GPT-5.6.

### Try one task, then run all three variants

Use a new directory for the trial; let the wrapper create it:

```bash
python scripts/run_experiments.py rq2 \
  --work-dir work/rq2-smoke --samples cookiecutter__4 \
  --model gpt-5.6 --task-workers 1 --llm-workers 4
```

This runs the selected task in all three variants. Inspect its per-task files
and progress records below, replacing `work/rq2` with `work/rq2-smoke` for the
trial. Trial statistics retain the 57-task denominator and are interim results.

Run the complete experiment in another new directory:

```bash
python scripts/run_experiments.py rq2 \
  --work-dir work/rq2 \
  --model gpt-5.6 --task-workers 2 --llm-workers 4
```

The wrapper runs independent regeneration first, then the two information-source
ablations. `--task-workers` controls concurrent tasks; `--llm-workers` controls
generation workers within a task. Reduce these values if needed for your machine
or API limits. Add `--dry-run` to preview the campaign commands.

### Read the ablation results

All paths in this table are relative to `work/rq2/documentation/results/`:

| Path | Contents |
| --- | --- |
| `ablation_statistics.md` | Final readable four-group comparison |
| `ablation_statistics.csv` | Final table, with metrics in percentages |
| `ablation_statistics.json` | Status, task counts, models, and metric fractions |
| `independent_regeneration/experiment_config.json` | Independent-regeneration completion status |
| `ablation_source_isolation_v2/progress.json` | Progress for both information-source variants |
| `independent_regeneration/<project>/<project>_<bug_id>/` | Independent-regeneration tests, reports, and execution logs |
| `ablation_source_isolation_v2/<variant>/<project>/<project>_<bug_id>/` | Information-source ablation tests, reports, and execution logs |

The final comparison is produced automatically after both information-source
variants finish. No separate RQ2 summarization command is required. For a complete
three-ablation run, check that the independent-regeneration configuration and
the strict-variant progress both have `status: complete`, and that both strict
groups have `completed: 57`. The final JSON should have four groups with
`completed_tasks: 57`; its independent-regeneration group should have
`complete: true` and `failed_tasks: 0`. A completed, explicitly skipped task
without valid cases remains an FN.

RQ2 uses recall = TP / 57, precision = TP / (TP + FP), and FN = 57 - TP.
TP requires exactly one actual target-API invocation in each version and a
normalized behavior difference. This is automatic verification. These
definitions differ from the RQ1 report-count definitions. The main coverage
table uses Bug-version target traces and estimated branches; independent
regeneration also saves a separate Fix-version runtime coverage measurement.

The fourth group, `lantern`, reuses the included historical full-method result
on these 57 tasks. The RQ2 wrapper does not regenerate that row, and the new RQ1
summary from step 2 does not replace it. The historical full method used GPT-5.5,
while the ablations used GPT-5.6, so this comparison does not isolate model changes.

The included `results/rq2/ablation_summary.csv` and JSON contain these reference
counts:

| Group | TP | FP | FN |
| --- | ---: | ---: | ---: |
| `lantern` | 56 | 0 | 1 |
| `without_doc_constraints` | 25 | 0 | 32 |
| `without_code` | 11 | 2 | 46 |
| `independent_regeneration` | 49 | 0 | 8 |

For an interrupted campaign, resume the unfinished phase with the same model
and work directory: `--groups search` runs independent regeneration, and
`--groups sources` runs the two information-source variants. Finish `search`
before `sources` to merge all three newly generated ablations. A sources-only
campaign uses the included independent-regeneration reference. The ablation
controllers retain done/skipped tasks and retry failed tasks.
Use a new work directory when changing the model, code, or task scope, or when
starting another complete run; completed strict summaries are cached.

## 4. Package files and integrity

| Path | Contents |
| --- | --- |
| `LANTERN_test/` | LANTERN generation, paired execution, repair, and ablation code |
| `documentation/database/` | Benchmark revisions, target APIs, and dependencies |
| `manifests/` | Fixed task selections and experiment budgets |
| `results/` | Included aggregate and per-task summaries |
| `scripts/` | Experiment entry points, RQ1 summarization, and package checks |

Check the included package files without making API calls:

```bash
python scripts/check_package.py --verify-checksums
```

`SHA256SUMS.json` records release-file checksums; generated `work/` files are
excluded. See [RESULTS.md](docs/RESULTS.md) for detailed metric definitions and
archived-data limits, and [NOTICE.md](NOTICE.md) for public source revisions.
