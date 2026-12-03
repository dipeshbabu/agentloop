"""Evidence-gated passes that turn a host-declared stage switch off or on (issue #438).

A finding such as ``unchanged_output`` or ``repeated_result`` shows that a step
repeated work *in one trace*. Equal digests are evidence of repetition, not
proof that a check or a lookup is unnecessary, so these passes never delete
code. Each one changes a single value in a JSON config file that the host
declares controls the stage, such as ``/stages/verify: true -> false``, and
only after checking the trace evidence and the host's declarations:

``stage.skip_unchanged_check``
    ``unchanged_output``: switch off a verifier or rewriter whose every call
    returned its input unchanged.
``stage.skip_redundant_retrieval``
    ``repeated_result``: switch off a later retrieval round whose every call
    returned only results earlier calls had already returned.
``stage.deduplicate_context``
    ``cache_context``: switch on the host's exact, protected-aware context
    deduplication (:func:`agentloop.request_reuse.deduplicate_context`).
``stage.request_local_reuse``
    ``parallelize_tools`` when the finding recommends request-local reuse:
    switch on the host's :func:`agentloop.request_reuse.reusable` path.

A pass abstains, with its reasons, when evidence is incomplete or contradicts
the declarations. Skipping a verifier or a retriever needs explicit permission
(``allow_skip: true``). A stage declared ``required`` or ``compliance`` is
never skipped. A proposed candidate is still only a candidate: it records the
validation it owes (held-out task quality, effects and receipts), and the
optimization session judges it against the acceptance contract.
"""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from agentloop.content_fingerprints import read_content
from agentloop.execution_ir import build_execution_ir

SAFE_EFFECTS = frozenset({"none", "read"})
SKIP_ROLES = {
    "stage.skip_unchanged_check": frozenset({"verifier", "rewriter"}),
    "stage.skip_redundant_retrieval": frozenset({"retriever"}),
}
DEDUPLICATE_ADAPTER = "agentloop.request_reuse.deduplicate_context"
REUSE_ADAPTER = "agentloop.request_reuse.reusable"

_OBLIGATIONS = [
    "independent task quality on held-out tasks does not drop with the switch changed",
    "no call that failed or changed its input in the baseline is skipped",
    "declared effects and required stages are unchanged",
    "latency and cost are measured on paired runs, not taken from the estimate",
]


def _abstain(reasons: list[str]) -> dict[str, Any]:
    from agentloop.transformations import _abstain as abstain

    return abstain(reasons)


# Declarations --------------------------------------------------------------------------


def _switch(request: Mapping[str, Any]) -> tuple[dict[str, Any] | None, list[str]]:
    switch = request.get("switch")
    if not isinstance(switch, Mapping) or not {"file", "pointer", "from", "to"} <= set(switch):
        return None, [
            "declare the switch: {'file': 'agent.json', 'pointer': '/stages/verify', "
            "'from': true, 'to': false}"
        ]
    if switch["from"] == switch["to"] and type(switch["from"]) is type(switch["to"]):
        return None, ["the switch's 'from' and 'to' values are the same"]
    return dict(switch), []


def _declarations(pass_id: str, request: Mapping[str, Any]) -> list[str]:
    """Reasons the host's declarations rule the stage out, or leave it undeclared."""
    reasons = []
    name = request.get("span_name")
    if not isinstance(name, str) or not name:
        reasons.append("declare span_name: the traced name of the stage's calls")
    for flag in ("required", "compliance"):
        value = request.get(flag)
        if value is True:
            reasons.append(f"the host declares this stage {flag}; it is never changed")
        elif value is not False:
            reasons.append(f"declare {flag}: false, or true for a stage that must always run")
    if request.get("effect") not in SAFE_EFFECTS:
        reasons.append(
            "declare effect 'none' or 'read'; a stage that writes or calls out can't be "
            "switched by evidence from its outputs alone"
        )
    if pass_id in SKIP_ROLES:
        roles = SKIP_ROLES[pass_id]
        if request.get("role") not in roles:
            reasons.append(f"declare role: one of {', '.join(sorted(roles))}")
        if request.get("allow_skip") is not True:
            reasons.append(
                "skipping a verifier or a retriever needs the host's explicit permission: "
                "allow_skip: true"
            )
    if pass_id == "stage.skip_unchanged_check":  # nosec B105 - a pass id, not a password
        if request.get("when_skipped") != "pass_input_through":
            reasons.append(
                "declare when_skipped: 'pass_input_through'; the stage's caller must hand its "
                "input on unchanged when the switch is off"
            )
    if pass_id == "stage.skip_redundant_retrieval":  # nosec B105 - a pass id, not a password
        if request.get("rounds") != "later":
            reasons.append(
                "declare rounds: 'later'; the switch must turn off every call after the first "
                "within a task, and keep the first"
            )
        if request.get("freshness") not in {"static", "request"}:
            reasons.append(
                "declare freshness 'static' or 'request': results must not change within a "
                "task. A live source can return something new on a repeated call"
            )
    if pass_id == "stage.deduplicate_context":  # nosec B105 - a pass id, not a password
        if request.get("adapter") != DEDUPLICATE_ADAPTER:
            reasons.append(
                f"declare adapter: {DEDUPLICATE_ADAPTER!r}, which removes only exact, "
                "unprotected duplicates"
            )
        if request.get("protected_marked") is not True:
            reasons.append(
                "declare protected_marked: true; every system instruction and policy "
                "segment must be passed with protected=True"
            )
    if pass_id == "stage.request_local_reuse":  # nosec B105 - a pass id, not a password
        if request.get("adapter") != REUSE_ADAPTER:
            reasons.append(f"declare adapter: {REUSE_ADAPTER!r}, scoped to one request")
        if request.get("auth_scope") != "per_request":
            reasons.append(
                "declare auth_scope: 'per_request'; each request scope carries its own "
                "authorization scope, so results never cross users or tenants"
            )
        if request.get("data_version") not in {"keyed", "static"}:
            reasons.append(
                "declare data_version 'keyed' (in the reuse key) or 'static'; reuse after a "
                "data change returns stale results"
            )
    return reasons


# Trace evidence ------------------------------------------------------------------------


def _calls(trace: Any, name: str) -> list[Any]:
    return [event for event in trace.events if event.name == name]


def _operations(trace: Any) -> tuple[dict[str, Any], dict[str, list[str]]]:
    ir = build_execution_ir(trace)
    unsupported: dict[str, list[str]] = defaultdict(list)
    for item in ir["unsupported"]:
        unsupported[item["operation"]].append(item["reason"])
    return {op["id"]: op for op in ir["operations"]}, unsupported


def _call_checks(trace: Any, calls: list[Any], name: str) -> list[str]:
    """Failures, contradicting effects and unreadable declarations on the stage's calls."""
    reasons = []
    operations, unsupported = _operations(trace)
    for event in calls:
        if event.status != "ok":
            reasons.append(
                f"call {event.event_id} of `{name}` failed; nobody knows what it would have caught"
            )
        effect = operations.get(event.event_id, {}).get("effect", {})
        if effect.get("basis") == "declared" and effect.get("value") not in SAFE_EFFECTS:
            reasons.append(
                f"call {event.event_id} declares effect {effect.get('value')!r} in the trace"
            )
        reasons.extend(
            f"call {event.event_id} has unreadable evidence: {reason}"
            for reason in unsupported.get(event.event_id, [])
        )
    children = {event.parent_id for event in trace.events if event.parent_id}
    nested = [event.event_id for event in calls if event.event_id in children]
    if nested:
        reasons.append(
            f"`{name}` calls run other steps ({', '.join(nested[:3])}); switching the stage "
            "off would skip them too"
        )
    return reasons


def _records(calls: list[Any], name: str) -> tuple[dict[str, dict[str, Any]], list[str]]:
    """Every call's content record, or the reasons provenance is incomplete."""
    records = {}
    missing = []
    for event in calls:
        record = read_content(event.metadata)
        if record is None or "input" not in record or "output" not in record:
            missing.append(event.event_id)
        else:
            records[event.event_id] = record
    reasons = []
    if missing:
        reasons.append(
            f"provenance is incomplete: {len(missing)} of {len(calls)} `{name}` calls have no "
            "input and output fingerprint, so what they did is unknown"
        )
    if len({record["scope"] for record in records.values()}) > 1:
        reasons.append(f"`{name}` calls were fingerprinted under different scopes")
    if any(record["required"] for record in records.values()):
        reasons.append(f"a `{name}` call is fingerprinted required=True; it must always run")
    return records, reasons


def _savings(calls: list[Any]) -> dict[str, Any]:
    return {
        "basis": "estimate",
        "calls": len(calls),
        "baseline_duration_ms": round(sum(float(e.duration_ms or 0) for e in calls), 3),
        "note": "the duration these calls took in the baseline; the session measures the change",
    }


def _unchanged_evidence(trace: Any, request: Mapping[str, Any]) -> tuple[dict, list[str]]:
    name = request["span_name"]
    calls = _calls(trace, name)
    if not calls:
        return {}, [f"the trace has no `{name}` calls"]
    reasons = _call_checks(trace, calls, name)
    records, missing = _records(calls, name)
    reasons += missing
    changed = [
        event_id
        for event_id, record in records.items()
        if record["input"]["digest"] != record["output"]["digest"]
    ]
    if changed:
        reasons.append(
            f"{len(changed)} of {len(calls)} `{name}` calls changed their input "
            f"({', '.join(changed[:3])}); the stage did work in this trace"
        )
    evidence = {
        "basis": "content_fingerprint",
        "affected_spans": [event.event_id for event in calls],
        "unchanged_calls": len(records) - len(changed),
        "calls": len(calls),
        "predicted_savings": _savings(calls),
    }
    return evidence, reasons


def _retrieval_evidence(trace: Any, request: Mapping[str, Any]) -> tuple[dict, list[str]]:
    name = request["span_name"]
    calls = _calls(trace, name)
    if not calls:
        return {}, [f"the trace has no `{name}` calls"]
    reasons = _call_checks(trace, calls, name)
    records, missing = _records(calls, name)
    reasons += missing
    if missing:
        return {}, reasons
    operations, _ = _operations(trace)
    units: dict[str | None, list[Any]] = defaultdict(list)
    for event in sorted(calls, key=lambda e: (e.started_at or "", e.event_id)):
        units[event.parent_id].append(event)
    later: list[Any] = []
    first_outputs: set[str] = set()
    for unit in units.values():
        seen: set[str] = set()
        outputs: set[str] = set()
        scopes = set()
        for index, event in enumerate(unit):
            record = records[event.event_id]
            op = operations.get(event.event_id, {})
            scopes.add(
                (
                    op.get("authorization_scope", {}).get("value"),
                    op.get("freshness_scope", {}).get("value"),
                )
            )
            output = record["output"]
            if index:
                later.append(event)
                items = output.get("items")
                # An empty result list adds nothing, like one already seen.
                if output["digest"] not in outputs and not (
                    items is not None and set(items) <= seen
                ):
                    reasons.append(
                        f"call {event.event_id} returned results earlier `{name}` calls had "
                        "not; the later round did work in this trace"
                    )
            else:
                first_outputs.add(output["digest"])
            outputs.add(output["digest"])
            seen |= {output["digest"], *output.get("items", ())}
        if len(scopes) > 1:
            reasons.append(
                f"`{name}` calls in one task ran under different authorization or freshness "
                "scopes, so equal results don't show the later call was redundant"
            )
    if not later:
        reasons.append(f"no task ran `{name}` more than once")
    # Dataflow: nothing outside the later round may consume a later call's output.
    later_ids = {event.event_id for event in later}
    later_outputs = {records[e.event_id]["output"]["digest"] for e in later} - first_outputs
    for event in trace.events:
        consumed = read_content(event.metadata)
        if (
            event.event_id not in later_ids
            and consumed is not None
            and "input" in consumed
            and consumed["input"]["digest"] in later_outputs
        ):
            reasons.append(
                f"`{event.name}` ({event.event_id}) consumed a later `{name}` call's output "
                "directly; switching the round off changes its input"
            )
    producers = _producers(trace, request, later_ids, records, reasons)
    evidence = {
        "basis": "content_fingerprint",
        "affected_spans": sorted(later_ids | {event.event_id for event in producers}),
        "later_calls": len(later),
        "calls": len(calls),
        "producers": sorted(event.event_id for event in producers),
        "predicted_savings": _savings([*later, *producers]),
    }
    return evidence, reasons


def _producers(trace, request, later_ids, records, reasons) -> list[Any]:
    """Declared steps the switch also skips; each may feed only the later round."""
    names = request.get("also_skips", [])
    if not isinstance(names, list) or not all(isinstance(n, str) for n in names):
        reasons.append("also_skips must be a list of span names")
        return []
    later_inputs = {records[event_id]["input"]["digest"] for event_id in later_ids}
    producers = []
    for name in names:
        calls = _calls(trace, name)
        reasons.extend(_call_checks(trace, calls, name))
        produced, missing = _records(calls, name)
        reasons.extend(missing)
        for event in calls:
            record = produced.get(event.event_id)
            if record is None:
                continue
            consumers = [
                other.event_id
                for other in trace.events
                if (other_record := read_content(other.metadata)) is not None
                and "input" in other_record
                and other_record["input"]["digest"] == record["output"]["digest"]
            ]
            if record["output"]["digest"] not in later_inputs or set(consumers) - later_ids:
                reasons.append(
                    f"`{name}` ({event.event_id}) feeds steps outside the later `"
                    f"{request['span_name']}` round; it can't be skipped with it"
                )
            producers.append(event)
    return producers


def _context_evidence(trace: Any, request: Mapping[str, Any]) -> tuple:
    reasons = []
    name = request["span_name"]
    calls = _calls(trace, name)
    if not calls:
        return {}, [f"the trace has no `{name}` calls"]
    reasons += _call_checks(trace, calls, name)
    ratio = trace.report().get("repeated_context_ratio")
    if not isinstance(ratio, int | float) or ratio <= 0:
        reasons.append("the trace shows no repeated context to remove")
    return {
        "basis": "repeated_context_ratio",
        "repeated_context_ratio": ratio,
        "affected_spans": [event.event_id for event in calls],
        "predicted_savings": {
            "basis": "estimate",
            "note": "only exact, unprotected duplicates are removed; the session measures tokens",
        },
        "protected": "kept: the adapter never removes a segment passed with protected=True",
    }, reasons


def _reuse_evidence(trace: Any, request: Mapping[str, Any], finding: Mapping) -> tuple:
    name = request["span_name"]
    calls = _calls(trace, name)
    if not calls:
        return {}, [f"the trace has no `{name}` calls"]
    reasons = _call_checks(trace, calls, name)
    observations = finding.get("observations") or {}
    if observations.get("recommended_action") != "test_request_local_reuse":
        reasons.append(
            "the finding doesn't show declared-safe identical calls; it recommends "
            f"{observations.get('recommended_action', 'nothing')!r}, not request-local reuse"
        )
    spans = set(finding.get("affected_spans") or [])
    if not spans or not spans <= {event.event_id for event in calls}:
        reasons.append(f"the finding's calls aren't `{name}` calls")
    return {
        "basis": "declared_reuse_key",
        "affected_spans": sorted(spans),
        "predicted_savings": _savings([e for e in calls if e.event_id in spans][1:]),
    }, reasons


# Proposing -----------------------------------------------------------------------------


def _propose(pass_id: str, repo: Path, request: Mapping[str, Any], trace: Any) -> dict:
    from agentloop.transformations import _propose_json_set

    switch, reasons = _switch(request)
    reasons += _declarations(pass_id, request)
    if trace is None:
        reasons.append("this pass needs the trace that recorded the finding")
    if reasons or switch is None:
        return _abstain(reasons)
    bound = request.get("finding")
    finding: Mapping[str, Any] = bound if isinstance(bound, Mapping) else {}
    if pass_id == "stage.skip_unchanged_check":  # nosec B105 - a pass id, not a password
        evidence, reasons = _unchanged_evidence(trace, request)
    elif pass_id == "stage.skip_redundant_retrieval":  # nosec B105 - a pass id, not a password
        evidence, reasons = _retrieval_evidence(trace, request)
    elif pass_id == "stage.deduplicate_context":  # nosec B105 - a pass id, not a password
        evidence, reasons = _context_evidence(trace, request)
    else:
        evidence, reasons = _reuse_evidence(trace, request, finding)
    if reasons:
        return _abstain(reasons)
    body = _propose_json_set(
        repo,
        {"file": switch["file"], "pointer": switch["pointer"],
         "expected": switch["from"], "value": switch["to"]},
        None,
    )  # fmt: skip
    if body["status"] != "proposed":
        return _abstain([f"the switch can't be changed: {r}" for r in body["reasons"]])
    body["evidence"] = {
        **evidence,
        "switch": switch,
        "declared_by_host": {
            key: request[key]
            for key in (
                "span_name",
                "role",
                "effect",
                "required",
                "compliance",
                "allow_skip",
                "when_skipped",
                "rounds",
                "freshness",
                "also_skips",
                "adapter",
                "protected_marked",
                "auth_scope",
                "data_version",
            )
            if key in request
        },  # fmt: skip
        "validation_obligations": list(_OBLIGATIONS),
        "measured": None,
    }
    return body


def _spec(pass_id: str, summary: str, applies_to: str, evidence: tuple[str, ...]) -> Any:
    from agentloop.transformations import PassSpec

    return PassSpec(
        pass_id=pass_id,
        version="1",
        kind="config",
        summary=summary,
        applies_to=frozenset({applies_to}),
        required_evidence=evidence,
        allowed_effects=SAFE_EFFECTS,
        objective="latency and cost of the stage's calls",
        validation="paired held-out replay with an independent task-quality scorer; "
        "never accepted from equal digests or estimated durations alone",
        rollback="discard the candidate worktree, or set the switch back to its 'from' value",
        propose=lambda repo, request, trace: _propose(pass_id, repo, request, trace),
    )


_COMMON = (
    "host-declared JSON switch whose current value matches",
    "declared effect none or read, not required, not compliance",
    "every call of the stage succeeded",
)


def stage_passes() -> list[Any]:
    return [
        _spec(
            "stage.skip_unchanged_check",
            "Switch off a verifier or rewriter that returned its input unchanged on every call.",
            "unchanged_output",
            (
                *_COMMON,
                "every call fingerprinted, every output equal to its input",
                "role verifier or rewriter, allow_skip, pass_input_through when skipped",
            ),
        ),  # fmt: skip
        _spec(
            "stage.skip_redundant_retrieval",
            "Switch off a later retrieval round that returned nothing new in any task.",
            "repeated_result",
            (
                *_COMMON,
                "every call fingerprinted, every later call adds no new result",
                "same authorization and freshness scope within a task, static or request freshness",
                "no other step consumes a later call's output; producers feed only that round",
                "role retriever and allow_skip",
            ),
        ),  # fmt: skip
        _spec(
            "stage.deduplicate_context",
            "Switch on exact deduplication of unprotected context segments.",
            "cache_context",
            (
                *_COMMON,
                "a measured repeated-context ratio",
                f"adapter {DEDUPLICATE_ADAPTER}, protected segments marked",
            ),
        ),  # fmt: skip
        _spec(
            "stage.request_local_reuse",
            "Switch on request-local reuse of a declared-safe tool's identical calls.",
            "parallelize_tools",
            (
                *_COMMON,
                "finding recommends request-local reuse of identical calls",
                f"adapter {REUSE_ADAPTER}, per-request authorization scope, keyed or static data",
            ),
        ),  # fmt: skip
    ]
