"""Content capture through the LangGraph adapter (issue #440).

The dependency-free tests run everywhere; the real-graph test runs where
LangGraph is installed (the CI LangGraph job pins it).
"""

from __future__ import annotations

from typing import TypedDict

import pytest

from agentloop.content_capture import content_capture, coverage
from agentloop.content_fingerprints import read_content
from agentloop.findings import build_diagnosis
from agentloop.integrations.langgraph import trace_node
from agentloop.tracer import trace_agent

ROLES = {
    "check": {"role": "check", "input": "draft", "output": "draft"},
    "retrieve": {"role": "retrieve", "input": "question", "output": "documents"},
}


def draft_node(state):
    return {"draft": state["question"].title()}


def check_node(state):
    return {"draft": state["draft"]}


def retrieve_node(state):
    return {"documents": ["doc-a", "doc-b"]}


def records(trace, name):
    return [read_content(event.metadata) for event in trace.events if event.name == name]


def test_trace_node_captures_declared_state_keys_as_a_model_span():
    check = trace_node("check", content=ROLES["check"])(check_node)
    with trace_agent("graph") as trace, content_capture():
        for question in ("paris", "lima", "cairo"):
            check({"question": question, "draft": question.title()})
    events = [event for event in trace.events if event.name == "check"]
    assert {event.event_type for event in events} == {"model_call"}
    assert all(r["input"]["digest"] == r["output"]["digest"] for r in records(trace, "check"))
    rules = {f["rule_id"] for f in build_diagnosis(trace)["findings"]}
    assert "unchanged_output" in rules


def test_without_capture_or_content_the_node_is_unchanged():
    plain = trace_node("check")(check_node)
    declared = trace_node("check", content=ROLES["check"])(check_node)
    with trace_agent("graph") as trace:
        plain({"draft": "x"})
        declared({"draft": "x"})
    assert records(trace, "check") == [None, None]
    assert coverage(trace) is None
    assert [event.event_type for event in trace.events if event.name == "check"] == [
        "tool_call", "model_call",
    ]  # fmt: skip


def test_a_node_that_omits_its_output_key_is_not_guessed():
    check = trace_node("check", content=ROLES["check"])(lambda state: {})
    with trace_agent("graph") as trace, content_capture():
        check({"draft": "Paris"})
    assert records(trace, "check") == [None]
    assert coverage(trace)["skipped"]["missing_output"] == 1


def test_content_declarations_are_validated():
    with pytest.raises(ValueError, match="role must be one of"):
        trace_node("x", content={"role": "summarize", "input": "a", "output": "b"})
    with pytest.raises(ValueError, match="content takes only"):
        trace_node("x", content={**ROLES["check"], "prompt": "everything"})


def test_a_real_state_graph_captures_role_values_per_invocation():
    langgraph = pytest.importorskip("langgraph.graph")
    from agentloop.integrations.langgraph import instrument_state_graph, trace_runnable

    class State(TypedDict, total=False):
        question: str
        draft: str
        documents: list[str]

    builder = langgraph.StateGraph(State)
    instrument_state_graph(builder, content=ROLES)
    builder.add_node("retrieve", retrieve_node)
    builder.add_node("draft", draft_node)
    builder.add_node("check", check_node)
    builder.add_edge(langgraph.START, "retrieve")
    builder.add_edge("retrieve", "draft")
    builder.add_edge("draft", "check")
    builder.add_edge("check", langgraph.END)
    app = trace_runnable(builder.compile(), name="capitals")

    with content_capture():
        result = app.invoke({"question": "paris"})
    assert result["draft"] == "Paris"
    trace = app.last_trace
    (check,) = records(trace, "check")
    assert check["input"]["digest"] == check["output"]["digest"]
    (retrieved,) = records(trace, "retrieve")
    assert len(retrieved["output"]["items"]) == 2
    assert records(trace, "draft") == [None]  # undeclared nodes are never fingerprinted
    assert coverage(trace)["captured"] == 2

    app.invoke({"question": "lima"})  # outside the block: nothing captured
    assert records(app.last_trace, "check") == [None]
