"""Scheduling and retry candidates bound to host-declared adapters (issue #439).

The schedule compiler (:mod:`agentloop.schedule_compiler`) and the retry passes
(:mod:`agentloop.retry_passes`) say what *could* change. These passes turn
their output into a reviewable candidate. Neither edits code: each changes
one value in a JSON config file that the host declares its adapter reads.

``schedule.concurrent_tools``
    ``parallelize_tools`` (when the finding recommends testing parallelism):
    raise the ``max_concurrency`` that the host passes to
    :class:`agentloop.tool_scheduling.ToolScheduler`. The candidate needs every
    sibling group of the declared tools to compile to a schedule from declared
    dependencies, effects and state keys; timing never implies independence.
    It keeps the scheduler's guarantees: results in serial order, bounded
    concurrency, cancellation, deadlines and the declared failure policy. It
    also requires that the declared rate limit admit the new concurrency and
    that tools which write are declared idempotent.
``retry.shadow_limits``
    ``add_schema_validation``, ``runaway_loop`` and ``tool_oscillation``:
    write :func:`agentloop.retry_passes.propose_limits` limits, in **shadow
    mode**, where the host's :func:`agentloop.loop_guards.loop_guard_policy`
    reads them. The pass never writes an enforcing policy and never touches
    one; enforcing is a separate, explicit host decision. Transport and
    semantic retries are legitimate and are kept.

Simulated gains are labelled as such. An optimization session measures the
schedule on held-out tasks and compares the measured gain with the simulation.
"""

from __future__ import annotations

from collections.abc import Mapping
from pathlib import Path
from typing import Any

SCHEDULER_ADAPTER = "agentloop.tool_scheduling.ToolScheduler"
GUARD_ADAPTER = "agentloop.loop_guards.loop_guard_policy"


def _abstain(reasons: list[str]) -> dict[str, Any]:
    from agentloop.transformations import _abstain as abstain

    return abstain(reasons)


def _json_set(repo: Path, switch: Mapping[str, Any], value: Any) -> dict[str, Any]:
    from agentloop.transformations import _propose_json_set

    body = _propose_json_set(
        repo,
        {"file": switch["file"], "pointer": switch["pointer"], "expected": switch["from"],
         "value": value},
        None,
    )  # fmt: skip
    if body["status"] != "proposed":
        return _abstain([f"the switch can't be changed: {r}" for r in body["reasons"]])
    return body


def _switch(request: Mapping[str, Any]) -> tuple[dict[str, Any] | None, list[str]]:
    switch = request.get("switch")
    if not isinstance(switch, Mapping) or not {"file", "pointer", "from"} <= set(switch):
        return None, [
            "declare the switch: {'file': 'agent.json', 'pointer': '/tools/max_concurrency', "
            "'from': 1, 'to': 4}"
        ]
    return dict(switch), []


# schedule.concurrent_tools -----------------------------------------------------------


def _schedule_declarations(request: Mapping[str, Any], switch: Mapping[str, Any]) -> list[str]:
    reasons = []
    if request.get("adapter") != SCHEDULER_ADAPTER:
        reasons.append(
            f"declare adapter: {SCHEDULER_ADAPTER!r}; its result order, cancellation, deadlines "
            "and failure policy are what this pass relies on"
        )
    names = request.get("tools")
    if not isinstance(names, list) or not names or not all(isinstance(n, str) for n in names):
        reasons.append("declare tools: the span names of the calls the scheduler runs")
    before, after = switch.get("from"), switch.get("to")
    if type(before) is not int or type(after) is not int or not 1 <= before < after <= 32:
        reasons.append("the switch must raise an integer concurrency, from 1..31 to at most 32")
    if request.get("on_error") not in {"stop", "continue_independent"}:
        reasons.append(
            "declare on_error: 'stop' (a failure cancels the rest) or 'continue_independent'"
        )
    if request.get("result_order") != "serial":
        reasons.append(
            "declare result_order: 'serial'; callers must receive results in the serial "
            "order whatever finishes first"
        )
    limit = request.get("rate_limit")
    allowed = limit.get("max_concurrent_calls") if isinstance(limit, Mapping) else None
    if type(allowed) is not int or allowed < 1:
        reasons.append(
            "declare rate_limit: {'max_concurrent_calls': N}, what the tools' provider accepts"
        )
    elif type(after) is int and after > allowed:
        reasons.append(
            f"the rate limit allows {allowed} concurrent calls, fewer than the proposed {after}"
        )
    return reasons


def _propose_schedule(repo: Path, request: Mapping[str, Any], trace: Any) -> dict[str, Any]:
    from agentloop.execution_ir import build_execution_ir
    from agentloop.schedule_compiler import compile_schedule

    switch, reasons = _switch(request)
    if switch is not None:
        reasons += _schedule_declarations(request, switch)
    if trace is None:
        reasons.append("this pass needs the trace that recorded the calls")
    bound = request.get("finding")
    finding: Mapping[str, Any] = bound if isinstance(bound, Mapping) else {}
    action = (finding.get("observations") or {}).get("recommended_action")
    if action is not None and action != "test_parallelization":
        reasons.append(f"the finding recommends {action!r}, not testing parallelism")
    if reasons or switch is None:
        return _abstain(reasons)
    capacity = None
    if "resource_limits" in request:
        from agentloop.constrained_passes import capacity_ceiling

        try:
            capacity = capacity_ceiling(request["resource_limits"], request["tools"])
        except (TypeError, ValueError) as exc:
            return _abstain([str(exc)])
        if switch["to"] > capacity["ceiling"]:
            return _abstain(
                [f"reserved resource capacity limits concurrency to {capacity['ceiling']}"]
            )
    names = set(request["tools"])
    ir = build_execution_ir(trace)
    operations = {op["id"]: op for op in ir["operations"]}
    events = {event.event_id: event for event in trace.events}
    compiled = compile_schedule(ir, max_concurrency=switch["to"])
    groups = [
        group
        for group in compiled["groups"]
        if names & {events[op].name for op in group["operations"] if op in events}
    ]
    if not groups:
        return _abstain(["no group of the declared tools ran more than one call under one parent"])
    for group in groups:
        members = group["operations"]
        strangers = sorted({events[op].name for op in members if events[op].name not in names})
        if strangers:
            reasons.append(
                f"group {group['parent']} also runs undeclared tools ({', '.join(strangers)})"
            )
        if group["status"] == "abstained":
            reasons.extend(f"group {group['parent']}: {r}" for r in group["reasons"])
        elif group["status"] == "no_gain":
            reasons.append(f"group {group['parent']}: nothing to overlap")
        for op in members:
            event = events[op]
            if event.status != "ok":
                reasons.append(
                    f"call {op} ({event.name}) failed or timed out; with calls running together "
                    "its failure would reach siblings that already started"
                )
            operation = operations.get(op, {})
            if operation.get("effect", {}).get("value") == "write" and (
                operation.get("idempotent", {}).get("value") is not True
            ):
                reasons.append(
                    f"call {op} ({event.name}) writes and isn't declared idempotent; a "
                    "cancelled concurrent group could leave a partial write"
                )
    if reasons:
        return _abstain(reasons)
    body = _json_set(repo, switch, switch["to"])
    if body["status"] != "proposed":
        return body
    observed = sum(group["observed_ms"] for group in groups)
    predicted = sum(group["predicted_ms"] for group in groups)
    elapsed = float(getattr(trace, "elapsed_ms", 0) or 0)
    body["evidence"] = {
        "basis": "declared dependencies, effects and state keys",
        "affected_spans": sorted(op for group in groups for op in group["operations"]),
        "groups": [
            {
                key: group[key]
                for key in (
                    "parent",
                    "plan_hash",
                    "serial_order",
                    "effective_dependencies",
                    "resource_conflicts",
                    "observed_ms",
                    "predicted_ms",
                    "critical_path_ms",
                )
            }
            for group in groups
        ],  # fmt: skip
        "predicted_savings": {
            "basis": "simulated",
            "observed_ms": round(observed, 3),
            "predicted_ms": round(predicted, 3),
            "gain_ms": round(observed - predicted, 3),
            "gain_pct_of_run": round((observed - predicted) / elapsed * 100, 3)
            if elapsed > 0
            else None,
        },
        "preserved": [
            "results are returned in serial order",
            f"at most {switch['to']} calls run at once",
            f"on_error: {request['on_error']}",
            "cancellation and deadlines from ToolScheduler.execute",
            "no retries are added",
        ],
        "switch": switch,
        "measured": None,
        "validation_obligations": [
            "every held-out run completes with independent quality; a faster but incomplete "
            "run fails",
            "measure serial and concurrent runtime on the same frozen tasks and compare the "
            "measured gain with the simulation",
        ],
    }
    if capacity is not None:
        body["evidence"]["resource_capacity"] = capacity
    return body


# retry.shadow_limits -------------------------------------------------------------------


def _propose_shadow_limits(repo: Path, request: Mapping[str, Any], trace: Any) -> dict:
    from agentloop.retry_passes import classify_retries, propose_limits

    switch, reasons = _switch(request)
    if request.get("mode") != "shadow":
        reasons.append(
            "this pass only writes shadow limits; enforcing them is a separate, explicit "
            "host decision. Declare mode: 'shadow'"
        )
    if request.get("adapter") != GUARD_ADAPTER:
        reasons.append(f"declare adapter: {GUARD_ADAPTER!r}, the policy that reads the limits")
    if switch is not None:
        current = switch.get("from")
        if isinstance(current, Mapping) and current.get("mode") != "shadow":
            reasons.append(
                "the current guard isn't in shadow mode; the pass never changes an enforcing policy"
            )
        elif current is not None and not isinstance(current, Mapping):
            reasons.append("the switch's current value must be null or a shadow guard object")
    completed = request.get("completed")
    if not isinstance(completed, bool):
        reasons.append("declare completed: whether the run met its completion contract")
    if trace is None:
        reasons.append("this pass needs the trace that recorded the retries")
    if reasons or switch is None:
        return _abstain(reasons)
    proposal = propose_limits([{"trace": trace, "completed": completed}])
    if proposal["status"] != "candidate":
        unsafe = proposal.get("unsafe_retries") or []
        return _abstain(
            list(proposal["reasons"])
            + [f"retries of {step} repeat a call not declared idempotent, so each may repeat a "
               "side effect; review them, this pass doesn't bound them" for step in unsafe]
        )  # fmt: skip
    retries = classify_retries(trace)
    value = {"mode": "shadow", **proposal["limits"]}
    body = _json_set(repo, switch, value)
    if body["status"] != "proposed":
        return body
    body["evidence"] = {
        "mode": "shadow",
        "basis": "recorded retries and loops",
        "limits": proposal["limits"],
        "why": proposal["reasons"],
        "retry_groups": [
            {key: group.get(key) for key in ("step", "attempts", "cause", "verdict", "reasons")}
            for group in retries["groups"]
        ],
        "kept_legitimate": [
            group["step"] for group in retries["groups"] if group["verdict"] == "legitimate"
        ],
        "unsafe_retries": proposal["unsafe_retries"],
        "affected_spans": sorted(
            {span for group in retries["groups"] for span in group["attempts"]}
        ),
        "predicted_savings": {
            "basis": "estimate",
            "candidate_retry_ms": retries["summary"]["candidate_retry_ms"],
            "note": "nothing changes in shadow mode; the guard only records what it would stop",
        },
        "enforcement": "not proposed; enforcing a guard is the host's decision",
        "switch": switch,
        "measured": None,
        "validation_obligations": [
            "replay the limits on every recorded run; none that completed may be stopped",
            "run in shadow mode and review what the guard would stop before enforcing it",
        ],
    }
    return body


def plan_passes() -> list[Any]:
    from agentloop.transformations import PassSpec

    return [
        PassSpec(
            pass_id="schedule.concurrent_tools",  # nosec B106 - a pass id, not a password
            version="1",
            kind="config",
            summary="Raise ToolScheduler concurrency for tools with declared independent calls.",
            applies_to=frozenset({"parallelize_tools"}),
            required_evidence=(
                "every sibling group compiles from declared dependencies, effects and state keys",
                "no failed call, no non-idempotent write",
                "declared adapter, serial result order, failure policy and rate limit",
            ),
            allowed_effects=frozenset({"none", "read", "write"}),
            objective="wall-clock time of independent tool calls",
            validation="paired held-out runs with completion and quality gates; the measured "
            "gain is compared with the simulation",
            rollback="discard the candidate worktree, or set the concurrency back",
            propose=_propose_schedule,
        ),
        PassSpec(
            pass_id="retry.shadow_limits",  # nosec B106 - a pass id, not a password
            version="1",
            kind="config",
            summary="Write retry and loop limits for a shadow-mode guard; never enforce them.",
            applies_to=frozenset({"add_schema_validation", "runaway_loop", "tool_oscillation"}),
            required_evidence=(
                "wasteful schema or tool retries, identical calls or oscillation",
                "a run that completed, so limits have a safe lower bound",
                "the current guard is absent or in shadow mode",
            ),
            allowed_effects=frozenset({"none", "read", "write", "external"}),
            objective="retries and repeated calls that don't help",
            validation="replay on recorded runs, then review shadow decisions before enforcing",
            rollback="discard the candidate worktree, or set the guard value back",
            propose=_propose_shadow_limits,
        ),
    ]
