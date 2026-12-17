# Offline outcome baseline

AgentLoop can summarize how often a previously attempted optimization passed
its native acceptance contract and how much the measured objective changed.
The Python API returns an inactive artifact and can score it against separate
task groups. It does not affect runtime selection or verify a new candidate.

## Prepare the evidence

Use two pinned [experience snapshots](EXPERIENCE_LEDGER.md) from the same
project. Keep every receipt and task group in just one snapshot, including
tuning and unsuccessful records. Assign stable group IDs before running the
experiments so repeated or related tasks share a group. A search decision in a
training snapshot still needs its own native held-out comparisons. The
evaluation snapshot supplies a separate set of search decisions for scoring
the model.

Record the source, framework, model and strategy versions with the evidence.
For a given model cohort, use the same acceptance contract, objective direction
and execution conditions across runs. Snapshot v1 records the metric and
outcome, but has no comparable contract, objective direction or verifier
identifier. The host must verify that these agree before modeling.

```python
from agentloop.experience_ledger import read_snapshot
from agentloop.outcome_models import evaluate_outcome_model, fit_outcome_model

project_id = "project_1"
training = read_snapshot("runs/experience", training_digest, project_id=project_id)
held_out = read_snapshot("runs/experience", held_out_digest, project_id=project_id)

model = fit_outcome_model(training, project_id=project_id)
evaluation = evaluate_outcome_model(training, held_out, project_id=project_id)
assert evaluation["artifact_sha256"] == model["artifact_sha256"]
```

Supply `training_digest` and `held_out_digest` from the snapshot collection
record. Each function validates its inputs. Evaluation reproduces the fit
from the pinned training evidence so changing the snapshot or `min_groups`
changes the artifact being scored.

## Interpret the artifact

`agentloop.outcome_model/v1` records the training digest, independent group
minimum, cohort support, evidence exclusions and artifact digest. Cohorts
match the application, evidence class, version labels, primary gain metric and
chosen action IDs exactly. Each usable decision must link to observed baseline
and candidate comparisons in one held-out task group from the same receipt.
Searches spanning multiple groups are excluded because their reported effect
is aggregate. The fitter uses the linked comparisons' group rather than the
aggregate decision's assigned group.

- **Success** is native acceptance on held-out evidence. Equal-weight group
  rates produce a success estimate with one success and one failure of prior
  weight. The 95% Hoeffding bound describes the mean of independent bounded
  group rates under the sampling assumption. Selection and shared task
  dependencies can invalidate that assumption.
- **Gain** is the signed percentage change in the declared metric, summarized
  across group means. Rejected decisions with measured gains contribute to
  that summary and receive a failed acceptance label. This includes measured
  speedups that failed a quality gate. The gain band uses the empirical 5th
  and 95th percentiles and has no guaranteed predictive coverage.
- **Unknowns** remain explicit. The fitter counts incomplete and unverified
  decisions as exclusions and leaves them in the source snapshot. It abstains
  for unfamiliar contexts or fewer than three independent groups by default.
  Experiment duration and billed cost stay `null`. Search-reported charges
  can be estimates and evaluation time can reflect replay.

`agentloop.outcome_model_scores/v1` records the model and held-out digests,
eligible and scored denominators, exclusions and abstentions. Scored groups
receive equal weight. Scores report Brier loss, mean predicted and observed
acceptance, mean absolute gain error in percentage points and the proportion
of gains inside the training gain band. The constant references use a 50%
success probability and zero gain on the same supported rows. An evaluation
with no supported observations returns `scores: null`.

## Compare resource estimates and heuristic gain forecasts

Pass `include_attempt_resources=True` to fitting and evaluation to get the
version 2 artifact. Resource cohorts use the same compatibility rules as
outcomes, with separate cohorts for each attempt phase and action set. The
model gives each task group equal weight and reports median, 5th and 95th
percentiles, support counts, and missing measurements separately for trace
duration and observed billing. A metric needs enough independent groups with
that measurement. Failed and cancelled attempts can contribute an explicitly
observed bill. Their incomplete trace duration stays unknown.

Trace duration measures execution inside the recorded trace. Full experiment
wall time stays unknown because evaluator calls can replay a prior receipt.
Only [explicit host billing evidence](EXPERIENCE_LEDGER.md#import-an-interrupted-search)
supplies a bill. Resource evaluation reports group-weighted absolute error,
empirical band coverage, and how many attempts could be scored.

If you froze heuristic gain forecasts before the experiments, link them to
their native decision records and pass `gain_forecasts={decision_id: gain_pct}`
to `evaluate_outcome_model`. The IDs are the ledger records' `experience_id`
values. Supply forecasts for training and held-out decisions. The report
hashes the forecast input and compares the raw heuristic, the existing
conditioned-ratio calibration, and the outcome model on the same supported
holdout decisions. Fit uses at most one aggregated ratio per training group
in each compatible cohort. The report counts missing inputs and abstentions.
Keep the original frozen forecasts so the timing and origin of the
predictions can be verified independently of the outcome report.

## Reproduce and bound the claims

```bash
uv run --frozen pytest -q tests/test_outcome_models.py tests/test_experience_ledger.py
```

The test workload is synthetic and requires no providers. Current evidence
covers compatible contexts within a known application. A new application,
version, or action combination receives no estimate. Observed decisions come
from candidates selected by bounded search, so they cannot establish the
performance of untried actions. Resource and forecast fixtures exercise
the metrics on synthetic workloads. Generalization to fresh applications
and evidence with independently verified billing remain unmeasured.

Reproject retained native receipts when a future snapshot schema adds fields.
Supply missing metadata only when the original run recorded it. Refit and
rescore using the new contract and retain the old artifacts with their
snapshot digests for reproducibility.

Use an [offline learning round](LEARNING_ROUNDS.md) to pin a model, a fresh
held-out comparison, and the explicit review receipt together.
