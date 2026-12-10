import json

import pytest

from agentloop.intervention_selector import (
    CALIBRATED,
    STATIC,
    CalibratedEstimate,
    SelectionError,
    SelectorPolicy,
    replay_selection,
    select_intervention,
)
from agentloop.optimization_search import Intervention

KEY = "project.cohort.scorer.runtime.r3"


def _estimate(lower=2, upper=5, *, probability=0.7, cases=10, failures=0, key=KEY):
    return CalibratedEstimate(key, cases, failures, probability, (lower, upper))


def _decision(*names, estimates=None, policy=CALIBRATED, budget=1):
    return select_intervention(
        [Intervention(name) for name in names],
        remaining_attempts=budget,
        estimates=estimates,
        policy=policy,
        calibration_key=KEY,
    )


def test_calibrated_rule_orders_conservative_value_probability_then_host_order():
    receipt = _decision(
        "host-first",
        "other-tie",
        "best-probability",
        "low-lower-bound",
        "unseen",
        estimates={
            "other-tie": _estimate(),
            "host-first": _estimate(),
            "best-probability": _estimate(probability=0.8),
            "low-lower-bound": _estimate(1, 100, probability=0.9),
        },
    )
    assert receipt["selected"] == "best-probability"
    assert receipt["ordering"] == ["best-probability", "host-first", "other-tie", "low-lower-bound"]
    assert receipt["applied_policy"] == {"policy_id": "calibrated_net_value", "version": 1}
    assert receipt["actions"][2]["score"] == 2
    assert receipt["actions"][2]["estimate"]["net_value_interval"] == [2, 5]
    assert receipt["actions"][-1]["evidence_status"] == "unseen"
    assert [row["decision_probability"] for row in receipt["actions"]] == [0, 0, 1, 0, 0]
    assert receipt["seed"] is None
    assert replay_selection(json.loads(json.dumps(receipt))) == receipt


def test_cold_sparse_stale_and_missing_estimates_use_static_fallback():
    receipts = _decision(
        "unknown-quality",
        "cold",
        "sparse",
        "stale",
        "missing-metrics",
        estimates={
            "unknown-quality": _estimate(failures=None),
            "sparse": _estimate(100, 200, cases=4),
            "stale": _estimate(1000, 2000, key="prior-revision"),
            "missing-metrics": CalibratedEstimate(KEY, 10, 0, None, None),
        },
    )
    assert receipts["applied_policy"] == {"policy_id": "static", "version": 1}
    assert receipts["reason"] == "insufficient_calibration"
    assert receipts["selected"] == "unknown-quality"
    assert [row["evidence_status"] for row in receipts["actions"]] == [
        "unsupported_estimate",
        "unseen",
        "sparse",
        "stale_calibration",
        "unsupported_estimate",
    ]
    assert all(row["score"] is None for row in receipts["actions"])


def test_stale_policy_falls_back_without_using_unsupported_rule_or_harming_quality():
    stale = SelectorPolicy(CALIBRATED.policy_id, 99)
    receipt = _decision(
        "harmful",
        "first",
        "higher-score",
        policy=stale,
        estimates={
            "harmful": _estimate(100, 200, failures=1),
            "first": _estimate(),
            "higher-score": _estimate(20, 50),
        },
    )
    assert receipt["requested_policy"]["version"] == 99
    assert receipt["applied_policy"]["policy_id"] == "static"
    assert receipt["reason"] == "unsupported_policy"
    assert receipt["ordering"] == ["first", "higher-score"]
    assert receipt["actions"][0]["evidence_status"] == "adverse_history"


def test_known_no_op_harm_or_uncertainty_never_becomes_a_calibrated_choice():
    estimates = {
        "harm": _estimate(100, 1000, cases=2, failures=1),
        "no-op": _estimate(0, 0),
        "crosses-zero": _estimate(-1, 9),
        "no-verification": _estimate(2, 4, probability=0),
    }
    receipt = _decision(*estimates, estimates=estimates)
    assert receipt["ordering"] == []
    assert receipt["reason"] == "no_supported_gain"
    assert [row["evidence_status"] for row in receipt["actions"]] == [
        "adverse_history",
        "nonpositive_value",
        "uncertain_value",
        "nonpositive_value",
    ]
    assert all(row["decision_probability"] is None for row in receipt["actions"])
    receipt = _decision(*estimates, "unseen", estimates=estimates)
    assert receipt["ordering"] == ["unseen"]
    assert _decision("harm", estimates={"harm": estimates["harm"]})["reason"] == "adverse_history"


@pytest.mark.parametrize("policy", [STATIC, CALIBRATED])
def test_policy_cannot_spend_extra_budget_or_expand_the_action_set(policy):
    estimates = {"harm": _estimate(failures=1), "eligible": _estimate()}
    stopped = _decision(*estimates, policy=policy, estimates=estimates, budget=0)
    assert stopped["selected"] is None
    assert stopped["reason"] == "budget_exhausted"
    allowed = _decision(*estimates, policy=policy, estimates=estimates, budget=1)
    assert allowed["selected"] == "eligible"
    assert allowed["ordering"] == ["eligible"]
    assert _decision(policy=policy)["reason"] == "no_eligible_actions"
    with pytest.raises(SelectionError, match="eligible action names"):
        _decision("eligible", policy=policy, estimates={"excluded": _estimate()})


def test_static_honors_the_explicit_host_order_including_an_approved_no_op_control():
    receipt = _decision(
        "no-op",
        "positive",
        policy=STATIC,
        estimates={"no-op": _estimate(0, 0), "positive": _estimate()},
    )
    assert receipt["ordering"] == ["no-op", "positive"]
    assert receipt["selected"] == "no-op"
    assert receipt["reason"] == "host_order"


@pytest.mark.parametrize(
    "options", [{"lower": float("nan")}, {"upper": -1}, {"probability": True}, {"failures": 11}]
)
def test_malformed_evidence_is_rejected(options):
    with pytest.raises(SelectionError):
        _estimate(**options)


def test_replay_detects_a_changed_decision_and_rejects_an_unknown_schema():
    receipt = _decision("one", "two")
    with pytest.raises(SelectionError, match="does not match"):
        replay_selection({**receipt, "selected": "two"})
    with pytest.raises(SelectionError, match="schema"):
        replay_selection({**receipt, "schema": "future"})
    receipt["actions"][0]["decision_probability"] = True
    with pytest.raises(SelectionError, match="does not match"):
        replay_selection(receipt)
