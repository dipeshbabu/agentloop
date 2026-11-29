"""Statistical and absolute quality gates for held-out decisions (issue #435)."""

from __future__ import annotations

import random

import pytest

from agentloop.acceptance import AcceptanceContract, AcceptanceError, evaluate_acceptance
from agentloop.optimization_search import (
    Intervention,
    Objective,
    SearchBudget,
    SearchSpec,
    run_search,
)

HELD_OUT = [f"h{i}" for i in range(8)]


def workload(
    gain_pct,
    *,
    noise_pct=1.0,
    quality=(0.9, 0.9),
    slow_cases=(),
    slow_factor=1.0,
    cost=(0.10, 0.10),
    checks=None,
    seed=0,
):
    """An evaluate callback with a known true effect.

    Each case has its own baseline runtime. The ``fast`` intervention cuts it
    by ``gain_pct``; every run gets independent noise of up to ``noise_pct``.
    ``slow_cases`` run ``slow_factor`` times slower with the intervention.
    """
    rng = random.Random(seed)  # nosec B311 - synthetic noise

    def evaluate(combo, case):
        index = int(case[1:]) if case[1:].isdigit() else 0
        runtime = 1000.0 + 150.0 * index
        candidate = "fast" in combo
        if candidate:
            runtime *= 1 - gain_pct / 100
            if case in slow_cases:
                runtime *= slow_factor
        runtime *= 1 + rng.uniform(-noise_pct, noise_pct) / 100
        result = {
            "quality": quality[1] if candidate else quality[0],
            "runtime_ms": runtime,
            "cost_usd": cost[1] if candidate else cost[0],
        }
        if checks is not None:
            result["checks"] = checks if candidate else {name: True for name in checks}
        return result

    return evaluate


def spec(contract, **overrides):
    values = {
        "interventions": [Intervention("fast")],
        "tuning_cases": ["t1", "t2", "t3"],
        "held_out_cases": HELD_OUT,
        "objectives": [Objective("runtime_ms", "min"), Objective("cost_usd", "min")],
        "budget": SearchBudget(max_attempts=1000),
        "acceptance": contract,
        "seed": 5,
    }
    values.update(overrides)
    return SearchSpec(**values)


def contract(**overrides):
    values = {"min_improvement_pct": 5.0, "min_quality": 0.8, "repetitions": 3, "min_tasks": 5}
    values.update(overrides)
    return AcceptanceContract(**values)


def decide(evaluate, **contract_overrides):
    report = run_search(spec(contract(**contract_overrides)), evaluate)
    return report, report["decision"], report["held_out"]["acceptance"]


# The control that must pass -------------------------------------------------------------


def test_a_real_improvement_with_adequate_paired_evidence_is_recommended():
    report, decision, acceptance = decide(workload(20.0, noise_pct=2.0))
    assert decision["status"] == "recommend_for_review" and decision["recommendation"] == ["fast"]
    assert decision["policy"] == "acceptance_contract"
    assert acceptance["verdict"] == "accepted"
    interval = acceptance["effect"]["interval"]
    assert interval["task_count"] == len(HELD_OUT) and interval["lower"] >= 5.0
    assert acceptance["pairs"] == len(HELD_OUT) * 3


# Controls that must not pass ----------------------------------------------------------------


def test_a_no_op_negative_control_is_rejected():
    # Tuning noise can make a no-op look faster; held-out pairs must not.
    evaluate = workload(0.0, noise_pct=3.0, seed=11)
    report = run_search(spec(contract()), evaluate)
    decision = report["decision"]
    assert decision["status"] in {"no_improvement", "rejected"}
    if decision["status"] == "rejected":
        assert report["held_out"]["acceptance"]["effect"]["status"] == "below_threshold"


def test_a_positive_mean_below_the_practical_threshold_is_rejected():
    _, decision, acceptance = decide(workload(2.0, noise_pct=0.5))
    assert acceptance["effect"]["case_summary"]["mean"] > 0  # positive, but too small
    assert decision["status"] == "rejected"
    assert "below the required 5%" in decision["reason"]


def test_an_interval_that_overlaps_no_practical_benefit_is_indeterminate():
    # A real 6% effect drowned in ±25% noise: neither proven nor ruled out.
    _, decision, acceptance = decide(workload(6.0, noise_pct=25.0, seed=3), repetitions=2)
    assert acceptance["effect"]["status"] == "straddles_threshold"
    assert decision["status"] == "indeterminate"
    assert decision["recommendation"] is None


def test_a_wrong_candidate_is_not_excused_by_an_equally_wrong_baseline():
    _, decision, acceptance = decide(workload(30.0, quality=(0.0, 0.0)))
    assert decision["status"] == "rejected"
    assert "below the required 0.8" in decision["reason"]
    assert acceptance["baseline_runs_below_quality_floor"] == len(HELD_OUT) * 3


def test_a_tail_latency_regression_is_rejected():
    # Most cases get faster, so the mean improves; one case gets much slower.
    evaluate = workload(25.0, noise_pct=1.0, slow_cases=("h7",), slow_factor=3.0)
    _, decision, acceptance = decide(evaluate, max_tail_regression_pct=10.0, tail_quantile=0.9)
    assert acceptance["tail"]["regression_pct"] > 10.0
    assert decision["status"] == "rejected" and "p90 regressed" in " ".join(
        acceptance["rejected_because"]
    )


def test_missing_costs_are_indeterminate_not_zero():
    evaluate = workload(20.0, cost=(0.10, None))
    _, decision, acceptance = decide(evaluate, secondary_limits={"cost_usd": 0.0})
    assert decision["status"] == "indeterminate"
    assert any("cost_usd is missing" in reason for reason in acceptance["indeterminate_because"])
    assert acceptance["secondary_limits"]["cost_usd"]["complete"] is False


def test_a_secondary_regression_beyond_its_limit_is_rejected():
    _, decision, _ = decide(workload(20.0, cost=(0.10, 0.12)), secondary_limits={"cost_usd": 5.0})
    assert decision["status"] == "rejected" and "cost_usd regressed 20.00%" in decision["reason"]


def test_a_quality_drop_beyond_the_allowed_drop_is_rejected():
    # Fine on the tuning cases (so it is selected), worse on held-out ones.
    inner = workload(20.0, quality=(0.95, 0.95))

    def evaluate(combo, case):
        result = inner(combo, case)
        if "fast" in combo and case.startswith("h"):
            result["quality"] = 0.85
        return result

    _, decision, _ = decide(evaluate)
    assert decision["status"] == "rejected" and "below the paired baseline" in decision["reason"]
    # A drop within the allowed amount passes the quality gate.
    _, allowed, _ = decide(evaluate, max_quality_drop=0.1)
    assert allowed["status"] == "recommend_for_review"


def test_failed_or_unreported_side_effect_checks_block_acceptance():
    _, failed, _ = decide(
        workload(20.0, checks={"no_files_written": False}), required_checks=("no_files_written",)
    )
    assert failed["status"] == "rejected" and "no_files_written" in failed["reason"]
    _, unreported, _ = decide(workload(20.0), required_checks=("no_files_written",))
    assert unreported["status"] == "indeterminate"


def test_a_candidate_that_fails_to_complete_is_rejected():
    inner = workload(20.0)
    calls = {"n": 0}

    def evaluate(combo, case):
        if "fast" in combo and case == "h3":
            calls["n"] += 1
            raise RuntimeError("crashed")
        return inner(combo, case)

    _, decision, _ = decide(evaluate)
    assert decision["status"] == "rejected" and "did not complete" in decision["reason"]


# Evidence structure ----------------------------------------------------------------------


def test_repetitions_are_not_counted_as_independent_tasks():
    # Two cases, twenty repetitions each: 40 pairs, but only two tasks.
    report = run_search(spec(contract(repetitions=20), held_out_cases=["h0", "h1"]), workload(20.0))
    acceptance = report["held_out"]["acceptance"]
    assert acceptance["pairs"] == 40
    assert acceptance["effect"]["interval"]["task_count"] == 2
    assert report["decision"]["status"] == "indeterminate"
    assert "the contract needs 5" in report["decision"]["reason"]


def test_held_out_pairs_are_counterbalanced_and_planned():
    report = run_search(spec(contract(repetitions=2)), workload(20.0))
    held = [a for a in report["attempts"] if a["phase"] == "held_out"]
    assert len(held) == report["planned_attempts"]["held_out"] == 2 * len(HELD_OUT) * 2
    for case in HELD_OUT:
        orders = {a["order"] for a in held if a["case"] == case}
        assert orders == {"baseline_first", "candidate_first"}
    first = [a for a in held if a["case"] == "h0" and a["repetition"] == 0]
    assert [a["side"] for a in first] == ["baseline", "candidate"]


def test_the_contract_is_frozen_into_the_specification_and_digest():
    report = run_search(spec(contract()), workload(20.0))
    frozen = report["specification"]["acceptance"]
    assert frozen["min_improvement_pct"] == 5.0 and frozen["schema"] == "agentloop.acceptance/v1"
    other = run_search(spec(contract(min_improvement_pct=6.0)), workload(20.0))
    assert other["report_sha256"] != report["report_sha256"]


def test_without_a_contract_the_legacy_policy_is_labelled():
    report = run_search(spec(None), workload(1.0, noise_pct=0.0))
    decision = report["decision"]
    assert decision["policy"] == "legacy_positive_mean_gain"
    assert decision["status"] == "recommend_for_review"  # unchanged behaviour, now labelled
    assert "no practical threshold" in decision["reason"]


def test_evaluate_acceptance_needs_every_planned_pair():
    pairs = [
        {"case": f"c{i}", "repetition": 0,
         "baseline": {"status": "ok", "metrics": {"quality": 1, "runtime_ms": 100}},
         "candidate": {"status": "failed"}}
        for i in range(6)
    ]  # fmt: skip
    result = evaluate_acceptance(contract(), pairs, primary="runtime_ms")
    assert result["verdict"] == "rejected" and result["pairs"] == 6
    assert result["effect"]["planned_cases"] == 6


@pytest.mark.parametrize(
    "overrides",
    [
        {"min_improvement_pct": -1},
        {"min_improvement_pct": 100},
        {"min_quality": float("nan")},
        {"max_quality_drop": 2},
        {"required_checks": "one"},
        {"required_checks": ("a", "a")},
        {"repetitions": 0},
        {"min_tasks": 1},
        {"secondary_limits": {"cost_usd": -1}},
        {"tail_quantile": 0.2},
        {"max_tail_regression_pct": -5},
        {"confidence": 1.0},
        {"bootstrap_samples": 10},
        {"seed": 1.5},
    ],
)
def test_invalid_contracts_are_refused(overrides):
    with pytest.raises(AcceptanceError):
        contract(**overrides)
