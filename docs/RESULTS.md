# Saved results and metric definitions

All figures describe the local archived experiment, not a new execution.
Blank cells mean the source artifact was unavailable, not zero.

## RQ1

`results/rq1/reported_metrics.csv` preserves the original overall table:

| Method | Recall (%) | Precision (%) | F1 (%) |
| --- | ---: | ---: | ---: |
| Pynguin | 5.07 | 20.99 | 8.17 |
| MuTAP | 48.36 | 58.06 | 52.77 |
| CoverUp + GPT-5.5 | 34.03 | 74.51 | 46.72 |
| LANTERN | 66.87 | 91.96 | 77.43 |

LANTERN's original RQ1 calculator defines recall as tasks with a final difference
report divided by 335: 224/335. Precision is tasks with a nonempty report divided
by tasks with a report: 206/224. An empty difference report counts toward that
recall numerator. These are the original table definitions and must not be
relabelled as independently confirmed defect detection.

Baseline recall uses detected benchmark tasks divided by 335. Baseline precision
uses the adapter's defect-detected and fixed-version-failure task counts.
The per-task sheet provides detection flags but not all fixed-failure counts,
so the package preserves the original baseline precision rather than claiming
it can reconstruct those counts. The RQ1 coverage cells are also table values;
their underlying traces are excluded. The offline script verifies LANTERN detection
and baseline recall, and preserves these other cells as reported data.

`lantern_task_summary.csv` contains 1,327 archived V1 baseline entries. For the
111 tasks without a final report, generation records remain for 33 tasks and
contain 248 additional distinct API/case-ID candidates. These candidates have
not become validated final tests. The historical lower bound of archived
entries plus recovered candidates is 1,575, but it is not a valid-final-test count.
The archived `sanic_5` directory contains a manifest for bug 4 and three baseline
entries; the saved counts use the directory label. Four selected IDs lack
executable API metadata for a fresh LANTERN run: thefuck 2, sanic 5, pandas 93,
and luigi 32. The runner records these tasks as skipped.

`baseline_test_counts.csv` contains pytest collection counts, source test-function
counts, and collection status for the three baselines. Keep those status columns
when comparing counts.

## RQ2

`ablation_summary.csv` and its JSON equivalent contain four groups on the same
57 tasks. Recall is TP/57; precision is TP/(TP+FP); F1 is their harmonic mean.
FN is 57-TP. An unconfirmed candidate can contribute to both FP and FN.
TP requires one actual target-API invocation in each version and a normalized
behavior difference. This verification is automatic, not manual adjudication.

| Variant | Model | TP | FP | FN |
| --- | --- | ---: | ---: | ---: |
| LANTERN | GPT-5.5 | 56 | 0 | 1 |
| Without documentation | GPT-5.6 | 25 | 0 | 32 |
| Without code | GPT-5.6 | 11 | 2 | 46 |
| Independent regeneration | GPT-5.6 | 49 | 0 | 8 |

The main coverage table uses `saved-target-invocation-trace-proxy` on bug-version
source. Line coverage uses saved executed-line sets; branch outcomes are
estimated from AST source and per-case line sets. Counts are micro-aggregated
over resolved target scopes. Scope denominators differ because some variants
do not resolve or enter the same APIs. Do not interpret this as fixed-denominator
whole-project branch coverage.

`fixed_runtime_coverage.csv` is a separate fixed-version measurement using frame
line transitions and the coverage.py 5.5 branch parser. It is available only for
LANTERN and independent regeneration. These two rows share
4,809 executable lines and 2,221 possible branch arcs. The package does not fill
in missing rows for the strict variants.

The historical models differ between LANTERN and its ablations. This experiment
does not isolate the contribution of the mechanism from the model change.

## RQ3

`library_summary.csv` records 72,392 mimesis, 37,001 boolean.py, and 17,399 glom
baseline entries: 126,792 in total. There are 5,121 recorded mimesis and 350
boolean.py difference entries. Glom's difference-report artifact is missing,
so 5,471 is the total from available reports, not a verified all-library total.
Difference, recursion, timeout, and crash counts can overlap and are not counts
of unique confirmed bugs.

The glom metamorphic summary has 4,840 checks: 1,652 passes, two violations,
3,186 skips, and zero errors. The two violations are classified as high severity
by that experiment. Relation statistics count generated relation entries, not
all executed checks.

`issue_summary.csv` is a separate public issue inventory: 15 issues, including
two recorded as accepted/fixed, nine open, and four closed as not planned.
These are snapshot statuses and may change on GitHub. Issue entries do not
establish a one-to-one mapping to the library difference-report entries.
