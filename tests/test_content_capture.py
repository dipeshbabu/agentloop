"""Opt-in, role-aware content fingerprint capture (issue #440)."""

from __future__ import annotations

import asyncio
import json
import time

import pytest

from agentloop import traceable
from agentloop.content_capture import (
    DROP,
    CapturePolicy,
    capture_content,
    content_capture,
    coverage,
)
from agentloop.content_fingerprints import CONTENT_KEY, read_content, rotate_content_key
from agentloop.findings import build_diagnosis
from agentloop.tracer import trace_agent


@traceable(kind="model", name="verify_answer")
@capture_content(role="check", input="draft")
def verify(draft, question=""):
    return draft.replace("Mumbai", "New Delhi")


@traceable(kind="tool", name="retrieve")
@capture_content(role="retrieve", input="query")
def retrieve(query, index=None):
    return list((index or {}).get(query, ["doc-a", "doc-b"]))


@traceable(kind="model", name="rephrase")
@capture_content(role="rephrase", input="query")
def rephrase(query):
    return query + " (rephrased)"


@traceable(kind="tool", name="task")
def task(question, drafts):
    for draft in drafts:
        verify(draft, question)
    first = retrieve(question)
    retrieve(rephrase(question), index={question + " (rephrased)": list(reversed(first))})


def records(trace, name=None):
    return [
        (event.name, read_content(event.metadata))
        for event in trace.events
        if name is None or event.name == name
    ]


def run(drafts=("Paris", "Lima", "Cairo"), policy=None, capture=True):
    with trace_agent("agent") as trace:
        if capture:
            with content_capture(policy):
                task("capitals", drafts)
        else:
            task("capitals", drafts)
    return trace


def rules(trace):
    return {finding["rule_id"] for finding in build_diagnosis(trace)["findings"]}


# Opt-in --------------------------------------------------------------------------------


def test_nothing_is_captured_without_an_opt_in_and_the_trace_is_otherwise_the_same():
    off, on = run(capture=False), run()
    assert all(CONTENT_KEY not in event.metadata for event in off.events)
    assert coverage(off) is None
    shape = lambda t: [(e.name, e.event_type, e.status, e.parent_id is None) for e in t.events]  # noqa: E731
    assert shape(off) == shape(on)
    for event_off, event_on in zip(off.events, on.events, strict=True):
        assert {
            k: v for k, v in event_on.metadata.items() if k != CONTENT_KEY
        } == event_off.metadata


def test_capture_records_only_the_role_values_and_counts_them():
    trace = run()
    names = [name for name, record in records(trace) if record is not None]
    assert names == ["verify_answer"] * 3 + ["retrieve", "rephrase", "retrieve"]
    covered = coverage(trace)
    assert covered["captured"] == 6 and sum(covered["skipped"].values()) == 0
    assert covered["steps"]["verify"] == {"captured": 3, "skipped": 0}  # by function name
    assert covered["policy"]["roles"] == ["check", "rephrase", "retrieve", "rewrite"]


def test_a_policy_can_limit_roles():
    trace = run(policy=CapturePolicy(roles=frozenset({"retrieve"})))
    assert {name for name, record in records(trace) if record} == {"retrieve"}


# Equal and changed content -------------------------------------------------------------


def test_unchanged_and_changed_checks_are_told_apart():
    unchanged = run(("Paris", "Lima", "Cairo"))
    changed = run(("Paris", "Mumbai", "Cairo"))
    same = [
        r["input"]["digest"] == r["output"]["digest"]
        for _, r in records(unchanged, "verify_answer")
    ]
    assert same == [True, True, True]
    diff = [
        r["input"]["digest"] == r["output"]["digest"] for _, r in records(changed, "verify_answer")
    ]
    assert diff == [True, False, True]
    assert "unchanged_output" in rules(unchanged)
    assert "repeated_result" in rules(unchanged)  # the second retrieval found nothing new


def test_tasks_under_separate_parents_are_not_compared():
    with trace_agent("agent") as trace, content_capture():
        for name in ("t1", "t2"):
            traceable(kind="tool", name=f"task-{name}")(lambda: retrieve("same question"))()
    assert "repeated_result" not in rules(trace)


def test_required_steps_are_never_flagged():
    @traceable(kind="model", name="compliance_check")
    @capture_content(role="check", input="draft", required=True)
    def compliance(draft):
        return draft

    with trace_agent("agent") as trace, content_capture():
        for draft in ("a", "b", "c"):
            compliance(draft)
    assert all(record["required"] for _, record in records(trace, "compliance_check"))
    assert "unchanged_output" not in rules(trace)


def test_a_mapping_output_key_selects_the_role_value():
    @traceable(kind="model", name="polish")
    @capture_content(role="rewrite", input="draft", output="text")
    def polish(draft):
        return {"text": draft, "tokens": 12}

    @traceable(kind="model", name="polish_missing")
    @capture_content(role="rewrite", input="draft", output="text")
    def polish_missing(draft):
        return {"other": draft}

    with trace_agent("agent") as trace, content_capture():
        polish("draft")
        polish_missing("draft")
    ((_, record),) = records(trace, "polish")
    assert record["input"]["digest"] == record["output"]["digest"]
    assert records(trace, "polish_missing") == [("polish_missing", None)]
    assert coverage(trace)["skipped"]["missing_output"] == 1


# Streaming, async, failures --------------------------------------------------------------


@traceable(kind="tool", name="stream_results")
@capture_content(role="retrieve", input="query")
def stream_results(query):
    yield from ("doc-a", "doc-b", "doc-c")


def test_a_generator_records_its_items_once_exhausted():
    with trace_agent("agent") as trace, content_capture():
        assert list(stream_results("q")) == ["doc-a", "doc-b", "doc-c"]
    ((_, record),) = records(trace, "stream_results")
    assert len(record["output"]["items"]) == 3


def test_a_generator_closed_early_records_nothing():
    with trace_agent("agent") as trace, content_capture():
        stream = stream_results("q")
        next(stream)
        stream.close()
    assert records(trace, "stream_results") == [("stream_results", None)]
    assert coverage(trace)["skipped"]["incomplete_stream"] == 1


def test_async_functions_and_async_generators_are_captured():
    @traceable(kind="model", name="averify")
    @capture_content(role="check", input="draft")
    async def averify(draft):
        await asyncio.sleep(0)
        return draft

    @traceable(kind="tool", name="astream")
    @capture_content(role="retrieve", input="query")
    async def astream(query):
        for item in ("x", "y"):
            yield item

    async def main():
        await averify("Paris")
        return [item async for item in astream("q")]

    with trace_agent("agent") as trace, content_capture():
        assert asyncio.run(main()) == ["x", "y"]
    assert records(trace, "averify")[0][1] is not None
    assert len(records(trace, "astream")[0][1]["output"]["items"]) == 2


def test_a_failed_call_records_nothing_and_still_raises():
    @traceable(kind="model", name="broken_check")
    @capture_content(role="check", input="draft")
    def broken(draft):
        raise RuntimeError("checker down")

    with trace_agent("agent") as trace, content_capture():
        with pytest.raises(RuntimeError):
            broken("Paris")
    assert records(trace, "broken_check") == [("broken_check", None)]
    assert coverage(trace)["skipped"]["call_failed"] == 1


def test_unsupported_and_oversized_values_are_skipped_not_guessed():
    @traceable(kind="model", name="odd")
    @capture_content(role="check", input="draft")
    def odd(draft):
        return draft

    with trace_agent("agent") as trace, content_capture(CapturePolicy(max_bytes=64)):
        odd(object())
        odd("x" * 200)
        odd("short")
    skipped = coverage(trace)["skipped"]
    assert skipped["unsupported_type"] == 1 and skipped["too_large"] == 1
    assert coverage(trace)["captured"] == 1


def test_capture_outside_a_span_is_counted_as_unsupported():
    @capture_content(role="check", input="draft")
    def bare(draft):
        return draft

    with trace_agent("agent") as trace, content_capture():
        bare("Paris")
    assert coverage(trace)["skipped"]["no_span"] == 1


def test_declarations_are_validated():
    with pytest.raises(ValueError, match="role must be one of"):
        capture_content(role="summarize", input="text")
    with pytest.raises(ValueError, match="has no parameter"):
        capture_content(role="check", input="draft")(lambda text: text)
    with pytest.raises(ValueError, match="unknown roles"):
        CapturePolicy(roles=frozenset({"everything"}))


# Privacy --------------------------------------------------------------------------------


def test_credential_keys_are_dropped_before_hashing():
    @traceable(kind="tool", name="lookup")
    @capture_content(role="retrieve", input="request")
    def lookup(request):
        return ["result"]

    with trace_agent("agent") as trace, content_capture():
        lookup({"q": "capitals", "api_key": "sk-one"})
        lookup({"q": "capitals", "api_key": "sk-two", "Authorization": "Bearer x"})
    first, second = (record["input"]["digest"] for _, record in records(trace, "lookup"))
    assert first == second  # the differing secrets never reached the digest


def test_a_redact_hook_can_change_or_drop_values():
    def redact(role, side, value):
        if isinstance(value, str) and "@" in value:
            return DROP
        return value.lower() if isinstance(value, str) else value

    with trace_agent("agent") as trace, content_capture(CapturePolicy(redact=redact)):
        verify("Paris")
        verify("PARIS")
        verify("someone@example.invalid")
    digests = [r["input"]["digest"] if r else None for _, r in records(trace, "verify_answer")]
    assert digests[0] == digests[1] and digests[2] is None
    assert coverage(trace)["skipped"]["redacted"] == 1
    assert coverage(trace)["policy"]["redact"] is True


def test_no_text_reaches_the_exported_trace(tmp_path):
    secret = "the draft says Nairobi"
    with trace_agent("agent") as trace, content_capture():
        verify(secret)
        retrieve("a private query")
    path = tmp_path / "trace.json"
    trace.export_json(path)
    text = path.read_text(encoding="utf-8")
    assert secret not in text and "private query" not in text and "Nairobi" not in text
    assert "doc-a" not in text


def test_digests_are_not_comparable_across_traces_or_after_rotation():
    first, second = run(), run()
    digest = lambda t: records(t, "verify_answer")[0][1]["input"]["digest"]  # noqa: E731
    assert digest(first) != digest(second)
    with trace_agent("agent") as trace, content_capture():
        verify("Paris")
        old = rotate_content_key(trace)
        verify("Paris")
    before, after = (record for _, record in records(trace, "verify_answer"))
    assert before["scope"] != after["scope"] == old
    assert before["input"]["digest"] != after["input"]["digest"]


# Overhead -------------------------------------------------------------------------------


def test_capture_overhead_is_small():
    def timed(capture):
        # Charge work on the capturing thread, excluding runner scheduling stalls.
        start = time.thread_time()
        for _ in range(20):
            run(capture=capture)
        return (time.thread_time() - start) / 20

    timed(True)  # warm up
    off = min(timed(False) for _ in range(3))
    on = min(timed(True) for _ in range(3))
    per_step_ms = (on - off) / 6 * 1000
    assert per_step_ms < 2.0, per_step_ms  # six captured steps per run


def test_coverage_is_plain_json():
    assert json.loads(json.dumps(coverage(run())))["schema"] == "agentloop.content_capture/v1"


@traceable(kind="tool", name="long_stream")
@capture_content(role="retrieve", input="query")
def long_stream(query, count):
    yield from (f"doc-{index}" for index in range(count))


def test_a_generator_longer_than_the_item_limit_is_skipped_not_truncated():
    from agentloop.content_fingerprints import MAX_ITEMS

    with trace_agent("agent") as trace, content_capture():
        assert len(list(long_stream("q", MAX_ITEMS))) == MAX_ITEMS
        assert len(list(long_stream("q", MAX_ITEMS + 30))) == MAX_ITEMS + 30
    (_, kept), (_, skipped) = records(trace, "long_stream")
    assert len(kept["output"]["items"]) == MAX_ITEMS
    assert skipped is None  # a prefix would make different streams look equal
    assert coverage(trace)["skipped"]["too_large"] == 1
