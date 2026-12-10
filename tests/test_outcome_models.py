import threading
from copy import deepcopy
from dataclasses import replace

import pytest

from agentloop.acceptance import AcceptanceContract
from agentloop.experience_ledger import (
    ExperienceError,
    ExperienceScope,
    build_snapshot,
    from_search_report,
    source_digest,
)
from agentloop.experiment_types import fingerprint
from agentloop.optimization_search import (
    Intervention,
    Objective,
    SearchBudget,
    SearchSpec,
    run_search,
)
from agentloop.outcome_models import evaluate_outcome_model, fit_outcome_model


def _rows(
    name,
    *,
    gain=50,
    quality=1,
    group=None,
    source="revision_1",
    framework="framework_1",
    model="model_1",
    evidence="synthetic",
    application="assistant",
    multigroup=False,
    cancelled=False,
):
    stop = threading.Event()
    tuning = f"{name}-t"
    held_out = [f"{name}-h1", f"{name}-h2"]
    spec = SearchSpec(
        interventions=[Intervention("reuse")],
        tuning_cases=[tuning],
        held_out_cases=held_out,
        objectives=[Objective("runtime_ms", "min")],
        budget=SearchBudget(max_attempts=20),
        acceptance=AcceptanceContract(10, min_quality=1, min_tasks=2, repetitions=2),
    )

    def evaluate(combo, case):
        if cancelled and combo:
            stop.set()
        improvement = (50 if case == tuning else gain) if combo else 0
        return {
            "runtime_ms": 100 - improvement,
            "quality": quality if combo and case != tuning else 1.0,
            "cost_usd": 0.25,
        }

    report = run_search(spec, evaluate, cancel=stop)
    scope = ExperienceScope("project", application, group or name, "held_out", evidence)
    cases = {
        tuning: replace(scope, task_group_id=f"{name}-tuning", split="tuning"),
        held_out[0]: scope,
        held_out[1]: replace(scope, task_group_id=f"{name}-other-holdout") if multigroup else scope,
    }
    return from_search_report(
        report,
        expected_sha256=source_digest(report),
        cases=cases,
        decision_scope=replace(scope, task_group_id=f"{group or name}-decision"),
        source_revision=source,
        framework_version=framework,
        model_version=model,
    )


def _snapshot(*rows):
    return build_snapshot("project", [record for batch in rows for record in batch])


def _fit(*rows, min_groups=3):
    return fit_outcome_model(_snapshot(*rows), project_id="project", min_groups=min_groups)


def _score(training, held_out, *, min_groups=2):
    return evaluate_outcome_model(training, held_out, project_id="project", min_groups=min_groups)


@pytest.mark.parametrize(("gain", "rate", "probability"), [(50, 1.0, 0.8), (-25, 0.0, 0.2)])
def test_grouped_fit_shrinks_extremes_and_preserves_negative_gains(gain, rate, probability):
    batches = [_rows(f"example-{index}", gain=gain) for index in range(3)]
    model = _fit(*batches)
    cohort = next(iter(model["cohorts"].values()))
    assert cohort["group_count"] == cohort["decision_count"] == 3
    assert cohort["success"]["mean_group_rate"] == rate
    assert cohort["success"]["smoothed_probability"] == probability
    low, high = cohort["success"]["group_mean_bound_95"]
    assert low <= rate <= high and low < high
    assert cohort["measured_gain_pct"]["median"] == gain
    assert cohort["gain_metric"] == "runtime_ms"
    assert model["state"] == "inactive"
    assert model["schema"] == "agentloop.outcome_model/v1"
    assert model["experiment_resources"] == {
        "observed_cost_usd": None,
        "execution_duration_s": None,
    }
    assert model["artifact_sha256"] == fingerprint(
        {key: value for key, value in model.items() if key != "artifact_sha256"}
    )
    assert model == _fit(*reversed(batches))


def test_faster_but_incorrect_never_supplies_a_positive_label():
    batches = [_rows(f"example-{index}", quality=0.5) for index in range(2)]
    assert all(rows[-1]["outcome"]["status"] == "rejected" for rows in batches)
    model = _fit(*batches, min_groups=2)
    cohort = next(iter(model["cohorts"].values()))
    assert cohort["success"]["mean_group_rate"] == 0
    assert cohort["measured_gain_pct"]["median"] == 50


def test_training_and_scoring_weight_groups_equally():
    training = _snapshot(
        _rows("train-1", group="train-repeat"),
        _rows("train-2", group="train-repeat"),
        _rows("train-3", gain=-25),
    )
    model = fit_outcome_model(training, project_id="project", min_groups=2)
    cohort = next(iter(model["cohorts"].values()))
    assert cohort["group_count"] == 2
    assert cohort["decision_count"] == 3
    assert cohort["success"]["smoothed_probability"] == 0.5
    assert cohort["measured_gain_pct"]["median"] == 12.5

    held_out = _snapshot(
        _rows("test-1", group="test-repeat", gain=25),
        _rows("test-2", group="test-repeat", gain=25),
        _rows("test-3", gain=-50),
    )
    result = _score(training, held_out)
    assert result["artifact_sha256"] == model["artifact_sha256"]
    assert result["held_out_snapshot_sha256"] == held_out["snapshot_sha256"]
    assert result["scored_group_count"] == result["eligible_group_count"] == 2
    assert result["scored_decision_count"] == result["eligible_decision_count"] == 3
    assert result["abstentions"] == {}
    assert result["scores"] == {
        "brier": 0.25,
        "reference_brier_at_half": 0.25,
        "mean_predicted_success": 0.5,
        "observed_success_rate": 0.5,
        "gain_mae_pct": 37.5,
        "reference_gain_mae_at_zero_pct": 37.5,
        "gain_band_coverage": 0.5,
    }


def test_score_abstains_on_sparse_unseen_or_stale_context():
    training = _snapshot(_rows("train-1"), _rows("train-2"), _rows("train-3", model="old"))
    held_out = _snapshot(
        _rows("test-1", model="old"),
        _rows("test-2", source="revision_2"),
        _rows("test-3", framework="framework_2"),
        _rows("test-4", application="other_app"),
        _rows("test-5", evidence="developer_controlled"),
    )
    result = _score(training, held_out)
    assert result["abstentions"] == {"sparse_cohort": 1, "unseen_or_incompatible_cohort": 4}
    assert result["scores"] is None
    assert result["scored_group_count"] == 0
    assert result["eligible_group_count"] == 5


def test_unverified_and_ambiguous_records_remain_visible_in_exclusion_counts():
    decision_only = _rows("decision-only")[-1:]
    model = _fit(
        _rows("unknown-version", model=None),
        _rows("unknown-evidence", evidence="unspecified"),
        _rows("cancelled", cancelled=True),
        _rows("mixed-groups", multigroup=True),
        decision_only,
    )
    assert model["cohorts"] == {}
    counts = model["training_exclusions"]
    assert counts["unknown_context"] == 2
    assert counts["unverified_cancelled"] == 1
    assert counts["multiple_held_out_task_groups"] == 1
    assert counts["missing_linked_held_out_comparisons"] == 1
    assert counts["outside_native_search_decisions"] > 0


def test_overlap_check_uses_source_records_even_if_the_decisions_would_be_excluded():
    first = _snapshot(_rows("same-receipt", group="first-group", model=None))
    relabeled = _snapshot(_rows("same-receipt", group="second-group", model=None))
    with pytest.raises(ExperienceError, match="source receipt"):
        _score(first, relabeled)
    changed_receipt = _snapshot(_rows("new-receipt", group="first-group", model=None))
    with pytest.raises(ExperienceError, match="application/task group"):
        _score(first, changed_receipt)


def test_a_receipt_cannot_inflate_support_through_multiple_decision_labels():
    first = _rows("same-receipt", group="first-group")[-1:]
    relabeled = _rows("same-receipt", group="second-group")[-1:]
    with pytest.raises(ExperienceError, match="conflicting content for the same experience record"):
        _fit(first, relabeled)


def test_wrong_project_and_tampered_inputs_fail_validation():
    training = _snapshot(_rows("train"))
    held_out = _snapshot(_rows("test"))
    with pytest.raises(ExperienceError, match="unexpected project"):
        fit_outcome_model(training, project_id="other_project")
    tampered = deepcopy(held_out)
    tampered["snapshot_sha256"] = "0" * 64
    with pytest.raises(ExperienceError, match="snapshot digest"):
        _score(training, tampered)
    with pytest.raises(ExperienceError, match="min_groups"):
        _score(training, held_out, min_groups=True)
