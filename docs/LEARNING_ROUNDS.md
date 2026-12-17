# Offline learning rounds

A learning round connects native search evidence, a candidate selector, a
prospective held-out comparison, and a review record. The host invokes each
step and keeps execution permissions, scoring, and activation under its
existing controls.

## Freeze the inputs

Use two project-scoped [experience snapshots](EXPERIENCE_LEDGER.md) for
fitting and validation. Build an [offline policy protocol](OFFLINE_POLICY_EVALUATION.md)
whose final evaluation groups are fresh. Keep one stable content digest per
case. Reused evaluation IDs, groups, or content are rejected even after an
earlier round was abandoned. The round's UTC cutoff records when the host
froze those exact snapshots. Preserve the original observation and consent
records with the source evidence.

The installed CLI exposes the same workflow. Put the preparation arguments
from the Python example into a JSON config with schema
`agentloop.learning_round_inputs/v1`. Supply the training and validation
snapshots as separate files. JSON keeps the plan digest and directory visible
for approval and later verification.

```bash
agentloop learning prepare round-inputs.json --root runs/rounds --training training.json --validation validation.json --json
agentloop learning fit runs/rounds/project_1/round_1 training.json validation.json --approve PLAN_SHA256 --revision COMMIT --json
agentloop learning report runs/rounds/project_1/round_1 --plan-sha256 PLAN_SHA256 --revision COMMIT --json
```

Cancel a running fit with the terminal interrupt. The round retains an
interruption record. Resume by running `agentloop learning resume` with the
same arguments and approval. Use `learning evaluate` with independently scored
evidence and its pinned digest, then `learning review` with the exact
evaluation digest and the operator's decision.

```python
from agentloop.acceptance import AcceptanceContract
from agentloop.learning_round import LearningRound
from agentloop.optimization_search import Objective

round_ = LearningRound.prepare(
    "runs/rounds",
    project_id="project_1",
    round_id="round_1",
    application_id="repo_helper",
    evidence_kind="developer_controlled",
    versions={
        "source": "approved_revision",
        "framework": "python_3.12",
        "model": "local_model",
        "strategy": "seeded_greedy_search_v2",
    },
    protocol=protocol,
    case_digests=case_digests,
    action_order=["incumbent", "candidate"],
    training=training,
    validation=validation,
    acceptance=AcceptanceContract(5, min_quality=1, min_tasks=2, repetitions=2),
    objective=Objective("runtime_ms"),
    attempt_budget=8,
)
print(round_.status())
proposal = round_.fit(training, validation)
```

The attempt budget covers both arms of every planned pair. This example has
two evaluation tasks and two repetitions. The first eligible action is the
incumbent. The candidate selector considers compatible, independently
verified training groups and falls back to the incumbent when evidence can't
support a change. Both policies are frozen before held-out execution.

## Record a comparison and review

Run both frozen actions for every planned case and repetition using a
host-approved runner and the frozen independent scorer. Submit paired
evidence with schema `agentloop.learning_round_evaluation/v1`. Supply
`plan_sha256`, `proposal_sha256`, `scorer_sha256`, and `pairs`. Each pair
contains `case`, `repetition`, and the `baseline` and `candidate` attempts.
Each attempt records its planned `action`, `status`, observed `metrics`, and
named `checks`. Retain failed and unmeasured slots.

```python
result = round_.evaluate(evidence, expected_sha256=pinned_evidence_digest)
decision = round_.review(approved=False, reviewer_ref="review_1")
```

An approval requires both a changed policy and an independently accepted
result. A rejection or an inconclusive comparison leaves the incumbent in
the record. Review produces an inactive artifact that can inform a future
round. Link it using `previous_review=(round_id, review_sha256)` when preparing
the next round. A linked rejection keeps the prior incumbent. The host
controls any later use.

An approved round can supply a proposal to the [strategy registry](STRATEGY_VERSIONS.md)
for a separate scoped activation review.

Keep the original plan digest. Use `LearningRound.open` with it and the
current source revision to resume. `status()` reads the existing phase and
interruption records. An interrupted fit or evaluation can be retried
with the same pinned inputs. Completed phases return the same receipt.

```bash
uv run --frozen python -m pytest -q tests/test_learning_round.py
```

The local fixture exercises two sequential rounds with independently scored
synthetic outcomes, a rejected trial, and stale or reused evidence. It
measures workflow behavior. Field benefit and resource costs require their
own prospective measurements.

## Measure a learning curve

```bash
uv run --frozen python -m scripts.benchmark_learning_rounds --out runs/learning-curve
```

This retrieval benchmark freezes three chronological cohorts with new case
identities and inputs. The first cohort has small rankings. The middle
cohort increases the required ranking size to test transfer under drift.
Fresh native attempts provide the evidence for the later round. Each
selector gets one candidate trial with the same paired evaluation budget.

The benchmark compares a fixed ordering, empirical gain ranking, and the
adaptive learning round. A fixed heap candidate provides an additional
reference. No-change and deliberately incorrect controls qualify the
comparison. The report preserves actual quality failures, accepted and
rejected gates, calibration scores, measured effort, and each policy's
first verified trial. Coverage is measured over alternatives independently
tested in the same cohort.

The cumulative sample result subtracts recorded evidence acquisition and
selection time for learned policies. Repeated attempts do not increase
the independent task count. The fixture uses synthetic data and real
CPU timings with no provider calls. Keep the frozen plan, native reports,
snapshots, choices, and review receipts together when interpreting results.
