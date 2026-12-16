from dataclasses import replace

import pytest

from agentloop.events import AgentEvent
from agentloop.multi_run_ir import (
    FlowRun,
    FlowScope,
    MultiRunIRError,
    build_multi_run_ir,
    flow_obligations,
)
from agentloop.source_provenance import SOURCE_KEY
from agentloop.tracer import AgentTrace

SCOPE = FlowScope("app", "rev1", "model1", "framework1", "request_scope")


def edge(identity, source, target, kind="sequence", tag=None):
    return {"id": identity, "source": source, "target": target, "kind": kind, "tag": tag}


def path(identity, edges, outcome="completed"):
    return {"id": identity, "edges": edges, "outcome": outcome}


def observation(name, operations, edges, outcome="completed", *, source=None, dependency=False):
    trace = AgentTrace("fixture", run_id=name)
    for index, operation in enumerate(operations):
        metadata = {}
        if source:
            metadata[SOURCE_KEY] = {"path": "local_fixture.py", "content_sha256": source}
        if dependency and index == 1:
            metadata["depends_on"] = ["span0"]
        trace.add_event(
            AgentEvent(
                f"span{index}",
                name,
                "tool_call",
                operation,
                f"2026-12-13T00:00:{index:02d}.000Z",
                f"2026-12-13T00:00:{index:02d}.100Z",
                100,
                metadata=metadata,
            )
        )
    return FlowRun(
        trace,
        SCOPE,
        {f"span{i}": value for i, value in enumerate(operations)},
        tuple(edges),
        outcome,
    )


def branches():
    return {
        "entry": "begin",
        "operations": ["begin", "check", "audit", "exit"],
        "observable": ["check", "audit"],
        "edges": [
            edge("enter", "begin", "check"),
            edge("early", "check", "exit", "branch", "audit_predicate"),
            edge("long", "check", "audit", "branch", "audit_predicate"),
            edge("finish", "audit", "exit"),
            edge("failure", "check", "exit", "error"),
            edge("cancelled", "check", "exit", "cancel"),
        ],
        "paths": [
            path("early_exit", ["enter", "early"]),
            path("audit_required", ["enter", "long", "finish"]),
            path("failed", ["enter", "failure"], "failed"),
            path("cancelled", ["enter", "cancelled"], "cancelled"),
        ],
        "loops": {},
        "closed": True,
    }


def test_missing_branch_abstains_and_failure_and_cancellation_are_retained():
    early = observation("early", ["check"], ["enter", "early"])
    failure = observation("failure", ["check"], ["enter", "failure"], "failed")
    canceled = observation("cancel", ["check"], ["enter", "cancelled"], "cancelled")
    model = branches()
    incomplete = build_multi_run_ir([early, failure, canceled], declaration=model)
    assert incomplete["coverage"]["failed"]["observed_runs"] == 1
    assert incomplete["coverage"]["cancelled"]["supported_runs"] == 1
    result = flow_obligations(incomplete, early.trace, "span0")
    assert result["eligible"] is False
    assert "an affected path has no supported observation" in result["reasons"]
    audit = observation("audit", ["check", "audit"], ["enter", "long", "finish"])
    full = build_multi_run_ir([early, audit, failure, canceled], declaration=model)
    assert flow_obligations(full, early.trace, "span0")["eligible"] is True
    assert flow_obligations(full, canceled.trace, "span0")["eligible"] is False
    for key in ("edges", "paths", "operations", "observable"):
        model[key].reverse()
    assert build_multi_run_ir([canceled, failure, audit, early], declaration=model) == full


def test_loop_regions_retain_zero_one_and_many_observed_iterations():
    zero = observation("zero", [], ["enter", "exit"])
    one = observation("one", ["body"], ["enter", "iterate", "back", "exit"])
    many = observation(
        "many",
        ["body"] * 3,
        ["enter", "iterate", "back", "iterate", "back", "iterate", "back", "exit"],
    )
    declaration = {
        "entry": "start",
        "operations": ["start", "header", "body", "end"],
        "observable": ["body"],
        "edges": [
            edge("enter", "start", "header"),
            edge("iterate", "header", "body", "loop", "work"),
            edge("back", "body", "header"),
            edge("exit", "header", "end"),
        ],
        "paths": [path(run.trace.run_id, list(run.edge_path)) for run in (zero, one, many)],
        "loops": {"work": {"minimum": 0, "maximum": 3}},
        "closed": True,
    }
    ir = build_multi_run_ir([zero, one, many], declaration=declaration)
    assert {row["id"]: row["loop_iterations"]["work"] for row in ir["declaration"]["paths"]} == {
        "zero": 0,
        "one": 1,
        "many": 3,
    }
    assert flow_obligations(ir, many.trace, "span2")["eligible"] is True
    declaration["loops"]["work"]["maximum"] = None
    unbounded = build_multi_run_ir([zero, one, many], declaration=declaration)
    assert "unbounded loop" in " ".join(flow_obligations(unbounded, many.trace, "span2")["reasons"])
    declaration["loops"]["work"]["maximum"] = 2
    with pytest.raises(MultiRunIRError, match="iteration bounds"):
        build_multi_run_ir([zero, one, many], declaration=declaration)
    declaration["edges"][1].update(kind="sequence", tag=None)
    with pytest.raises(MultiRunIRError, match="cycle"):
        build_multi_run_ir([zero, one, many], declaration=declaration)


def test_nested_calls_allow_recursion_and_require_balanced_returns():
    raw = observation("nested", ["subagent", "subagent"], ["call", "recursive", "return", "finish"])
    raw.trace.events[1].parent_id = "span0"
    declared = {
        "entry": "start",
        "operations": ["start", "subagent", "resume", "end"],
        "observable": ["subagent"],
        "edges": [
            edge("call", "start", "subagent", "call", "agent"),
            edge("recursive", "subagent", "subagent", "call", "agent"),
            edge("return", "subagent", "resume", "return", "agent"),
            edge("finish", "resume", "end", "return", "agent"),
        ],
        "paths": [path("nested", list(raw.edge_path))],
        "loops": {},
        "closed": True,
    }
    ir = build_multi_run_ir([raw], declaration=declared)
    assert ir["coverage"]["nested"]["supported_runs"] == 1
    assert any(item[2] == "contains" for item in ir["runs"][0]["dependencies"])
    declared["edges"][-1]["tag"] = "different-region"
    with pytest.raises(MultiRunIRError, match="active call"):
        build_multi_run_ir([raw], declaration=declared)


def test_corrupt_edges_mixed_revisions_and_ambiguous_source_identities_fail_closed():
    first = observation("first", ["check"], ["enter", "early"], source="a" * 64)
    second = observation("second", ["check"], ["enter", "early"], source="b" * 64)
    ir = build_multi_run_ir([first, second], declaration=branches())
    assert ir["ambiguous_operations"] == ["check"]
    assert any(
        "alignment" in reason for reason in flow_obligations(ir, first.trace, "span0")["reasons"]
    )
    with pytest.raises(MultiRunIRError, match="mix application"):
        build_multi_run_ir([first, replace(second, scope=replace(SCOPE, source_revision="rev2"))])
    with pytest.raises(MultiRunIRError, match="bounded cohort"):
        build_multi_run_ir([first] * 65)
    declaration = branches()
    declaration["edges"][0]["target"] = "missing"
    with pytest.raises(MultiRunIRError, match="endpoint"):
        build_multi_run_ir([first], declaration=declaration)
    declaration = branches()
    declaration["paths"].pop()
    with pytest.raises(MultiRunIRError, match="every declared edge"):
        build_multi_run_ir([first], declaration=declaration)


def test_observed_dependency_changes_within_a_path_make_the_model_unsupported():
    model = branches()
    first = observation("first", ["check", "audit"], ["enter", "long", "finish"])
    second = observation("second", ["check", "audit"], ["enter", "long", "finish"], dependency=True)
    ir = build_multi_run_ir([first, second], declaration=model)
    assert ir["contradictory_paths"] == ["audit_required"]
    assert any(
        "dependencies disagree" in reason
        for reason in flow_obligations(ir, first.trace, "span1")["reasons"]
    )


def test_one_supported_path_observation_does_not_hide_a_conflicting_run():
    valid = observation("valid", ["check", "audit"], ["enter", "long", "finish"])
    broken = observation("broken", ["check", "audit"], ["enter", "long", "finish"])
    broken.trace.events[1].metadata["depends_on"] = ["missing-span"]
    ir = build_multi_run_ir([valid, broken], declaration=branches())
    assert ir["coverage"]["audit_required"]["supported_runs"] == 1
    result = flow_obligations(ir, valid.trace, "span1")
    assert not result["eligible"]
    assert "an affected path also has conflicting or incomplete observations" in result["reasons"]


def test_undeclared_observation_paths_are_retained_without_authorizing_a_change():
    run = observation("run", ["check"], ["observed-edge"])
    ir = build_multi_run_ir([run])
    assert ir["observed_paths"] == [{"edges": ["observed-edge"], "outcome": "completed", "runs": 1}]
    assert flow_obligations(ir, run.trace, "span0")["eligible"] is False
