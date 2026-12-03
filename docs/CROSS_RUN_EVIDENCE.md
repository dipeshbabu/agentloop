# Cross-run evidence

A [content fingerprint](CONTENT_FINGERPRINTS.md) shows equality inside one
trace, such as a check that handed its draft back unchanged. One trace can't
tell you whether that holds for a workload. A check that returned four drafts
unchanged may still correct the fifth.

`agentloop.cross_run` compares many runs of one workload without comparing
their content. It counts, per declared step role, how many tasks the step
changed anything on, and turns that into a finding only when enough tasks
agree:

```python
from agentloop.cross_run import analyze_cohorts, execution_signature, task_key

roles = {"check_answer": "check", "retrieve": "retrieve", "rephrase": "rephrase"}
signatures = [
    execution_signature(trace, roles=roles, task_id=task_id, workload="extraction",
                        features={"size": "long"})
    for task_id, trace in runs
]
analysis = analyze_cohorts(signatures, condition_on=("size",))
for finding in analysis["findings"]:
    print(finding["role"], finding["condition"], finding["change_interval"])
```

It's a Python API. It reads traces you already have and runs nothing.

## Signatures

`execution_signature(trace, roles=, task_id=, workload=, ...)` reduces one
trace to a summary:

| Part | What it holds |
| --- | --- |
| `cohort` | `workload`, `model`, `framework` and `version`. `model` defaults to the trace's most common model, `framework` and `version` to `trace.metadata["framework"]` and `["agent_version"]`. |
| `task` | A pseudonym for the task id: a SHA-256 prefix. It hides the id from a casual reader, not from someone who can guess it. |
| `features` | Up to 16 task labels you declare, such as a size bucket or task type. Values are booleans, numbers or labels of at most 64 characters with no spaces, so prose can't be stored. |
| `roles` | Per role: its span names, calls, failures, time and share of the run, `required`, and the trace's `outcome` |
| `structure`, `measurements` | Span, model, tool and retry counts, nesting depth, the order of roles, elapsed time and token totals |
| `capture` | How many steps [content capture](CONTENT_FINGERPRINTS.md#capture-from-declarations) recorded or skipped |
| `judgments` | With `judgments=True`, the outcomes of the trace's [semantic investigations](SEMANTIC_WASTE.md), per role |

`roles` maps span names to the [content capture](CONTENT_FINGERPRINTS.md#capture-from-declarations)
roles `check`, `rewrite`, `rephrase` and `retrieve`. Write
`{"role": "check", "required": True}` for a step that must run. A step whose
content record says `required` counts as required too.

Each role's `outcome` comes from that trace's own fingerprints:

| Outcome | Meaning |
| --- | --- |
| `no_change` | Every call's output digest equalled its input. For `retrieve`, every later call under the same parent returned only results already seen. |
| `changed` | At least one call changed its value, or a later retrieval found something new |
| `unknown` | A call has no record, failed, or was recorded under another fingerprint scope |
| `absent` | The role didn't run, or a retrieval ran only once |

**What a signature never holds:** text, digests, fingerprint scopes, span or
run ids, or the run's output. Digests stay in their trace, so equal outputs in
two runs are never compared. The answer "yes" to two different questions
isn't evidence of anything.

## Cohorts

`analyze_cohorts(signatures, ...)` groups signatures by `strata`, by default
all four cohort fields, so two models or agent versions are never pooled. If
you drop a field from `strata`, the cohort lists the values it pooled in
`pooled_over`. Runs that declared different roles make the cohort
`incompatible`, and it reports nothing else. Failed runs are counted and left
out.

Within a cohort it counts **tasks, not runs**. A task's repetitions count
once, and a change in any repetition counts as a change. For each role it
reports the tasks, the changes, the change rate and its 95% Wilson interval.

| Status | Meaning | Finding |
| --- | --- | --- |
| `supported` | At least `min_tasks` (12) tasks, and the interval's upper end is at most `max_change_rate` (0.25) | Yes |
| `changes_output` | The interval reaches above `max_change_rate` | Only for a condition that holds alone |
| `required` | Declared or recorded as required | Never |
| `no_evidence` | No task has a known outcome | No |
| `insufficient_coverage` | More than `max_unknown_share` (0.2) of the tasks are unknown | No |
| `sparse` | Fewer than `min_tasks` known tasks | No |
| `drifted` | The most recent quarter of tasks (at least 4) changed more often than the rest, by more than `max_drift` (0.25) | No |
| `heterogeneous` | It holds pooled but fails for a `condition_on` value with enough tasks | Only for the values that hold |

**Task conditions.** `condition_on=("size",)` repeats the test for each value
of a declared feature. A role that fails pooled can hold for short tasks only.
The finding then carries `"condition": {"size": "short"}` and counts only those
tasks. Values with too few tasks are listed in `unchecked_conditions`.

**Drift** uses each signature's `observed_at`, the trace's start time. Analyse
a window you care about; a role that's starting to change things abstains.

`analysis["abstentions"]` counts every status that withheld a finding for lack
of evidence.

## Four kinds of evidence

Each finding has one `evidence_kind`, and they are never merged:

| Kind | Source | What it says |
| --- | --- | --- |
| `observed_equality` | Fingerprints | The step returned what it was given, on nearly every task. A fact about values, not about whether the step mattered. |
| `semantic_similarity` | `semantic_redundancy` investigations | A judge's opinion that the work repeated earlier work |
| `judged_contribution` | `low_contribution` investigations | A judge's opinion that the work didn't contribute |
| `measured_effect` | Your paired intervention | What happened when the step was removed |

Judged evidence comes only from investigations you ran with approved
summaries (see [semantic investigations](SEMANTIC_WASTE.md)). It's decided
separately, with the same task count and interval, and it abstains with
`disagreement` when judges disagree on more than `max_disagreement_share`
(0.1) of tasks.

**No finding authorizes anything.** Every finding has `"authorizes": []` and
`"next_step": "paired_intervention"`. Similarity, equality or a judge's
opinion never allows caching, scheduling, removing a stage or changing runtime
control. The [stage passes](TRANSFORMATIONS.md#stage-passes) keep their own
gates, and a [session](OPTIMIZATION_SESSION.md) still has to measure the
change on held-out tasks.

## Measurements and labels

`attach_measurements(analysis, measurements)` returns a copy with each
matching finding's paired result:

```python
measurement = {
    "cohort": {"workload": "extraction"}, "role": "check", "condition": {},
    "task_keys": [task_key(t) for t in held_out], "tasks": 16,
    "tasks_worse": 0, "tasks_better": 1,
    "saving_pct": 14.2, "saving_interval_pct": [11.0, 17.5], "source": "ablation",
}
```

The outcome is `harmful` (a task got worse), `confirmed` (none did and the
interval is above zero), `no_gain` (the interval is at or below zero) or
`inconclusive`. A measurement taken on any task the finding was derived from
is `leaked` and ignored. A confirmed finding still authorizes nothing.

`evaluate_findings(analysis, labels)` scores findings against independent
labels (`removable`, `needed` or `no_gain`) and returns precision, recall,
false positives and abstentions. It stops with `status: leaked` if any label
was measured on a discovery task.

`calibration_observations(analysis)` turns measured findings into rows for
[conditioned calibration](CONDITIONED_CALIBRATION.md): the role's recorded time
share is the prediction, the paired saving the measurement. Nothing is fitted
or activated. That's your call, through `fit` and `approve`.

`cross_run_markdown(analysis)` renders a short table.

## Evaluation

Does counting across tasks flag better steps than the per-trace rules? This
was tested on fresh tasks before any of this analysis was tuned on them. The
evidence is in
[`research/cross-run-2026-12`](../research/cross-run-2026-12/README.md), and
the code is in [`examples/cross_run_eval`](../examples/cross_run_eval/run.py).

**Design.** Three agents from the
[December 2026 benchmark](OPTIMIZATION_BENCHMARK_2026_12.md) (extraction,
math, coding) ran on 32 new tasks each, none used by either earlier benchmark.
Each workload's tasks were split in two:

- **16 discovery tasks.** Both methods saw only these baseline runs, two
  repetitions each.
- **16 confirmation tasks.** Each optional step was switched off, and the
  paired runs decided the label. A step is removable when no task got worse
  and the saving's bootstrap interval is above zero. Labels come from the
  SQuAD, GSM8K and HumanEval scorers, not from AgentLoop.

The two methods:

- **Per-trace:** the current rule (`unchanged_output` or `repeated_result`)
  fires on at least half the discovery traces.
- **Cross-run:** `analyze_cohorts` with its default thresholds and
  `condition_on=("size",)`. `size` is long or short against the workload's
  median input length.

The tasks, splits, features, roles and thresholds were frozen before any run.
One rule changed after freezing, before any result was computed: unit tests
showed that comparing the halves of a cohort couldn't detect drift, so the
drift check now compares the latest quarter. It didn't affect this
evaluation, which has no drift.

| Step | Label (confirmation) | Per-trace | Cross-run (discovery) |
| --- | --- | --- | --- |
| Extraction: final check | needed: 2 tasks worse | flagged (24 of 32 traces) | changed 4 of 16 tasks, interval 10%–49%: not flagged |
| Extraction: second retrieval round | **removable**: 26% faster [21, 32] | flagged (26 of 32) | found new results on 3 of 16 tasks, interval 7%–43%: not flagged |
| Math: final check | needed: 1 task worse, 2 better | flagged (24 of 32) | changed 4 of 16, interval 10%–49%: not flagged |
| Coding: review | needed: 1 task worse | flagged (28 of 32) | changed 2 of 16, interval 3%–36%: not flagged |

| Method | Flagged | True positives | False positives | Precision | Recall |
| --- | --- | --- | --- | --- | --- |
| Per-trace | 4 | 1 | 3 | 0.25 | 1.0 |
| Cross-run | 0 | 0 | 0 | none | 0.0 |

- **Every false positive was removed, and so was the one true positive.**
  Each step changed something on at least 2 of 16 discovery tasks, which keeps
  the interval above 25%. Removing the second retrieval was harmless although
  it sometimes found new passages; equality can't tell that apart from a
  change that matters.
- **The size condition didn't help.** Every size subgroup had fewer than 12
  tasks, so all were `sparse`.
- **Abstentions:** no role abstained. Each had full fingerprint coverage and
  16 tasks, and each failed on the evidence.
- **Overhead:** a signature took 0.19 ms per trace and the analysis of all
  96 traces 1.6 ms, against 3.1 ms per trace for the per-trace rules
  (which do much more).

Read this as: cross-run equality is a precise filter, not a detector. On these
agents it would have stopped three harmful recommendations and found nothing
to recommend. Judged contribution, which could separate harmless changes from
needed ones, wasn't evaluated here: no judge ran. Four steps on three agents
is a small sample.

The same analysis on the December benchmark's held-out baseline traces, which
the design was not blind to, flagged only the coding review. It was removable
there, and the needed extraction check wasn't flagged.

## Limits

- A cohort needs at least 12 known tasks, and with 12 to 16 tasks a single
  change already fails the default threshold. The analysis is built to
  abstain rather than guess.
- Observed equality only shows a step changed nothing. A step that changes
  answers without improving them isn't found from fingerprints; that needs
  judged contribution or a measurement.
- Roles cover checks, rewrites, rephrasing and retrieval. Concurrency,
  caching and retry settings aren't roles; the
  [scheduling and retry passes](TRANSFORMATIONS.md#scheduling-and-retry-passes)
  handle them.
- Task pseudonyms are unsalted hashes. Don't treat them as anonymous.

## Compatibility

New and opt-in: nothing changes for code that doesn't call it. Existing rules,
findings, passes and sessions behave as before. Signatures use the
`agentloop.execution_signature/v1` schema and analyses `agentloop.cross_run/v1`.
