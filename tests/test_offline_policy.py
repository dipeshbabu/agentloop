from __future__ import annotations

import copy

import pytest

from agentloop.offline_policy import (
    FIXTURE_SCHEMA,
    LOG_SCHEMA,
    OfflinePolicyError,
    evaluate_logged_policy,
    freeze_offline_policy,
    freeze_offline_protocol,
    replay_fixture_policy,
)


def protocol_and_policy(*, minimum_ess=2, clips=(2, 5)):
    protocol = freeze_offline_protocol(
        project="example",
        splits={
            "fit": {"dev": ["fit-case"]},
            "validation": {},
            "evaluation": {"test": list("abcd")},
        },
        metric="gain_ms",
        scorer_sha256="0" * 64,
        minimum_ess=minimum_ess,
        weight_clips=clips,
    )
    policy = freeze_offline_policy(
        protocol, policy_id="candidate-policy", decisions=dict.fromkeys("abcd", "candidate")
    )
    return protocol, policy


def fixture(protocol):
    return {
        "schema": FIXTURE_SCHEMA,
        "protocol_hash": protocol["protocol_hash"],
        "rows": [
            {
                "case_id": case,
                "group_id": "test",
                "eligible_actions": ["candidate", "incumbent"],
                "outcomes": {"candidate": value, "incumbent": 0},
            }
            for case, value in zip("abcd", (2, 1, 3, 4), strict=True)
        ],
    }


def logged(protocol):
    return {
        "schema": LOG_SCHEMA,
        "protocol_hash": protocol["protocol_hash"],
        "rows": [
            {
                "case_id": case,
                "group_id": "test",
                "eligible_actions": ["candidate", "incumbent"],
                "selected_action": "candidate" if case in "ab" else "incumbent",
                "propensities": {"candidate": 0.25, "incumbent": 0.75},
                "outcome_status": "completed",
                "observed_value": value,
            }
            for case, value in zip("abcd", (2, 1, 0, 0), strict=True)
        ],
    }


def test_fixture_replays_exact_frozen_population_and_requires_complete_outcomes():
    protocol, policy = protocol_and_policy()
    evidence = fixture(protocol)
    result = replay_fixture_policy(protocol, policy, evidence)
    assert result["estimate"] == 2.5 and result["planned_cases"] == 4
    assert result["promotion_evidence"] is False
    evidence["rows"][0]["outcomes"]["incumbent"] = None
    result = replay_fixture_policy(protocol, policy, evidence)
    assert result["status"] == "unsupported" and result["estimate"] is None
    assert result["incomplete_cases"] == ["a"]


def test_known_biased_log_uses_inverse_propensities_and_reports_clipping():
    protocol, policy = protocol_and_policy()
    evidence = logged(protocol)
    result = evaluate_logged_policy(protocol, policy, evidence)
    assert result["status"] == "estimated"
    assert result["estimate"] == 3  # (4 * 2 + 4 * 1) / 4
    assert result["matched_cases"] == 2 and result["effective_sample_size"] == 2
    assert result["promotion_evidence"] is False
    assert result["clipping_sensitivity"] == [
        {"weight_limit": 2.0, "estimate": 1.5, "effective_sample_size": 2.0},
        {"weight_limit": 5.0, "estimate": 3.0, "effective_sample_size": 2.0},
    ]


def test_deterministic_incumbent_abstains_on_untried_actions():
    protocol, policy = protocol_and_policy()
    evidence = logged(protocol)
    for row in evidence["rows"]:
        row.update(selected_action="incumbent", propensities={"candidate": 0, "incumbent": 1})
    result = evaluate_logged_policy(protocol, policy, evidence)
    assert result["status"] == "unsupported" and result["estimate"] is None
    assert result["unsupported_cases"] == dict.fromkeys("abcd", "no_overlap")
    assert result["matched_cases"] == 0


def test_missing_propensity_and_censored_feedback_stay_visible():
    protocol, policy = protocol_and_policy()
    evidence = logged(protocol)
    evidence["rows"][0]["propensities"] = None
    evidence["rows"][1].update(outcome_status="cancelled", observed_value=None)
    result = evaluate_logged_policy(protocol, policy, evidence)
    assert result["status"] == "unsupported" and result["estimate"] is None
    assert result["unsupported_cases"] == {
        "a": "unknown_propensities",
        "b": "missing_matched_outcome",
    }
    assert result["planned_cases"] == 4 and result["censored_cases"] == 1


def test_extreme_weight_abstains_on_low_effective_sample_size():
    protocol, policy = protocol_and_policy()
    evidence = logged(protocol)
    evidence["rows"][0]["propensities"] = {"candidate": 1e-12, "incumbent": 1 - 1e-12}
    result = evaluate_logged_policy(protocol, policy, evidence)
    assert result["status"] == "unsupported" and result["estimate"] is None
    assert "insufficient_effective_sample_size" in result["reasons"]
    assert result["effective_sample_size"] == pytest.approx(1)
    assert result["clipping_sensitivity"][0]["estimate"] == pytest.approx(1.5)


def test_subnormal_propensity_abstains_without_infinite_output():
    protocol, policy = protocol_and_policy()
    evidence = logged(protocol)
    evidence["rows"][0]["propensities"] = {"candidate": 5e-324, "incumbent": 1}
    result = evaluate_logged_policy(protocol, policy, evidence)
    assert result["estimate"] is None
    assert result["unsupported_cases"] == {"a": "nonfinite_weight"}


def test_positive_support_without_matches_cannot_estimate_policy_value():
    protocol, policy = protocol_and_policy()
    evidence = logged(protocol)
    for row in evidence["rows"]:
        row["selected_action"] = "incumbent"
    result = evaluate_logged_policy(protocol, policy, evidence)
    assert result["estimate"] is None and result["matched_cases"] == 0
    assert "insufficient_effective_sample_size" in result["reasons"]


@pytest.mark.parametrize(
    "mutation", ["case", "group", "propensity", "sampled-zero", "project", "policy"]
)
def test_rejects_incompatible_artifacts(mutation):
    protocol, policy = protocol_and_policy()
    evidence = logged(protocol)
    if mutation == "case":
        evidence["rows"].pop()
    elif mutation == "group":
        evidence["rows"][0]["group_id"] = "dev"
    elif mutation == "propensity":
        evidence["rows"][0]["propensities"]["candidate"] = 0.8
    elif mutation == "sampled-zero":
        evidence["rows"][0]["propensities"] = {"candidate": 0, "incumbent": 1}
    elif mutation == "project":
        protocol["project"] = "other"
    elif mutation == "policy":
        policy["decisions"]["a"] = "incumbent"
    with pytest.raises(OfflinePolicyError):
        evaluate_logged_policy(protocol, policy, evidence)


def test_freeze_detects_task_group_and_case_leakage():
    protocol, _ = protocol_and_policy()
    for group, cases in (("dev", ["new"]), ("fresh", ["fit-case"])):
        incomplete = copy.deepcopy(protocol["splits"])
        incomplete["evaluation"][group] = cases
        with pytest.raises(OfflinePolicyError, match="more than one"):
            freeze_offline_protocol(
                project="example", splits=incomplete, metric="gain_ms", scorer_sha256="0" * 64
            )
