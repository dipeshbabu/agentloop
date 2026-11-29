# Optimization search

Once you have several candidate interventions, the next question is which ones
to use together. Each might be a reuse pass, a schedule or a cheaper model. Some
help on their own but conflict with each other. Some save time but cost answer
quality. `agentloop.optimization_search` runs a small, bounded search over them.
It returns a decision for you to review. It never applies or deploys anything.

```python
from agentloop.optimization_search import (
    Intervention, Objective, SearchBudget, SearchSpec, run_search,
)

spec = SearchSpec(
    interventions=[
        Intervention("reuse"),
        Intervention("parallel_tools"),
        Intervention("smaller_model"),
        Intervention("full_cache", conflicts_with={"reuse"}),
    ],
    tuning_cases=["t01", "t02", "t03"],
    held_out_cases=["h01", "h02"],
    objectives=[Objective("runtime_ms", "min"), Objective("cost_usd", "min")],
    quality_floor=0.0,
    budget=SearchBudget(max_attempts=80, max_elapsed_s=1800, max_cost_usd=5.0),
    seed=7,
)
report = run_search(spec, evaluate)
report["decision"]
```

You write `evaluate(interventions, case_id)`. It runs your agent on one case
with those interventions applied, for example through an
[experiment session](OPTIMIZATION_EXPERIMENTS.md) or the
[transformation registry](TRANSFORMATIONS.md), and returns:

```python
{"quality": 0.92, "runtime_ms": 1830.0, "cost_usd": 0.013}
```

`quality` is required and must come from your own independent check. Objective
metrics may be `None` when unknown. Return `{"status": "error", ...}` for a run
that failed.

## What the search does

1. **Freezes the specification.** Tuning and held-out cases must not overlap,
   by ID or, when you pass `case_digests`, by content. Quality is a constraint,
   never an objective.
2. **Runs the baseline**, with no interventions, on every tuning case.
3. **Runs each single intervention** on every tuning case. Tie order is shuffled
   with your seed, so runs are reproducible.
4. **Combines greedily.** It starts from the best single intervention that
   keeps quality, then adds the next one while the primary objective (the first
   listed) improves. It only combines interventions with no declared conflict,
   up to `max_combination_size`.
5. **Evaluates once on held-out cases.** The selected combination and the
   baseline run on cases the search never saw.

An intervention keeps quality when no tuning case's quality falls more than
`quality_floor` below the baseline's on that case, and every case ran
successfully. Unknown objective values never win.

## Budgets and stopping

| Limit | Stops when |
| --- | --- |
| `max_attempts` | That many case evaluations have run |
| `max_elapsed_s` | That much time has passed, by a monotonic clock |
| `max_cost_usd` | Counted cost reaches it, the next attempt's declared bound wouldn't fit, or an attempt's cost is unknown and can't be bounded |
| `cancel` event | You set it. The evaluator sees it too (below). |
| `KeyboardInterrupt` | Raised inside `evaluate`. The attempt is recorded as `interrupted`. |

A stopped search reports `stop_reason` and returns a decision of `incomplete`.
An incomplete search is never recommended.

### Hard and soft limits

A plain `evaluate(interventions, case_id)` callback is **cooperative**: the
search checks limits between attempts, so a single slow or expensive attempt
can run past a limit. The report says by how much.

To make limits hard, wrap your evaluator and declare what it enforces:

```python
from agentloop.optimization_search import AttemptFailedError, Evaluator

def run(interventions, case_id, context):
    # context.deadline and context.remaining_s(): when the time budget ends.
    # context.cancel: set when the search is cancelled.
    # context.cost_remaining_usd: cost budget left before this attempt.
    ...

evaluator = Evaluator(run=run, enforces_deadline=True, max_attempt_cost_usd=0.25)
report = run_search(spec, evaluator)
```

- `enforces_deadline=True` promises the evaluator stops by `context.deadline`.
  The time limit is then hard. An attempt that still finishes late is recorded
  (`late_s`), and the limit is reported as soft.
- `max_attempt_cost_usd` is an upper bound on one attempt's cost. Before each
  attempt the search reserves it, and refuses the attempt if it wouldn't fit
  in what's left (`cost_budget_insufficient_for_next_attempt`). The cost limit
  is then hard as long as no attempt exceeds its bound. One that does is
  recorded (`cost_bound_exceeded`), and the limit is reported as soft.

Declare only what your evaluator really guarantees: the report calls a limit
hard on the strength of these declarations. A provider that bills without
returning a usage figure can't be capped by AgentLoop alone.

`process_evaluator(command, cwd=...)` runs a command per attempt (an argv, no
shell) that prints the result as JSON on its last output line. It stops the
command and the processes it started when the time budget runs out or the
search is cancelled, so its time limit is hard.

### How cost is counted

Unknown consumption is never counted as zero:

- Every attempt's cost counts, including failed, errored and interrupted ones.
  Report it as `cost_usd` in an error result (`{"status": "error",
  "cost_usd": 0.02}`), or raise `AttemptFailedError(reason, cost_usd=...)`.
- Any other exception, or a result without `cost_usd`, has unknown cost. It
  counts at `max_attempt_cost_usd` when you declared one. Without a bound, a
  cost budget can't be checked, so the search stops with `cost_unknown`.
- An attempt still running when the search is cancelled is kept as
  `interrupted`, with its cost. Its metrics aren't used, and it's never retried.

## The report

| Field | Contents |
| --- | --- |
| `attempts` | Every evaluation in order, with its phase, interventions, case, status, metrics and `cost_usd` (`null` when unknown). Includes the baseline, failures, invalid results and interruptions. |
| `candidates` | Each combination's mean metrics, whether it kept quality, and which cases regressed or failed |
| `pareto` | Combinations that keep quality and aren't beaten on every objective |
| `held_out` | Baseline and selected results on held-out cases, and the net gain per objective |
| `decision` | `recommend_for_review`, `no_improvement`, `rejected` (held-out quality fell, or the gain didn't hold) or `incomplete`. A recommendation includes the combination's measured interaction: its gain minus the sum of its parts' gains. |
| `planned_attempts` | Attempts each phase needs, fixed before the search starts. Combinations are adaptive, so only their maximum is known. |
| `budget` | For attempts, time and cost: the limit, what was used, any overshoot, how it was enforced, whether it was a hard limit, and the stop reason. Cost shows the measured total and an upper bound that includes the bound of each unknown-cost attempt. |
| `overhead` | Attempts, elapsed time and evaluation time: the cost of searching |
| `report_sha256` | A digest of everything except wall-clock times. The same seed and results give the same digest. |
| `deployed` | Always `false` |

## Limits

- Greedy search can miss a combination whose parts look poor alone but work
  well together. Raise `max_combination_size`, or evaluate that combination
  directly, if you suspect one.
- A handful of tuning and held-out cases is a small sample. Treat a
  recommendation as a candidate for a proper paired study, not a settled result.
- Keep held-out cases for final checks only. Once a held-out result has
  influenced a choice, it's no longer held out.
