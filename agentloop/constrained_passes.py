"""Reversible configuration trials for existing batch and routing adapters."""

from __future__ import annotations

import math
import re
from collections import defaultdict
from collections.abc import Mapping, Sequence
from dataclasses import asdict
from decimal import Decimal
from pathlib import Path
from typing import Any

from agentloop.batch_experiments import BatchConstraints
from agentloop.execution_ir import build_execution_ir
from agentloop.experiment_types import fingerprint
from agentloop.plan_passes import _abstain, _json_set, _switch
from agentloop.routing_types import ModelCapabilities, ModelIdentity, RoutingConfig
from agentloop.tracer import AgentTrace

BATCH_PASS = "batch.read_only_tools"  # nosec B105 - registered transformation ID
ROUTE_PASS = "route.bounded_escalation"  # nosec B105 - registered transformation ID
BATCH_ADAPTER = "agentloop.batch_experiments.batching_experiment_runner"
ROUTE_ADAPTER = "agentloop.model_routing.ModelRouter"
_LABEL = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}")
_SHA = re.compile(r"[a-f0-9]{64}")


class _PassInputError(ValueError):
    pass


def _need(condition: bool, reason: str) -> None:
    if not condition:
        raise _PassInputError(reason)


def _label(value: Any) -> bool:
    return isinstance(value, str) and bool(_LABEL.fullmatch(value))


def _number(value: Any, top: float) -> bool:
    return type(value) in (int, float) and 0 <= value <= top and math.isfinite(value)


def capacity_ceiling(limits: Mapping[str, Any], tool_names: Sequence[str]) -> dict[str, Any]:
    """Use a conservative global concurrency cap from a host's reserved pool slots."""
    _need(
        isinstance(limits, Mapping)
        and limits.keys() == {"reservation_ref", "pools", "per_tool"}
        and _label(limits["reservation_ref"]),
        "resource limits need a reservation reference, exact pool slots and per-tool demands",
    )
    pools, demands = limits["pools"], limits["per_tool"]
    _need(
        isinstance(pools, dict) and 0 < len(pools) <= 16
        and all(_label(name) and type(count) is int and 1 <= count <= 1024
                for name, count in pools.items()),
        "reserved pool capacity must use bounded positive slot counts",
    )  # fmt: skip
    _need(isinstance(demands, dict) and len(demands) <= 64
          and demands.keys() == set(tool_names),
          "resource limits must describe every declared tool exactly once")  # fmt: skip
    maxima = dict.fromkeys(pools, 0)
    for tool_name, needs in demands.items():
        _need(
            isinstance(needs, dict)
            and 0 < len(needs) <= len(pools)
            and needs.keys() <= pools.keys(),
            f"{tool_name}: declare known resource pools",
        )
        for name, slots in needs.items():
            _need(type(slots) is int and 1 <= slots <= pools[name],
                  f"{tool_name}: demand exceeds the reservation for {name}")  # fmt: skip
            maxima[name] = max(maxima[name], slots)
    by_pool = {name: pools[name] // value for name, value in maxima.items() if value}
    return {
        "reservation_ref": limits["reservation_ref"],
        "basis": "declared reserved slots and maximum per-tool demand",
        "ceilings_by_pool": by_pool,
        "ceiling": min(by_pool.values()),
    }


def _spans(trace, request):
    name = request.get("span_name")
    _need(_label(name), "declare the exact span name of the controlled stage")
    _need(isinstance(trace, AgentTrace) and len(trace.events) <= 2_048,
          "a bounded native trace is required")  # fmt: skip
    events = [event for event in trace.events if event.name == name]
    _need(bool(events) and all(event.status == "ok" for event in events),
          f"{name}: affected calls must be present and completed")  # fmt: skip
    binding = request.get("finding", {})
    affected = binding.get("affected_spans") if isinstance(binding, Mapping) else None
    if affected is not None:
        _need(
            isinstance(affected, list)
            and set(affected) <= {event.event_id for event in events}
            and bool(affected),
            "the bound finding does not match the declared stage calls",
        )
    return events


def _config_trial(repo, request, trace, *, adapter, checks):
    switch, reasons = _switch(request)
    if switch is None:
        return _abstain(reasons)
    if request.get("adapter") != adapter:
        return _abstain([f"declare the supported adapter {adapter}"])
    try:
        evidence = checks(request, trace, switch)
    except _PassInputError as exc:
        return _abstain([str(exc)])
    except (AttributeError, KeyError, TypeError, ValueError):
        return _abstain(["invalid native adapter configuration or evidence"])
    body = _json_set(repo, switch, switch["to"])
    if body["status"] == "proposed":
        body["evidence"] = {
            **evidence,
            "switch": switch,
            "adapter": adapter,
            "measured": None,
        }
    return body


def _batch_constraints(request, trace, switch):
    events = _spans(trace, request)
    before, after = switch["from"], switch["to"]
    _need(type(before) is int and type(after) is int and 1 <= before < after,
          "batch size must be a bounded integer increase")  # fmt: skip
    case_policy = request.get("on_item_failure")
    _need(
        case_policy in ("fail_task", "return_partial"), "declare the unchanged item failure policy"
    )
    raw = request.get("constraints")
    _need(
        isinstance(raw, dict) and "batch_size" not in raw,
        "declare the batch adapter's provider bounds",
    )
    try:
        constraints = BatchConstraints(batch_size=after, **raw)
    except (TypeError, ValueError) as exc:
        raise _PassInputError(f"invalid batch adapter limits ({exc})") from exc
    _need(constraints.provider_max_payload_bytes <= 32_000_000,
          "this pass supports provider payload bounds up to 32 MB")  # fmt: skip
    if constraints.provider_max_input_tokens is not None:
        _need(
            _label(request.get("counter_ref")), "token-constrained batching needs an exact counter"
        )
    ir = build_execution_ir(trace)
    operations = {op["id"]: op for op in ir["operations"]}
    flagged = {item["operation"] for item in ir["unsupported"]}
    scopes: dict[str, set[tuple[str, str]]] = defaultdict(set)
    counts: dict[str, int] = defaultdict(int)
    spanning = {event.event_id for event in events}
    parent_ids = {event.parent_id for event in trace.events}
    for event in events:
        op = operations[event.event_id]
        _need(
            event.parent_id is not None and event.event_id not in parent_ids
            and event.event_id not in flagged
            and op["effect"]["basis"] == "declared"
            and op["effect"]["value"] in ("none", "read")
            and op["idempotent"]["value"] is True,
            f"{event.event_id}: batching needs a declared idempotent read-only leaf",
        )  # fmt: skip
        deps = op["depends_on"]
        _need(
            deps["basis"] == "declared" and not (set(deps["value"]) & spanning),
            f"{event.event_id}: batch items need declared independence from one another",
        )
        authorization = op["authorization_scope"]
        freshness = op["freshness_scope"]
        _need(
            authorization["basis"] == freshness["basis"] == "declared"
            and _label(authorization["value"])
            and _label(freshness["value"]),
            f"{event.event_id}: batch authorization and data freshness must be declared",
        )
        scopes[event.parent_id].add((authorization["value"], freshness["value"]))
        counts[event.parent_id] += 1
    _need(all(len(scope) == 1 for scope in scopes.values()),
          "batch items in one parent have mixed authorization or freshness")  # fmt: skip
    _need(
        any(count > before for count in counts.values()),
        "the trace shows no additional items to batch",
    )
    _need(all(count <= constraints.max_items for count in counts.values()),
          "the observed group exceeds the declared item bound")  # fmt: skip
    _need(all((count + after - 1) // after <= constraints.max_batches for count in counts.values()),
          "the observed group exceeds the declared batch count")  # fmt: skip
    return {
        "affected_spans": sorted(spanning),
        "group_item_counts": dict(sorted(counts.items())),
        "constraints": asdict(constraints),
        "on_item_failure": case_policy,
        "counter_ref": request.get("counter_ref"),
        "basis": "declared batch limits and observed compatible call groups",
        "validation_obligations": [
            "pair fresh held-out runs and verify exact per-item output and failure cardinality",
            "verify item cancellation, request and data isolation, and provider payload guards",
            "measure runtime and known costs including batch setup and partial failures",
        ],
    }


def _route_config(raw):
    _need(isinstance(raw, dict), "the switch must contain a complete native route configuration")
    config = dict(raw)
    for name in ("original", "target"):
        config[name] = ModelIdentity(**config[name])
    for name in ("allowlist", "fallbacks"):
        if name in config:
            config[name] = tuple(ModelIdentity(**row) for row in config[name])
    try:
        return RoutingConfig(**config)
    except (TypeError, ValueError) as exc:
        raise _PassInputError(f"invalid native route configuration ({exc})") from exc


def _route_quality(request, config):
    quality = request.get("quality")
    floor = request.get("quality_floor")
    _need(_number(floor, 1), "declare an absolute output quality floor")
    _need(
        isinstance(quality, dict) and quality.get("basis") == "host_independent"
        and quality.get("reference") == config.quality_ref
        and quality.get("branch_id") == config.branch_id
        and quality.get("original") == config.original.to_dict()
        and quality.get("target") == config.target.to_dict()
        and isinstance(quality.get("scorer_sha256"), str)
        and bool(_SHA.fullmatch(quality["scorer_sha256"])),
        "the independent scorer evidence must bind the exact branch, models and review reference",
    )  # fmt: skip
    cases = quality.get("cases")
    _need(
        isinstance(cases, list) and 2 <= len(cases) <= 256,
        "route needs 2 to 256 paired quality cases",
    )
    checked = set()
    for row in cases:
        _need(
            isinstance(row, dict) and _label(row.get("id")) and row["id"] not in checked
            and row.get("baseline_complete") is True and row.get("candidate_complete") is True
            and _number(row.get("baseline_score"), 1)
            and _number(row.get("candidate_score"), 1),
            "route quality cases must be distinct, paired, completed and independently scored",
        )  # fmt: skip
        _need(row["candidate_score"] >= max(floor, row["baseline_score"]),
              f"route quality is below its floor or paired baseline in {row['id']}")  # fmt: skip
        checked.add(row["id"])
    return {"cases": len(checked), "floor": floor, "quality_receipt_sha256": fingerprint(quality)}


def _route_limits(request, config):
    catalog = request.get("models")
    budget = request.get("budget_usd")
    _need(
        isinstance(catalog, list) and 2 <= len(catalog) <= 32,
        "declare a bounded available model catalog",
    )
    _need(_number(budget, 1_000_000), "route budget needs a known maximum cost")
    available = {}
    for entry in catalog:
        identity = ModelIdentity(**entry["identity"])
        _need(identity not in available, "route model catalog has duplicate identities")
        available[identity] = entry
    cost = {}
    capabilities = {}
    for identity in (config.target, config.original):
        entry = available.get(identity)
        if entry is None or entry.get("available") is not True:
            raise _PassInputError(f"{identity.model}: route endpoint is unavailable")
        amount = entry.get("max_attempt_cost_usd")
        _need(_number(amount, 1_000_000), f"{identity.model}: maximum attempt cost is unknown")
        cost[identity] = Decimal(str(amount))
        capabilities[identity] = ModelCapabilities(**entry["capabilities"])
    target, original = capabilities[config.target], capabilities[config.original]
    _need(
        target.adapter == original.adapter
        and target.context_window >= original.context_window
        and set(original.parameters) <= set(target.parameters)
        and set(original.modalities) <= set(target.modalities)
        and set(original.output_modes) <= set(target.output_modes)
        and (not original.streaming or target.streaming)
        and (not original.tool_calling or target.tool_calling),
        "target capability is below the original declared capability",
    )
    total = cost[config.target] + cost[config.original]
    _need(
        total <= Decimal(str(budget)),
        "budget must cover the target and the original-model fallback",
    )
    _need(
        cost[config.target] < cost[config.original],
        "the proposed target has no lower declared cost ceiling",
    )
    return {
        "max_total_attempt_cost_usd": float(total),
        "budget_usd": budget,
        "cost_basis": "host-declared attempt bounds",
        "capability_references": [target.reference, original.reference],
    }


def _route_preconditions(request, trace, switch):
    events = _spans(trace, request)
    before, after = _route_config(switch["from"]), _route_config(switch["to"])
    _need(
        before.original == before.target == after.original
        and before.branch_id == after.branch_id
        and before.route_id == after.route_id
        and not after.allow_cross_provider
        and after.fallbacks == (after.original,)
        and bool(after.fallback_on)
        and after.on_unsupported == "original",
        "pin the original route and retain it as the only fallback for the same branch",
    )
    _need(all(
        event.operation_kind == "model" and event.model == after.original.model
        and event.metadata.get("provider") == after.original.provider
        and event.metadata.get("route_branch") == after.branch_id
        for event in events
    ), "traced model calls do not match the original provider, model and branch")  # fmt: skip
    quality = _route_quality(request, after)
    limits = _route_limits(request, after)
    return {
        "basis": "host route capability, budget and independent paired quality evidence",
        "affected_spans": sorted(event.event_id for event in events),
        **quality,
        **limits,
        "validation_obligations": [
            "independently check all held-out outputs, required tools and response contracts",
            "include fallback attempts and their costs and failed or cancelled runs",
            "check that the actual target and original fallback match the approved route",
        ],
    }


def _batch(repo: Path, request: Mapping[str, Any], trace: Any) -> dict[str, Any]:
    return _config_trial(repo, request, trace, adapter=BATCH_ADAPTER, checks=_batch_constraints)


def _route(repo: Path, request: Mapping[str, Any], trace: Any) -> dict[str, Any]:
    return _config_trial(repo, request, trace, adapter=ROUTE_ADAPTER, checks=_route_preconditions)


def constrained_passes():
    from agentloop.transformations import PassSpec

    rollback = "discard the candidate worktree or restore the reviewed configuration value"
    return [
        PassSpec(
            pass_id=BATCH_PASS,
            version="1",
            kind="config",
            summary="Increase batch size for a scoped idempotent read-only stage.",
            applies_to=frozenset({"batch_model_calls", "parallelize_tools"}),
            required_evidence=(
                "declared independent items",
                "same authorization and freshness",
                "provider constraints and frozen item failure policy",
            ),
            allowed_effects=frozenset({"none", "read"}),
            objective="runtime and known cost with per-item outcomes preserved",
            validation="paired held-out item quality, complete mapping, effects and budget",
            rollback=rollback,
            propose=_batch,
        ),  # fmt: skip
        PassSpec(
            pass_id=ROUTE_PASS,
            version="1",
            kind="config",
            summary="Trial a bounded lower-cost route with the original model as fallback.",
            applies_to=frozenset({"route_to_smaller_model"}),
            required_evidence=(
                "independent paired quality",
                "native route capability and cost bounds",
                "available original fallback",
            ),
            allowed_effects=frozenset({"read"}),
            objective="known model cost with the same quality and capabilities",
            validation="held-out response quality, escalation, completion and measured cost",
            rollback=rollback,
            propose=_route,
        ),  # fmt: skip
    ]
