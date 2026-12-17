"""Scheduling and retry candidates bound to host-declared adapters (issue #439)."""

from __future__ import annotations

import json

import pytest

from agentloop.events import AgentEvent
from agentloop.execution_ir import EFFECTS_KEY
from agentloop.tracer import AgentTrace
from agentloop.transformations import default_registry, propose

SETTINGS = {"tools": {"max_concurrency": 1}, "guard": None}

SCHEDULE = {
    "adapter": "agentloop.tool_scheduling.ToolScheduler",
    "tools": ["weather", "news", "traffic"],
    "switch": {"file": "agent.json", "pointer": "/tools/max_concurrency", "from": 1, "to": 3},
    "on_error": "stop",
    "result_order": "serial",
    "rate_limit": {"max_concurrent_calls": 4},
}
SHADOW = {
    "adapter": "agentloop.loop_guards.loop_guard_policy",
    "mode": "shadow",
    "switch": {"file": "agent.json", "pointer": "/guard", "from": None},
    "completed": True,
}


@pytest.fixture
def repo(tmp_path):
    (tmp_path / "agent.json").write_text(json.dumps(SETTINGS, indent=2) + "\n", encoding="utf-8")
    return tmp_path


def run(pass_id, request, repo, trace):
    return propose(default_registry(), pass_id, request, repo=repo, trace=trace)


def reasons(candidate):
    assert candidate["status"] == "abstained", candidate.get("diff")
    return " ".join(candidate["reasons"])


# Traces ---------------------------------------------------------------------------------


def event(event_id, name, start, end, *, kind="tool_call", parent="agent", status="ok",
          metadata=None):  # fmt: skip
    return AgentEvent(
        event_id=event_id, run_id="run", event_type=kind, name=name,
        started_at=f"2026-01-01T00:00:{start:06.3f}+00:00",
        ended_at=f"2026-01-01T00:00:{end:06.3f}+00:00",
        duration_ms=round((end - start) * 1000, 3), parent_id=parent, status=status,
        metadata=metadata or {},
    )  # fmt: skip


def declared(deps=(), effect="read", reads=("x",), writes=None, idempotent=None):
    effects: dict = {"effect": effect, "reads": list(reads)}
    if writes is not None:
        effects["writes"] = list(writes)
    if idempotent is not None:
        effects["idempotent"] = idempotent
    metadata: dict = {EFFECTS_KEY: effects}
    if deps is not None:
        metadata["depends_on"] = list(deps)
    return metadata


def tools_trace(*specs, statuses=None):
    """One agent span with three sibling tool calls, run one after another."""
    trace = AgentTrace(name="t", run_id="run")
    trace.add_event(event("agent", "agent", 0, 10, kind="model_call", parent=None))
    names = ["weather", "news", "traffic"]
    for index, metadata in enumerate(specs or [declared(reads=[n]) for n in names]):
        status = (statuses or {}).get(names[index], "ok")
        trace.add_event(
            event(f"c{index}", names[index], 1 + index, 2 + index, status=status,
                  metadata=metadata)
        )  # fmt: skip
    trace.elapsed_ms = 10_000.0
    return trace


# schedule.concurrent_tools ------------------------------------------------------------


def test_declared_independent_reads_get_a_bounded_concurrency_switch(repo):
    candidate = run("schedule.concurrent_tools", SCHEDULE, repo, tools_trace())
    assert candidate["status"] == "proposed", candidate["reasons"]
    assert '-    "max_concurrency": 1' in candidate["diff"]
    assert '+    "max_concurrency": 3' in candidate["diff"]
    evidence = candidate["evidence"]
    assert evidence["predicted_savings"] == {
        "basis": "simulated", "observed_ms": 3000.0, "predicted_ms": 1000.0, "gain_ms": 2000.0,
        "gain_pct_of_run": 20.0,
    }  # fmt: skip
    assert evidence["groups"][0]["serial_order"] == ["c0", "c1", "c2"]
    assert "results are returned in serial order" in evidence["preserved"]
    assert evidence["measured"] is None
    assert json.loads((repo / "agent.json").read_text(encoding="utf-8")) == SETTINGS


def test_shared_state_is_serialized_and_leaves_less_to_overlap(repo):
    shared = tools_trace(
        declared(reads=["cart"]),
        declared(effect="write", reads=[], writes=["cart"], idempotent=True),
        declared(reads=["prices"]),
    )
    candidate = run("schedule.concurrent_tools", SCHEDULE, repo, shared)
    assert candidate["status"] == "proposed", candidate["reasons"]
    group = candidate["evidence"]["groups"][0]
    assert group["resource_conflicts"]  # the write to cart waits for the read
    assert group["predicted_ms"] == 2000.0


def test_unordered_writes_to_the_same_state_are_refused(repo):
    writes = [declared(effect="write", reads=[], writes=["ledger"], idempotent=True)] * 3
    assert "conflicting writes to 'ledger' with no declared order" in reasons(
        run("schedule.concurrent_tools", SCHEDULE, repo, tools_trace(*writes))
    )


def test_resource_guard_blocks_aliases_hidden_from_native_scheduler(repo):
    from dataclasses import asdict

    from agentloop.resource_effects import (
        SCOPE_KEY,
        EffectDeclaration,
        EffectObservation,
        ResourceGuard,
        ResourceRef,
        ResourceScope,
        build_resource_contract,
    )

    trace = tools_trace(
        declared(reads=["first"]),
        declared(effect="write", reads=[], writes=["second"], idempotent=True),
        declared(reads=["third"]),
    )
    scope = ResourceScope("tools", "team", "request-1", "role")
    trace.metadata[SCOPE_KEY] = asdict(scope)
    declared_effects = {
        "agent": EffectDeclaration(external=False, idempotent=True),
        "c0": EffectDeclaration(reads=("first",), external=False, idempotent=True),
        "c1": EffectDeclaration(writes=("second",), external=False, idempotent=True),
        "c2": EffectDeclaration(reads=("third",), external=False, idempotent=True),
    }
    observations = {
        span: EffectObservation(
            effect.reads,
            effect.writes,
            external=False,
            complete=True,
            repeated_effect=False,
            versions={name: "v1" for name in effect.reads},
        )
        for span, effect in declared_effects.items()
    }
    for second_identity, verdict in (("first", "abstained"), ("second", "proposed")):
        resources = {
            name: ResourceRef("state", identity, "v1", "request")
            for name, identity in (
                ("first", "first"),
                ("second", second_identity),
                ("third", "third"),
            )
        }
        receipt = build_resource_contract(
            trace,
            scope,
            resources=resources,
            declarations=declared_effects,
            observations=observations,
        )
        guard = ResourceGuard(receipt, scope, {"first": "v1", "third": "v1"})
        candidate = propose(
            default_registry(), "schedule.concurrent_tools", SCHEDULE, repo=repo,
            trace=trace, effect_contract=guard,
        )  # fmt: skip
        assert candidate["status"] == verdict, candidate["reasons"]
        effects = candidate["evidence"]["resource_effects"]
        assert effects["affected_spans"] == ["c0", "c1", "c2"]
        if verdict == "abstained":
            assert "_after" not in candidate
            assert any("aliases another span's write" in reason for reason in candidate["reasons"])


def test_unknown_dependencies_and_effects_abstain(repo):
    unknown = tools_trace(declared(deps=None), declared(effect="external"), declared())
    text = reasons(run("schedule.concurrent_tools", SCHEDULE, repo, unknown))
    assert "dependencies are not declared" in text
    assert "cannot be scheduled concurrently" in text


@pytest.mark.parametrize(
    ("case", "expected", "witness"),
    [
        ("complete", "proved", None),
        ("order", "counterexample", "result_order"),
        ("write", "counterexample", "no_effects"),
        ("alias", "counterexample", "stable_snapshot"),
        ("partial", "unknown", None),
        ("nondeterministic", "unknown", None),
        ("limit", "unknown", None),
        ("timeout", "unknown", None),
        ("no_guard", "unknown", None),
    ],
)
def test_bounded_schedule_proof_preserves_counterexamples(
    repo, monkeypatch, case, expected, witness
):
    from dataclasses import asdict

    from agentloop import bounded_proofs
    from agentloop.resource_effects import (
        SCOPE_KEY,
        EffectDeclaration,
        EffectObservation,
        ResourceGuard,
        ResourceRef,
        ResourceScope,
        build_resource_contract,
    )

    scope = ResourceScope("project", "team", "req", "readonly")
    trace = tools_trace()
    trace.metadata[SCOPE_KEY] = asdict(scope)
    declared_effects = {span: EffectDeclaration(external=False, idempotent=True)
                        for span in ("agent", "c0", "c1", "c2")}  # fmt: skip
    observations = {span: EffectObservation(external=False, complete=True, repeated_effect=False)
                    for span in declared_effects}  # fmt: skip
    for index in range(3):
        span, name = f"c{index}", f"r{index}"
        declared_effects[span] = EffectDeclaration(reads=(name,), external=False, idempotent=True)
        observations[span] = EffectObservation(
            reads=(name,), external=False, complete=True, versions={name: "v1"},
            repeated_effect=False,
        )  # fmt: skip
    refs = {f"r{i}": ResourceRef("state", f"r{i}", "v1", "snapshot") for i in range(3)}
    if case == "write":
        observations["c1"] = EffectObservation(
            writes=("r1",), external=False, complete=True, repeated_effect=False
        )
    if case == "alias":
        declared_effects["agent"] = EffectDeclaration(
            writes=("r1",), external=False, idempotent=True
        )
        observations["agent"] = EffectObservation(
            writes=("r1",), external=False, complete=True, repeated_effect=False
        )
    if case == "partial":
        del observations["agent"]
    guard = ResourceGuard(
        build_resource_contract(
            trace, scope, resources=refs, declarations=declared_effects, observations=observations
        ),
        scope,
        {name: "v1" for name in refs},
    )
    snapshots = (
        {"c0": "sunny", "c1": "today", "c2": "clear"},
        {"c0": "rain", "c1": "tomorrow", "c2": "blocked"},
    )
    model = bounded_proofs.ScheduleModel(
        "fixture-v1", case != "nondeterministic", case == "order", snapshots
    )
    if case == "timeout":
        ticks = iter([0, 2])
        monkeypatch.setattr(bounded_proofs, "monotonic", lambda: next(ticks))
    proof = bounded_proofs.BoundedProof(model, max_steps=1 if case == "limit" else 100)
    candidate = propose(
        default_registry(), "schedule.concurrent_tools", SCHEDULE, repo=repo, trace=trace,
        effect_contract=None if case == "no_guard" else guard, bounded_proof=proof,
    )  # fmt: skip
    checked = candidate["evidence"]["bounded_proof"]
    assert checked["status"] == expected, checked
    assert checked["requires_independent_empirical_validation"] is True
    if witness:
        assert checked["counterexample"]["invariant"] == witness
    if case == "complete":
        assert checked["transitions_checked"] == 12
        assert checked["assumptions"]["cases"] == 2
        assert candidate["status"] == "proposed"
        assert candidate["evidence"]["measured"] is None
        original = propose(default_registry(), "schedule.concurrent_tools", SCHEDULE, repo=repo,
                           trace=trace)  # fmt: skip
        assert checked["candidate_sha256"] == original["receipt_sha256"]
        config = repo / "agent.json"
        config.write_text(config.read_text(encoding="utf-8") + "\n", encoding="utf-8")
        changed = propose(
            default_registry(), "schedule.concurrent_tools", SCHEDULE, repo=repo,
            trace=trace, effect_contract=guard, bounded_proof=proof,
        )["evidence"]["bounded_proof"]  # fmt: skip
        assert changed["receipt_sha256"] != checked["receipt_sha256"]
        assert changed["ir_sha256"] == checked["ir_sha256"]
    else:
        assert candidate["status"] == "abstained"
        assert "_after" not in candidate


def test_a_dependency_cycle_is_refused(repo):
    cycle = tools_trace(declared(deps=["c1"]), declared(deps=["c0"]), declared())
    assert "dependency cycle: c0 -> c1 -> c0" in reasons(
        run("schedule.concurrent_tools", SCHEDULE, repo, cycle)
    )


def test_partial_failures_and_timeouts_abstain(repo):
    failed = tools_trace(statuses={"news": "error"})
    assert "failed or timed out" in reasons(
        run("schedule.concurrent_tools", SCHEDULE, repo, failed)
    )


def test_a_write_not_declared_idempotent_abstains(repo):
    writes = tools_trace(
        declared(effect="write", reads=[], writes=["a"]),
        declared(reads=["b"]),
        declared(reads=["c"]),
    )
    assert "isn't declared idempotent" in reasons(
        run("schedule.concurrent_tools", SCHEDULE, repo, writes)
    )


@pytest.mark.parametrize(
    ("change", "fragment"),
    [
        ({"rate_limit": {"max_concurrent_calls": 2}}, "rate limit allows 2"),
        ({"rate_limit": None}, "declare rate_limit"),
        ({"result_order": "completion"}, "result_order: 'serial'"),
        ({"on_error": "ignore"}, "declare on_error"),
        ({"adapter": "asyncio.gather"}, "declare adapter"),
        ({"switch": {**SCHEDULE["switch"], "to": 1}}, "must raise an integer concurrency"),
        ({"tools": ["weather"]}, "undeclared tools"),
    ],
)
def test_schedule_declarations_are_required(repo, change, fragment):
    request = {k: v for k, v in {**SCHEDULE, **change}.items() if v is not None}
    assert fragment in reasons(run("schedule.concurrent_tools", request, repo, tools_trace()))


def test_timing_alone_never_implies_independence(repo):
    # The calls didn't overlap in the trace, but nothing declares them independent.
    bare = tools_trace({}, {}, {})
    text = reasons(run("schedule.concurrent_tools", SCHEDULE, repo, bare))
    assert "dependencies are not declared" in text and "effect is not declared" in text


def test_a_finding_that_recommends_something_else_abstains(repo):
    request = {
        **SCHEDULE,
        "finding": {"observations": {"recommended_action": "inspect_repetition"}},
    }
    assert "not testing parallelism" in reasons(
        run("schedule.concurrent_tools", request, repo, tools_trace())
    )


# retry.shadow_limits ------------------------------------------------------------------


def attempts(*causes, name="plan", final="ok"):
    trace = AgentTrace(name="t", run_id="run")
    clock = 0.0
    for cause in causes:
        trace.add_event(event(f"r{clock:g}", name, clock, clock + 0.5, status="error",
                              metadata={"retry_reason": cause,
                                        EFFECTS_KEY: {"effect": "read", "idempotent": True}}))  # fmt: skip
        clock += 1
    if final:
        trace.add_event(event(f"r{clock:g}", name, clock, clock + 0.5,
                              metadata={EFFECTS_KEY: {"effect": "read", "idempotent": True}}))  # fmt: skip
    return trace


def test_wasteful_schema_retries_get_a_shadow_guard(repo):
    trace = attempts("invalid_output_schema", "invalid_output_schema")
    candidate = run("retry.shadow_limits", SHADOW, repo, trace)
    assert candidate["status"] == "proposed", candidate["reasons"]
    assert '-  "guard": null' in candidate["diff"]
    assert '+    "mode": "shadow",' in candidate["diff"]
    evidence = candidate["evidence"]
    assert evidence["limits"]["max_retries_per_step"] == 2
    assert evidence["mode"] == "shadow" and "host's decision" in evidence["enforcement"]
    assert evidence["predicted_savings"]["basis"] == "estimate"


def test_transport_retries_are_legitimate_and_kept(repo):
    trace = attempts("timeout", "timeout")
    assert "legitimate retries are kept" in reasons(run("retry.shadow_limits", SHADOW, repo, trace))


def test_non_idempotent_retries_are_left_for_review_not_bounded(repo):
    trace = AgentTrace(name="t", run_id="run")
    for index, status in enumerate(["error", "error", "ok"]):
        trace.add_event(event(f"p{index}", "charge", index, index + 0.5, status=status,
                              metadata={"retry_reason": "tool_error"} if status == "error" else {}))  # fmt: skip
    text = reasons(run("retry.shadow_limits", SHADOW, repo, trace))
    assert "retries of charge repeat a call not declared idempotent" in text


def test_enforcement_is_never_written_or_changed(repo):
    trace = attempts("invalid_output_schema", "invalid_output_schema")
    assert "enforcing them is a separate" in reasons(
        run("retry.shadow_limits", {**SHADOW, "mode": "enforce"}, repo, trace)
    )
    enforced = {**SHADOW, "switch": {**SHADOW["switch"], "from": {"mode": "enforce"}}}
    assert "never changes an enforcing policy" in reasons(
        run("retry.shadow_limits", enforced, repo, trace)
    )


def test_early_termination_without_a_completed_run_abstains(repo):
    trace = attempts("invalid_output_schema", "invalid_output_schema", final=None)
    request = {**SHADOW, "completed": False}
    assert "no safe lower bound" in reasons(run("retry.shadow_limits", request, repo, trace))


def test_the_plan_passes_are_registered_and_versioned():
    contracts = {c["id"]: c for c in default_registry().contracts()}
    assert contracts["schedule.concurrent_tools"]["applies_to"] == ["parallelize_tools"]
    assert contracts["retry.shadow_limits"]["applies_to"] == [
        "add_schema_validation", "runaway_loop", "tool_oscillation",
    ]  # fmt: skip
    assert {
        contracts[p]["version"] for p in ("schedule.concurrent_tools", "retry.shadow_limits")
    } == {"1"}
