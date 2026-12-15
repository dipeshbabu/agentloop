# Offline policy evaluation

Use `agentloop.offline_policy` to evaluate a frozen decision table on a fully
observed fixture matrix or a log with known action probabilities. The report
keeps coverage and unsupported cases visible. Use prospective matched-budget
trials with independent scorers to evaluate a policy for promotion.

## Evaluate from the command line

Save the frozen protocol, frozen policy, and evidence objects as three UTF-8
JSON files. The `schema` in the evidence file chooses fixture replay or logged
evaluation. The Python example below writes the three files.

```sh
agentloop policy evaluate --protocol protocol.json --policy policy.json --evidence evidence.json
```

The command prints one JSON report to stdout. Each artifact may contain up to
8 MiB. Errors identify the invalid file option or the incompatible artifact
and exit with status 2. Insufficient evidence produces a valid report with
`"status": "unsupported"` and a null `estimate`. Read that status before using
the result. The command evaluates the supplied artifacts locally and leaves
them intact.

## Freeze the evaluation

`freeze_offline_protocol` creates `agentloop.offline_policy_protocol/v1`.
It binds the project, scoring-input SHA-256, metric, effective sample-size
minimum, clipping thresholds, and exact case membership of three splits.
Each group and case belongs to one split. The project, group, case, metric and
action names are opaque identifiers. Supply aggregate scored values as evidence.
Keep raw inputs and outputs in their original project artifacts.

```python
import hashlib
import json
from pathlib import Path

from agentloop.offline_policy import (
    LOG_SCHEMA,
    evaluate_logged_policy,
    freeze_offline_policy,
    freeze_offline_protocol,
)

scorer_hash = hashlib.sha256(Path("frozen-scorers.json").read_bytes()).hexdigest()
protocol = freeze_offline_protocol(
    project="cart",
    splits={
        "fit": {"early": ["fit-1"]},
        "validation": {"review": ["valid-1"]},
        "evaluation": {"holdout": ["eval-1", "eval-2"]},
    },
    metric="gain_ms",
    scorer_sha256=scorer_hash,
    minimum_ess=2,
    weight_clips=[2, 5],
)
policy = freeze_offline_policy(
    protocol,
    policy_id="reviewed-reuse",
    decisions={"eval-1": "reuse", "eval-2": "reuse"},
)

log = {
    "schema": LOG_SCHEMA,
    "protocol_hash": protocol["protocol_hash"],
    "rows": [
        {
            "case_id": case,
            "group_id": "holdout",
            "eligible_actions": ["reuse", "baseline"],
            "selected_action": "reuse",
            "propensities": {"reuse": 0.5, "baseline": 0.5},
            "outcome_status": "completed",
            "observed_value": value,
        }
        for case, value in [("eval-1", 3.0), ("eval-2", 1.0)]
    ],
}
report = evaluate_logged_policy(protocol, policy, log)
assert report["estimate"] == 4.0
assert report["effective_sample_size"] == 2.0

for name, artifact in {"protocol": protocol, "policy": policy, "evidence": log}.items():
    Path(f"{name}.json").write_text(json.dumps(artifact, indent=2), encoding="utf-8")
```

Freeze a comparator's decision table with the same protocol before viewing
held-out outcomes, then evaluate it on the same evidence. Both report formats
require exactly one row per frozen evaluation case and the original group for
each case. A target action must belong to the recorded eligible set. File and
protocol hashes bind artifacts together. The evaluator trusts custody of the
frozen artifacts and the recorded probabilities, including which design produced
them. Keep that information with the original evidence.

## Replay a fully observed fixture

Use `FIXTURE_SCHEMA` and `replay_fixture_policy`. Each row has `case_id`,
`group_id`, `eligible_actions`, and `outcomes`. The `outcomes` mapping has one
finite scalar measurement per eligible action, or `null` for an unavailable
measurement. The report lists incomplete cases and abstains if the matrix has
any missing outcome. A complete matrix gives the mean of the policy's selected
values, weighted equally over the frozen cases.

## Evaluate a known-propensity log

Use `LOG_SCHEMA` and `evaluate_logged_policy` as above. Each row stores its
eligible actions, actual `selected_action`, and full `propensities` distribution
from the logging policy. Use `null` if those probabilities are unknown. The
observed value is available only for completed outcomes. Failed, cancelled, and
unknown attempts remain in the log with `observed_value: null`.

The evaluator averages inverse-propensity weighted observed outcomes over all
planned cases. Only an exact match between the logged action and the target
action contributes a weighted measurement. Target actions with zero support,
missing probabilities, missing matched outcomes, or non-finite weights make the
estimate unsupported. The report counts censored rows and exact matches on the
full denominator. The configured minimum effective sample size applies to the
unclipped weights. Diagnostic clipping results show how a maximum weight changes
the estimate and effective sample size. A deterministic log that never tried a
target action gives an unsupported verdict for that case.

Use results as diagnostics for the supplied logging design and frozen metric.
The estimate assumes the true logging probabilities, representative logged
contexts, and a reproducible scalar outcome produced by the independent scorer.
Effective sample size describes weight concentration. It does not account for
correlated cases in a group or provide a confidence interval. The API keeps
promotion evidence disabled. A prospective evaluation and native quality,
budget, and performance gates remain downstream work.

Run `python -m pytest tests/test_offline_policy.py` for biased and fully
observed fixtures, deterministic logging, extreme weights, and artifact
compatibility checks. The v1 contract consumes JSON-compatible evidence
supplied by the caller. Existing intervention and session records have their
own formats and can be adapted to this evaluation view by a host.

## Run a prospective comparison

Run the local retrieval benchmark from a checkout with a new output directory.
The benchmark freezes the inputs, independent reference ranking, policy
decisions, and acceptance contract before running any of the three policies.

```bash
uv run --frozen python -m scripts.benchmark_offline_policy --out runs/policy-validation
```

Each policy gets the same tasks, number of attempts, and queries per attempt.
The benchmark rotates execution order and measures CPU retrieval latency.
An independent scorer checks the complete ranked output, including ties.
The deliberately incorrect policy tests the quality gate. The report keeps
the actual before-and-after decision separate from fixture replay and from
the incumbent-only log, which has zero overlap for the alternative policy.

The frozen plan, raw attempts, and decisions are saved in the output directory.
These synthetic workloads make no provider requests. Local operating cost
remains unknown. Use the result to validate evaluation behavior on this
workload and host. Production promotion requires its own evidence and review.
