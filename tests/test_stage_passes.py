"""Evidence-gated stage passes: verification, retrieval, context and reuse (issue #438)."""

from __future__ import annotations

import json

import pytest

from agentloop.content_fingerprints import record_content
from agentloop.tracer import trace_agent, trace_model_call, trace_tool_call
from agentloop.transformations import default_registry, propose

STAGES = {"stages": {"verify": True, "second_round": True, "dedupe": False, "reuse": False}}

VERIFY = {
    "span_name": "verify_answer",
    "switch": {"file": "agent.json", "pointer": "/stages/verify", "from": True, "to": False},
    "role": "verifier",
    "effect": "none",
    "required": False,
    "compliance": False,
    "allow_skip": True,
    "when_skipped": "pass_input_through",
}
RETRIEVE = {
    "span_name": "retrieve",
    "switch": {"file": "agent.json", "pointer": "/stages/second_round", "from": True, "to": False},
    "role": "retriever",
    "effect": "read",
    "required": False,
    "compliance": False,
    "allow_skip": True,
    "rounds": "later",
    "freshness": "request",
    "also_skips": ["rephrase"],
}
DEDUPE = {
    "span_name": "answer",
    "switch": {"file": "agent.json", "pointer": "/stages/dedupe", "from": False, "to": True},
    "effect": "none",
    "required": False,
    "compliance": False,
    "adapter": "agentloop.request_reuse.deduplicate_context",
    "protected_marked": True,
}
REUSE = {
    "span_name": "lookup",
    "switch": {"file": "agent.json", "pointer": "/stages/reuse", "from": False, "to": True},
    "effect": "read",
    "required": False,
    "compliance": False,
    "adapter": "agentloop.request_reuse.reusable",
    "auth_scope": "per_request",
    "data_version": "keyed",
}


@pytest.fixture
def repo(tmp_path):
    (tmp_path / "agent.json").write_text(json.dumps(STAGES, indent=2) + "\n", encoding="utf-8")
    return tmp_path


def run(pass_id, request, repo, trace):
    return propose(default_registry(), pass_id, request, repo=repo, trace=trace)


def reasons(candidate):
    assert candidate["status"] == "abstained", candidate.get("diff")
    return " ".join(candidate["reasons"])


# Traces ---------------------------------------------------------------------------------


def verifier_trace(pairs, *, required=False, metadata=None):
    with trace_agent("verify") as trace:
        for draft, checked in pairs:
            with trace_model_call("verify_answer", model="checker", metadata=metadata):
                record_content(input=draft, output=checked, required=required)
    return trace


def failing_verifier_trace():
    with trace_agent("verify") as trace:
        with trace_model_call("verify_answer", model="checker"):
            record_content(input="Paris", output="Paris")
        try:
            with trace_model_call("verify_answer", model="checker"):
                record_content(input="Lima", output="Lima")
                raise RuntimeError("checker unavailable")
        except RuntimeError:
            pass
    return trace


def retrieval_trace(*, later=("b", "a"), consumer=None, rephrase_also_used=False, scopes=None):
    """Two tasks; each retrieves, rephrases the query, and retrieves again."""
    with trace_agent("retrieval") as trace:
        for task in ("t1", "t2"):
            with trace_tool_call(f"task-{task}"):
                first_meta = {"agentloop.effects": {"effect": "read",
                              "freshness_scope": scopes[0]}} if scopes else None  # fmt: skip
                with trace_tool_call("retrieve", metadata=first_meta):
                    record_content(input=f"{task} question", output=["a", "b"])
                with trace_model_call("rephrase", model="writer"):
                    record_content(input=f"{task} question", output=f"{task} rephrased")
                later_meta = {"agentloop.effects": {"effect": "read",
                              "freshness_scope": scopes[1]}} if scopes else None  # fmt: skip
                with trace_tool_call("retrieve", metadata=later_meta):
                    record_content(input=f"{task} rephrased", output=list(later))
                if consumer:
                    with trace_model_call("answer", model="writer"):
                        record_content(input=list(later), output="answer")
                if rephrase_also_used:
                    with trace_model_call("cite", model="writer"):
                        record_content(input=f"{task} rephrased", output="citation")
    return trace


# Verification -------------------------------------------------------------------------


def test_a_verifier_that_never_changed_its_input_is_switched_off(repo):
    trace = verifier_trace([("Paris", "Paris"), ("Lima", "Lima"), ("Cairo", "Cairo")])
    candidate = run("stage.skip_unchanged_check", VERIFY, repo, trace)
    assert candidate["status"] == "proposed", candidate["reasons"]
    assert '-    "verify": true,' in candidate["diff"]
    assert '+    "verify": false,' in candidate["diff"]
    evidence = candidate["evidence"]
    assert evidence["unchanged_calls"] == evidence["calls"] == 3
    assert evidence["predicted_savings"]["basis"] == "estimate"
    assert evidence["measured"] is None  # nothing is claimed until the session measures it
    assert evidence["validation_obligations"]
    assert evidence["declared_by_host"]["allow_skip"] is True
    assert "set the switch back" in candidate["rollback"]
    assert json.loads((repo / "agent.json").read_text(encoding="utf-8")) == STAGES  # dry run


def test_a_verifier_that_changed_one_output_is_kept(repo):
    trace = verifier_trace([("Paris", "Paris"), ("Mumbai", "New Delhi"), ("Lima", "Lima")])
    assert "1 of 3 `verify_answer` calls changed their input" in reasons(
        run("stage.skip_unchanged_check", VERIFY, repo, trace)
    )


@pytest.mark.parametrize(
    ("change", "fragment"),
    [
        ({"required": True}, "declares this stage required"),
        ({"compliance": True}, "declares this stage compliance"),
        ({"required": None}, "declare required: false"),
        ({"allow_skip": None}, "explicit permission"),
        ({"role": "retriever"}, "role: one of rewriter, verifier"),
        ({"effect": "external"}, "effect 'none' or 'read'"),
        ({"when_skipped": None}, "pass_input_through"),
        ({"switch": {"file": "agent.json", "pointer": "/stages/verify"}}, "declare the switch"),
    ],
)
def test_declarations_gate_skipping_a_verifier(repo, change, fragment):
    trace = verifier_trace([("Paris", "Paris"), ("Lima", "Lima")])
    request = {k: v for k, v in {**VERIFY, **change}.items() if v is not None}
    assert fragment in reasons(run("stage.skip_unchanged_check", request, repo, trace))


def test_a_stage_fingerprinted_required_is_never_skipped(repo):
    trace = verifier_trace([("Paris", "Paris"), ("Lima", "Lima")], required=True)
    assert "required=True" in reasons(run("stage.skip_unchanged_check", VERIFY, repo, trace))


def test_unavailable_provenance_abstains(repo):
    with trace_agent("verify") as trace:
        with trace_model_call("verify_answer", model="checker"):
            record_content(input="Paris", output="Paris")
        with trace_model_call("verify_answer", model="checker"):
            pass  # no fingerprint: what this call did is unknown
    assert "provenance is incomplete: 1 of 2" in reasons(
        run("stage.skip_unchanged_check", VERIFY, repo, trace)
    )
    assert "needs the trace" in reasons(run("stage.skip_unchanged_check", VERIFY, repo, None))
    empty = verifier_trace([])
    assert "no `verify_answer` calls" in reasons(
        run("stage.skip_unchanged_check", VERIFY, repo, empty)
    )


def test_a_failed_check_abstains(repo):
    assert "failed" in reasons(
        run("stage.skip_unchanged_check", VERIFY, repo, failing_verifier_trace())
    )


def test_an_effect_recorded_in_the_trace_overrides_the_declaration(repo):
    trace = verifier_trace(
        [("Paris", "Paris")], metadata={"agentloop.effects": {"effect": "external"}}
    )
    assert "declares effect 'external'" in reasons(
        run("stage.skip_unchanged_check", VERIFY, repo, trace)
    )


def test_a_switch_that_no_longer_has_its_value_abstains(repo):
    trace = verifier_trace([("Paris", "Paris")])
    request = {**VERIFY, "switch": {**VERIFY["switch"], "from": False, "to": True}}
    assert "can't be changed" in reasons(run("stage.skip_unchanged_check", request, repo, trace))


# Retrieval ----------------------------------------------------------------------------


def test_a_later_round_that_found_nothing_new_is_switched_off_with_its_rephrase(repo):
    candidate = run("stage.skip_redundant_retrieval", RETRIEVE, repo, retrieval_trace())
    assert candidate["status"] == "proposed", candidate["reasons"]
    evidence = candidate["evidence"]
    assert evidence["later_calls"] == 2 and evidence["calls"] == 4
    assert len(evidence["producers"]) == 2  # the rephrase calls that fed only the later round
    assert len(evidence["affected_spans"]) == 4
    assert '"second_round": false' in candidate["diff"]


def test_a_later_round_that_found_nothing_at_all_is_switched_off(repo):
    candidate = run("stage.skip_redundant_retrieval", RETRIEVE, repo, retrieval_trace(later=()))
    assert candidate["status"] == "proposed", candidate["reasons"]


def test_a_later_round_that_found_something_new_is_kept(repo):
    trace = retrieval_trace(later=("b", "c"))
    assert "returned results earlier `retrieve` calls had not" in reasons(
        run("stage.skip_redundant_retrieval", RETRIEVE, repo, trace)
    )


@pytest.mark.parametrize(
    ("change", "fragment"),
    [
        ({"freshness": "live"}, "freshness 'static' or 'request'"),
        ({"rounds": None}, "rounds: 'later'"),
        ({"allow_skip": False}, "explicit permission"),
        ({"role": "verifier"}, "role: one of retriever"),
    ],
)
def test_declarations_gate_skipping_a_retriever(repo, change, fragment):
    request = {k: v for k, v in {**RETRIEVE, **change}.items() if v is not None}
    assert fragment in reasons(
        run("stage.skip_redundant_retrieval", request, repo, retrieval_trace())
    )


def test_results_from_different_freshness_scopes_are_not_evidence(repo):
    trace = retrieval_trace(scopes=("index-v1", "index-v2"))
    assert "different authorization or freshness scopes" in reasons(
        run("stage.skip_redundant_retrieval", RETRIEVE, repo, trace)
    )


def test_a_step_that_consumes_the_later_output_blocks_the_skip(repo):
    trace = retrieval_trace(consumer=True)
    assert "consumed a later `retrieve` call's output directly" in reasons(
        run("stage.skip_redundant_retrieval", RETRIEVE, repo, trace)
    )


def test_a_rephrase_used_elsewhere_is_not_skipped_with_the_round(repo):
    trace = retrieval_trace(rephrase_also_used=True)
    assert "feeds steps outside the later" in reasons(
        run("stage.skip_redundant_retrieval", RETRIEVE, repo, trace)
    )


# Context and reuse --------------------------------------------------------------------


def context_trace(repeated):
    instructions = "You answer questions about capitals. " * 40
    with trace_agent("context") as trace:
        for index in range(3):
            text = instructions if repeated else f"question {index} " * 40
            with trace_model_call("answer", model="writer", input_text=text, output_text="ok"):
                pass
    return trace


def test_context_deduplication_needs_repetition_and_marked_protected_segments(repo):
    candidate = run("stage.deduplicate_context", DEDUPE, repo, context_trace(True))
    assert candidate["status"] == "proposed", candidate["reasons"]
    assert '"dedupe": true' in candidate["diff"]
    assert "protected=True" in candidate["evidence"]["protected"]
    assert "no repeated context" in reasons(
        run("stage.deduplicate_context", DEDUPE, repo, context_trace(False))
    )
    unmarked = {**DEDUPE, "protected_marked": False}
    assert "protected=True" in reasons(
        run("stage.deduplicate_context", unmarked, repo, context_trace(True))
    )
    other = {**DEDUPE, "adapter": "my_summarizer"}
    assert "exact, unprotected duplicates" in reasons(
        run("stage.deduplicate_context", other, repo, context_trace(True))
    )


def reuse_trace():
    with trace_agent("reuse") as trace:
        for _ in range(3):
            with trace_tool_call("lookup"):
                pass
    return trace


def reuse_request(trace, action="test_request_local_reuse", **change):
    spans = [event.event_id for event in trace.events if event.name == "lookup"]
    finding = {"affected_spans": spans, "observations": {"recommended_action": action}}
    return {**REUSE, **change, "finding": finding}


def test_request_local_reuse_needs_a_reuse_finding_and_request_scoped_declarations(repo):
    trace = reuse_trace()
    candidate = run("stage.request_local_reuse", reuse_request(trace), repo, trace)
    assert candidate["status"] == "proposed", candidate["reasons"]
    assert candidate["evidence"]["predicted_savings"]["calls"] == 2  # the first call still runs
    assert "not request-local reuse" in reasons(
        run("stage.request_local_reuse", reuse_request(trace, "test_parallelization"), repo, trace)
    )
    assert "auth_scope: 'per_request'" in reasons(
        run("stage.request_local_reuse", reuse_request(trace, auth_scope="global"), repo, trace)
    )
    assert "stale results" in reasons(
        run("stage.request_local_reuse", reuse_request(trace, data_version=None), repo, trace)
    )


def test_the_stage_passes_are_registered_and_versioned():
    contracts = {c["id"]: c for c in default_registry().contracts()}
    expected = {
        "stage.skip_unchanged_check": ["unchanged_output"],
        "stage.skip_redundant_retrieval": ["repeated_result"],
        "stage.deduplicate_context": ["cache_context"],
        "stage.request_local_reuse": ["parallelize_tools"],
    }
    for pass_id, applies_to in expected.items():
        assert contracts[pass_id]["version"] == "1"
        assert contracts[pass_id]["applies_to"] == applies_to
        assert contracts[pass_id]["kind"] == "config"
        assert "never accepted from equal digests" in contracts[pass_id]["validation"]


@pytest.mark.parametrize(
    ("case", "expected", "witness"),
    [
        ("keyed", "proved", None),
        ("unversioned", "counterexample", "data_version"),
        ("static", "counterexample", "data_version"),
        ("scope", "counterexample", "request_authorization"),
        ("different_result", "counterexample", "deterministic_result"),
        ("incomplete", "unknown", None),
    ],
)
def test_bounded_reuse_proof_matches_versioned_request_cache(repo, case, expected, witness):
    from dataclasses import asdict, replace

    from agentloop.bounded_proofs import BoundedProof, ReuseCall, ReuseModel
    from agentloop.request_reuse import request_scope, reusable
    from agentloop.resource_effects import (
        SCOPE_KEY,
        EffectDeclaration,
        EffectObservation,
        ResourceGuard,
        ResourceScope,
        build_resource_contract,
    )

    trace = reuse_trace()
    spans = [event.event_id for event in trace.events]
    scope = ResourceScope("app", "team", "req", "reader")
    trace.metadata[SCOPE_KEY] = asdict(scope)
    receipt = build_resource_contract(
        trace,
        scope,
        resources={},
        declarations={key: EffectDeclaration(external=False, idempotent=True) for key in spans},
        observations={
            key: EffectObservation(external=False, complete=True, repeated_effect=False)
            for key in spans
        },
    )
    request = reuse_request(trace, data_version="static" if case == "static" else "keyed")
    affected = request["finding"]["affected_spans"]
    first = ReuseCall(affected[0], "req", "reader", "sku", "v1", "old", "partition", "reader", "v1")
    repeat = replace(first, span=affected[1])
    changed = replace(first, span=affected[2], data_version="v2", key_version="v2", result="new")
    if case == "scope":
        changed = replace(changed, request="different", authorization="other")
    if case == "unversioned":
        changed = replace(changed, key_version=None)
    if case == "static":
        first, repeat, changed = (
            replace(row, key_version=None) for row in (first, repeat, changed)
        )
    if case == "different_result":
        repeat = replace(repeat, result="wrong")
    scenario = (first, repeat, changed) if case != "incomplete" else (first, repeat)
    model = BoundedProof(ReuseModel("reference-table-v1", True, (scenario,)))
    candidate = propose(
        default_registry(), "stage.request_local_reuse", request, repo=repo, trace=trace,
        effect_contract=ResourceGuard(receipt, scope), bounded_proof=model,
    )  # fmt: skip
    proof = candidate["evidence"]["bounded_proof"]
    assert proof["status"] == expected, proof
    if witness:
        assert proof["counterexample"]["invariant"] == witness
    if case != "keyed":
        assert candidate["status"] == "abstained"
        return

    assert candidate["status"] == "proposed" and candidate["evidence"]["measured"] is None
    fixture = {"v1": {"sku": "old"}, "v2": {"sku": "new"}}
    version = "v1"
    calls = 0

    @reusable(tool="lookup", version="test-v1", effect="read", data_version=lambda: version)
    def lookup(key):
        nonlocal calls
        calls += 1
        return fixture[version][key]

    observed = []
    with request_scope("req", auth_scope="reader"):
        for row in scenario:
            version = row.data_version
            observed.append(lookup(row.input_key))
    assert observed == [fixture[row.data_version][row.input_key] for row in scenario]
    assert observed == [row.result for row in scenario] and calls == 2
