# Offline intervention selection

Use `agentloop.intervention_selector` to compare proposed action orderings from
the same host-approved set. It produces a deterministic trial decision for
offline evaluation. Existing optimization sessions continue to use their own
search and verification workflow.

## Choose an action to evaluate

The host supplies up to 64 eligible `Intervention` values in its static
preference order, with unique opaque names. Gate them against the current
effect, permission, conflict and quality contracts first. Give each policy the
same action set and remaining trial capacity. If time, cost or attempt limits
prevent another trial, supply `remaining_attempts=0`.

```python
from agentloop.intervention_selector import (
    CalibratedEstimate,
    replay_selection,
    select_intervention,
)
from agentloop.optimization_search import Intervention

key = "local.retrieval.runtime.calibration-v1"
decision = select_intervention(
    [Intervention("unseen-option"), Intervention("reuse-option")],
    remaining_attempts=1,
    calibration_key=key,
    estimates={
        "reuse-option": CalibratedEstimate(
            calibration_key=key,
            independent_cases=8,
            quality_failures=0,
            verified_probability=0.75,
            net_value_interval=(20.0, 40.0),
        )
    },
)

assert decision["selected"] == "reuse-option"
assert replay_selection(decision) == decision
```

The example uses illustrative estimates. The host owns provenance and provides
a project-local calibration key binding the cohort, scorer, source and model
versions, objective units, and frozen calibration artifact. Use one consistent
net value convention, with positive values favoring the intervention and
negative values favoring the baseline. Keep the interval, verified-improvement
probability and count of independently observed quality failures separate. Each
independent case counts once. Preserve unknown values as `None`.

## Interpret the decision

- **`static` v1** follows the host's order. This supports explicitly approved
  no-op controls and establishes a baseline for equal-budget comparisons.
- **`calibrated_net_value` v1** ranks compatible estimates with at least five
  independent cases, no observed quality failure, positive verified-improvement
  probability, and a strictly positive lower value bound. It uses that bound as
  the score, then breaks ties by verified probability and host order. Five
  cases is a policy cutoff. Calibration and generalization still require
  independent evaluation.
- **Static fallback** uses host order when evidence is unseen, sparse, stale or
  incomplete. The reason records insufficient calibration or an unsupported
  requested policy. Calibrated fallback skips compatible estimates that show
  no gain or whose interval includes zero.
- **Abstention** records exhausted capacity, an empty eligible set, adverse
  history on all remaining actions, or the absence of a supported gain or
  fallback. A recorded quality failure in compatible evidence suppresses that
  action for both policies, even with sparse observations.

The `agentloop.intervention_selection/v1` receipt keeps the exact eligible set,
the evidence supplied for every action, the requested and applied policies, the
score and interval, and either one selected trial or an abstention. Selection
probabilities describe the deterministic rule. The selected action receives
probability one and all alternatives zero. An abstention has unknown action
probabilities. Counterfactual evaluation requires observed logging propensities
and overlap. `replay_selection` checks a saved receipt by recomputing the
decision from its recorded inputs. Keep the inputs and receipt in trusted
project storage.

Existing sessions require no migration. The host's existing budget and
independent verification contracts govern any approved trial. Connecting this
experiment to a decision ledger is a separate step. The effect on
verified-improvement rates and trial costs on application-owned workloads
remains unmeasured. See the
[offline evaluation guide](OFFLINE_POLICY_EVALUATION.md) for frozen protocols,
matched budgets and appropriate evidence.

## Compare selection policies under one trial budget

```bash
uv run --frozen python -m scripts.benchmark_intervention_selector --out runs/selector-study
```

This CPU retrieval example calibrates from five frozen task groups, then
compares static and calibrated selection on disjoint held-out tasks. Both
policies receive the same approved action set and budget of one candidate
trial. Each selected candidate is verified against the same independent
reference and acceptance contract. Choosing the baseline action consumes a
trial and receives zero improvement credit.

The report records verified-improvement rates, first verified attempts,
quality failures, abstentions, selection overhead, and the native verdicts.
The benchmark retains the fitting attempts, frozen decisions, and held-out
measurements alongside it. It uses synthetic inputs and actual local timings.
Local operating cost remains unknown. The receipts support offline review.
Session execution continues to require host approval and verification.

Run `uv run --frozen python -m pytest tests/test_intervention_selector.py -q`
to reproduce the policy, boundary and replay checks.
