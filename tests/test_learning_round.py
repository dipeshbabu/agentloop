import json
from dataclasses import replace

import pytest

from agentloop import learning_round
from agentloop.acceptance import AcceptanceContract
from agentloop.experience_ledger import (
    ExperienceScope,
    build_snapshot,
    from_search_report,
    source_digest,
)
from agentloop.experiment_types import fingerprint
from agentloop.intervention_selector import MIN_INDEPENDENT_CASES
from agentloop.learning_round import EVALUATION_SCHEMA, LearningRound, LearningRoundError
from agentloop.offline_policy import freeze_offline_protocol
from agentloop.optimization_search import Intervention, Objective, SearchSpec, run_search

PROJECT = "project"
VERSIONS = {
    "source": "revision_1",
    "framework": "framework_1",
    "model": "model_1",
    "strategy": "seeded_greedy_search_v2",
}
ACCEPTANCE = AcceptanceContract(10, min_quality=1, min_tasks=2, repetitions=2)


def snapshot(name, action):
    rows = []
    for index in range(MIN_INDEPENDENT_CASES):
        group = f"{name}-{index}"
        t, h1, h2 = (f"{group}-{suffix}" for suffix in ("t", "h1", "h2"))
        native = run_search(
            SearchSpec(
                interventions=[Intervention(action)],
                tuning_cases=[t],
                held_out_cases=[h1, h2],
                objectives=[Objective("runtime_ms")],
                acceptance=ACCEPTANCE,
            ),
            lambda chosen, case: {"runtime_ms": 50 if chosen else 100, "quality": 1},
        )
        scope = ExperienceScope(PROJECT, "retrieval", group, "held_out", "synthetic")
        rows.extend(
            from_search_report(
                native,
                expected_sha256=source_digest(native),
                cases={
                    t: replace(scope, task_group_id=f"{group}-tuning", split="tuning"),
                    h1: scope,
                    h2: scope,
                },
                decision_scope=replace(scope, task_group_id=f"{group}-aggregate"),
                source_revision=VERSIONS["source"],
                framework_version=VERSIONS["framework"],
                model_version=VERSIONS["model"],
            )
        )
    return build_snapshot(PROJECT, rows)


def prepare(
    root, name, training, validation, *, held_label=None, content_label=None, previous=None
):
    label = name if held_label is None else held_label
    content_label = label if content_label is None else content_label
    cases = [f"{label}-holdout-1", f"{label}-holdout-2"]
    protocol = freeze_offline_protocol(
        project=PROJECT,
        metric="runtime_ms",
        scorer_sha256=fingerprint("independent ranking"),
        splits={
            "fit": {},
            "validation": {},
            "evaluation": {f"{label}-group-{i}": [case] for i, case in enumerate(cases)},
        },
    )
    return LearningRound.prepare(
        root,
        project_id=PROJECT,
        round_id=name,
        application_id="retrieval",
        evidence_kind="synthetic",
        versions=VERSIONS,
        protocol=protocol,
        case_digests={case: fingerprint([content_label, i]) for i, case in enumerate(cases)},
        action_order=["incumbent", "reuse", "index"],
        training=training,
        validation=validation,
        acceptance=ACCEPTANCE,
        objective=Objective("runtime_ms"),
        attempt_budget=8,
        previous_review=previous,
    )


def evidence(round_, proposal, *, quality=1.0):
    plan = round_.status()
    incumbent = plan["incumbent"]["decisions"]
    candidate = proposal["candidate"]["decisions"]
    return {
        "schema": EVALUATION_SCHEMA,
        "plan_sha256": round_.plan_sha256,
        "proposal_sha256": proposal["sha256"],
        "scorer_sha256": fingerprint("independent ranking"),
        "pairs": [
            {
                "case": case,
                "repetition": repetition,
                "baseline": {
                    "action": incumbent[case],
                    "status": "ok",
                    "metrics": {"runtime_ms": 100, "quality": 1},
                    "checks": {},
                },
                "candidate": {
                    "action": candidate[case],
                    "status": "ok",
                    "metrics": {"runtime_ms": 45, "quality": quality},
                    "checks": {},
                },
            }
            for case in incumbent
            for repetition in range(2)
        ],
    }


def test_learning_rounds_update_order_and_keep_incumbent_after_rejecting_a_candidate(tmp_path):
    train1, valid1 = snapshot("train1", "reuse"), snapshot("valid1", "reuse")
    first = prepare(tmp_path, "first", train1, valid1)
    assert first.status()["state"] == "prepared"
    proposal = first.fit(train1, valid1)
    assert proposal["selection"]["selected"] == "reuse"
    assert proposal["active"] is False
    assert first.fit(train1, valid1) == proposal
    failed = evidence(first, proposal, quality=0)
    assessment = first.evaluate(failed, expected_sha256=fingerprint(failed))
    assert assessment["attempts"] == 8
    assert assessment["acceptance"]["verdict"] == "rejected"
    assert first.evaluate(failed, expected_sha256=fingerprint(failed)) == assessment
    with pytest.raises(LearningRoundError, match="verified held-out improvement"):
        first.review(approved=True, reviewer_ref="review1")
    review = first.review(approved=False, reviewer_ref="review1")
    assert review["approved"] is False
    assert review["active"] is False
    assert set(review["incumbent"]["decisions"].values()) == {"incumbent"}
    assert first.review(approved=False, reviewer_ref="review1") == review

    train2, valid2 = snapshot("train2", "index"), snapshot("valid2", "index")
    second = prepare(tmp_path, "second", train2, valid2, previous=("first", review["sha256"]))
    assert second.status()["previous_review"] == {"round_id": "first", "sha256": review["sha256"]}
    updated = second.fit(train2, valid2)
    assert updated["selection"]["selected"] == "index"
    observed = evidence(second, updated)
    verified = second.evaluate(observed, expected_sha256=fingerprint(observed))
    assert verified["reviewable_improvement"] is True
    assert second.review(approved=True, reviewer_ref="review2")["active"] is False
    assert first.status()["state"] == second.status()["state"] == "review"
    assert first.status()["incumbent"] == review["incumbent"]


def test_interruption_and_stale_or_changed_inputs_can_resume_safely(tmp_path, monkeypatch):
    training, validation = snapshot("fit", "reuse"), snapshot("check", "reuse")
    round_ = prepare(tmp_path, "round", training, validation)

    def interrupted(*args, **kwargs):
        raise KeyboardInterrupt

    with monkeypatch.context() as patch:
        patch.setattr(learning_round, "fit_outcome_model", interrupted)
        with pytest.raises(KeyboardInterrupt):
            round_.fit(training, validation)
    assert round_.status()["state"] == "prepared"
    assert round_.status()["interruption_count"] == 1
    with pytest.raises(LearningRoundError, match="source revision is stale"):
        LearningRound.open(
            tmp_path,
            project_id=PROJECT,
            round_id="round",
            plan_sha256=round_.plan_sha256,
            revision="different",
        )
    resumed = LearningRound.open(
        tmp_path,
        project_id=PROJECT,
        round_id="round",
        plan_sha256=round_.plan_sha256,
        revision=VERSIONS["source"],
    )
    with pytest.raises(LearningRoundError, match="frozen cutoff"):
        resumed.fit(snapshot("later", "index"), validation)
    assert resumed.fit(training, validation)["active"] is False


def test_round_rejects_holdout_reuse_even_if_the_case_ids_change(tmp_path):
    training, validation = snapshot("fit", "reuse"), snapshot("check", "reuse")
    prepare(tmp_path, "first", training, validation, held_label="held", content_label="contents")
    with pytest.raises(LearningRoundError, match="held out in an earlier round"):
        prepare(
            tmp_path, "repeat", training, validation, held_label="renamed", content_label="contents"
        )


def test_round_retains_unknown_outcomes_and_rejects_mutated_artifacts(tmp_path):
    training, validation = snapshot("fit", "reuse"), snapshot("check", "reuse")
    round_ = prepare(tmp_path, "round", training, validation)
    proposal = round_.fit(training, validation)
    incomplete = evidence(round_, proposal)
    incomplete["pairs"][0]["candidate"]["metrics"] = {}
    report = round_.evaluate(incomplete, expected_sha256=fingerprint(incomplete))
    assert report["acceptance"]["verdict"] == "indeterminate"
    assert report["reviewable_improvement"] is False
    assert report["evidence"] == incomplete
    with pytest.raises(LearningRoundError, match="different held-out evidence"):
        changed = evidence(round_, proposal)
        round_.evaluate(changed, expected_sha256=fingerprint(changed))
    path = round_.path / "proposal.json"
    path.write_text(json.dumps({**proposal, "active": True}), encoding="utf-8")
    with pytest.raises(LearningRoundError, match="digest"):
        round_.status()


def test_round_preserves_equal_trial_budget_and_detects_duplicate_slots(tmp_path):
    training, validation = snapshot("fit", "reuse"), snapshot("check", "reuse")
    round_ = prepare(tmp_path, "round", training, validation)
    proposal = round_.fit(training, validation)
    repeated = evidence(round_, proposal)
    repeated["pairs"][-1] = repeated["pairs"][0]
    with pytest.raises(LearningRoundError, match="reused or unplanned"):
        round_.evaluate(repeated, expected_sha256=fingerprint(repeated))
    assert round_.status()["state"] == "proposal"


def test_no_change_and_a_different_scorer_cannot_produce_an_approved_improvement(tmp_path):
    training = snapshot("fit", "outside-eligible")
    validation = snapshot("check", "outside-eligible")
    round_ = prepare(tmp_path, "round", training, validation)
    proposal = round_.fit(training, validation)
    assert proposal["selection"]["selected"] == "incumbent"
    observed = evidence(round_, proposal)
    wrong_scorer = {**observed, "scorer_sha256": fingerprint("different scorer")}
    with pytest.raises(LearningRoundError, match="frozen proposal or scorer"):
        round_.evaluate(wrong_scorer, expected_sha256=fingerprint(wrong_scorer))
    result = round_.evaluate(observed, expected_sha256=fingerprint(observed))
    assert result["acceptance"]["verdict"] == "accepted"
    assert result["reviewable_improvement"] is False
    with pytest.raises(LearningRoundError, match="verified held-out improvement"):
        round_.review(approved=True, reviewer_ref="review")
