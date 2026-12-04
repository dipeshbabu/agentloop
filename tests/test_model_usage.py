"""Reporting a model call's token counts from inside the call."""

from __future__ import annotations

import asyncio

import pytest

from agentloop import record_model_usage, trace_agent, trace_model_call, trace_tool_call, traceable


def events(trace):
    return {event.name: event for event in trace.events}


def test_usage_reported_inside_the_call_is_recorded_as_provider_counts():
    with trace_agent("agent") as trace:
        with trace_model_call("answer", model="local"):
            assert record_model_usage(120, 30) is True
    event = events(trace)["answer"]
    assert (event.input_tokens, event.output_tokens) == (120, 30)
    assert event.token_provenance == "provider"
    assert trace.report()["token_status"] == "exact"


def test_one_side_keeps_what_the_call_was_given():
    with trace_agent("agent") as trace:
        with trace_model_call("answer", model="local", input_tokens=50):
            record_model_usage(output_tokens=9, provenance="tokenizer")
    event = events(trace)["answer"]
    assert (event.input_tokens, event.output_tokens, event.token_provenance) == (50, 9, "tokenizer")


def test_without_a_report_nothing_changes():
    with trace_agent("agent") as trace:
        with trace_model_call("given", model="local", input_tokens=3, output_tokens=4):
            pass
        with trace_model_call("unknown", model="local"):
            pass
    found = events(trace)
    assert found["given"].token_provenance == "user_supplied"
    assert found["unknown"].token_provenance == "unavailable"


def test_outside_a_model_call_nothing_is_recorded():
    assert record_model_usage(1, 1) is False
    with trace_agent("agent") as trace:
        with trace_tool_call("search"):
            assert record_model_usage(1, 1) is False
    assert events(trace)["search"].input_tokens == 0


def test_nested_calls_keep_their_own_counts():
    with trace_agent("agent") as trace:
        with trace_model_call("outer", model="m"):
            with trace_model_call("inner", model="m"):
                record_model_usage(5, 1)
            record_model_usage(40, 8)
    found = events(trace)
    assert (found["inner"].input_tokens, found["outer"].input_tokens) == (5, 40)


def test_the_decorator_and_a_failed_call_record_usage():
    @traceable(kind="model", model="m")
    def summarize():
        record_model_usage(11, 2)
        return "ok"

    @traceable(kind="model", model="m")
    def broken():
        record_model_usage(7, 0)
        raise RuntimeError("provider error after billing")

    with trace_agent("agent") as trace:
        summarize()
        with pytest.raises(RuntimeError):
            broken()
    found = events(trace)
    assert found["summarize"].input_tokens == 11
    assert found["broken"].status == "error" and found["broken"].input_tokens == 7


def test_concurrent_async_calls_do_not_mix_their_counts():
    async def call(name, tokens):
        with trace_model_call(name, model="m"):
            await asyncio.sleep(0.01)
            record_model_usage(tokens, 1)

    async def main():
        await asyncio.gather(call("a", 10), call("b", 20), call("c", 30))

    with trace_agent("agent") as trace:
        asyncio.run(main())
    found = events(trace)
    assert [found[name].input_tokens for name in "abc"] == [10, 20, 30]


@pytest.mark.parametrize(
    ("args", "kwargs"),
    [((-1, 1), {}), ((1.5, 1), {}), ((True, 1), {}), ((1, 1), {"provenance": "guess"})],
)
def test_invalid_usage_is_refused(args, kwargs):
    with trace_agent("agent"):
        with trace_model_call("answer", model="m"):
            with pytest.raises(ValueError):
                record_model_usage(*args, **kwargs)
