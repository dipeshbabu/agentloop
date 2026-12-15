from dataclasses import asdict, replace

import pytest

from agentloop import resource_effects, resource_profile
from agentloop.contention import (
    ContentionScenario,
    OperationDemand,
    Parameter,
    Pool,
    RateLimit,
    estimate_contention,
)
from agentloop.execution_ir import build_execution_ir
from tests.test_plan_passes import declared, tools_trace


def parameter(value, source="fixture"):
    return Parameter(value, "declared", source)


def scenario(name, duration=10, concurrency=1, capacity=2, *, rate=None, regime="warm", **options):
    return ContentionScenario(
        name,
        regime,
        parameter(concurrency),
        {"shared": Pool("gpu", parameter(capacity), rate)},
        {f"c{index}": parameter(duration) for index in range(3)},
        **options,
    )


def demands(**changes):
    return {
        f"c{index}": changes.get(f"c{index}", OperationDemand({"shared": 1})) for index in range(3)
    }


def test_known_queue_release_and_pool_contention_match_analytic_results():
    trace = tools_trace()
    result = estimate_contention(
        trace,
        parent="agent",
        demands=demands(),
        baseline=scenario("serial"),
        candidates=[
            scenario("pool-cap", concurrency=3),
            scenario("one-shared-slot", concurrency=3, capacity=1),
            scenario(
                "provider-rate",
                concurrency=3,
                capacity=3,
                rate=RateLimit(parameter(1), parameter(20)),
            ),
        ],  # fmt: skip
    )
    assert result["status"] == "available", result
    assert result["basis"] == "simulated"
    assert result["requires_empirical_acceptance"]
    assert result["baseline"]["elapsed_ms"] == 30
    by_name = {row["scenario"]: row for row in result["scenarios"]}
    assert by_name["pool-cap"]["elapsed_ms"] == 20
    assert by_name["pool-cap"]["peak_slots_by_pool"] == {"shared": 2}
    assert by_name["one-shared-slot"]["elapsed_ms"] == 30
    assert by_name["one-shared-slot"]["operations"]["c2"]["queue_ms"] == 20
    assert by_name["provider-rate"]["elapsed_ms"] == 50
    assert by_name["provider-rate"]["operations"]["c2"]["admitted_ms"] == 40
    assert by_name["provider-rate"]["blocked_decisions"]["rate:shared"] > 0
    assert result["scenario_gain_range_ms"] == [-20, 10]
    assert by_name["provider-rate"]["legacy_unconstrained"]["gain_ms"] > 0


def test_separate_service_regimes_dependencies_and_admission_costs():
    trace = tools_trace(declared(), declared(), declared(deps=["c0"]))
    delayed = OperationDemand({"shared": 1}, release_ms=parameter(20))
    result = estimate_contention(
        build_execution_ir(trace),
        parent="agent",
        demands=demands(c0=delayed),
        baseline=scenario("serial"),
        candidates=[
            scenario("warm", concurrency=3),
            scenario("cold", duration=15, concurrency=3, regime="cold", dispatch_ms=parameter(2)),
        ],
    )
    warm, cold = result["scenarios"]
    assert warm["operations"]["c1"]["admitted_ms"] == 0
    assert warm["operations"]["c0"]["admitted_ms"] == 20
    assert warm["operations"]["c2"]["ready_ms"] == 30
    assert cold["operations"]["c2"]["ready_ms"] == 37
    assert cold["elapsed_ms"] == 54
    assert cold["regime"] == "cold"
    assert cold["legacy_unconstrained"]["critical_path_ms"] == 2000
    assert (
        result["receipt_sha256"]
        == estimate_contention(
            trace,
            parent="agent",
            demands=demands(c0=delayed),
            baseline=scenario("serial"),
            candidates=[
                scenario("warm", concurrency=3),
                scenario(
                    "cold", duration=15, concurrency=3, regime="cold", dispatch_ms=parameter(2)
                ),
            ],
        )["receipt_sha256"]
    )


def test_unknown_and_impossible_conditions_stay_in_the_receipt():
    unknown = Parameter(None, "unknown", "capacity-not-reported")
    missing = replace(scenario("missing-pool"), pools={"shared": Pool("gpu", unknown)})
    short = scenario("bad-batch", max_batch_items=parameter(1))
    known = scenario("known", duration=0, concurrency=3, max_batch_items=parameter(2))
    result = estimate_contention(
        tools_trace(),
        parent="agent",
        demands=demands(c0=OperationDemand({"shared": 1}, batch_items=2)),
        baseline=scenario("serial", max_batch_items=parameter(2)),
        candidates=[missing, short, known],
    )
    assert result["status"] == "partial"
    missing_result, short_result, known_result = result["scenarios"]
    assert "unknown" in missing_result["reason"]
    assert "batch" in short_result["reason"]
    assert known_result["elapsed_ms"] == 0
    assert (
        result["parameters"]["candidates"][0]["pools"]["shared"]["slots"]["provenance"] == "unknown"
    )
    refusal = estimate_contention(
        tools_trace(declared(deps=None), declared(), declared()),
        parent="agent", demands=demands(), baseline=scenario("serial"), candidates=[known],
    )  # fmt: skip
    assert refusal["status"] == "abstained"
    assert "dependencies are not declared" in refusal["reason"]
    with pytest.raises(ValueError, match="finite"):
        Parameter(float("nan"), "declared", "bad")


def test_native_trace_telemetry_binding_and_effect_guard():
    trace = tools_trace()
    profile_scope = resource_profile.ProfileScope("agent", "team")
    trace.metadata[resource_profile.SCOPE_KEY] = asdict(profile_scope)
    effect_scope = resource_effects.ResourceScope("agent", "team", "request", "reader")
    trace.metadata[resource_effects.SCOPE_KEY] = asdict(effect_scope)
    worker = resource_profile.Worker(profile_scope, "host", "worker", "clock")
    profile = resource_profile.build_resource_profile(
        profile_scope, samples=[], spans=[
            resource_profile.SpanWindow(resource_profile.SpanRef(trace.run_id, "c0"), worker, 1, 3)
        ],
    )  # fmt: skip
    kwargs = {"parent": "agent", "demands": demands(), "baseline": scenario("serial"),
              "candidates": [scenario("limited", concurrency=2)], "telemetry": profile}  # fmt: skip
    result = estimate_contention(trace, **kwargs)
    assert result["status"] == "available"
    assert result["telemetry_sha256"] == profile["profile_sha256"]
    receipt = resource_effects.build_resource_contract(
        trace,
        effect_scope,
        resources={},
        declarations={},
        observations={},
    )
    blocked = estimate_contention(
        trace, effect_guard=resource_effects.ResourceGuard(receipt, effect_scope), **kwargs
    )
    assert blocked["status"] == "abstained"
    assert "resource effects block scheduling" in blocked["reason"]
    profile["coverage"]["aggregate"] = 10
    assert "hash differs" in estimate_contention(trace, **kwargs)["reason"]
