"""Counterfactual estimates for explicitly modeled tool pools and service regimes."""

from __future__ import annotations

import math
import re
from collections import Counter, deque
from collections.abc import Mapping, Sequence
from dataclasses import asdict, dataclass
from typing import Any, Literal

from agentloop.execution_ir import IR_SCHEMA, build_execution_ir
from agentloop.experiment_types import fingerprint
from agentloop.resource_effects import ResourceEffectError, ResourceGuard, resource_obligations
from agentloop.resource_profile import SCHEMA as PROFILE_SCHEMA
from agentloop.resource_profile import SCOPE_KEY
from agentloop.schedule_compiler import compile_schedule
from agentloop.tracer import AgentTrace

SCHEMA = "agentloop.contention_estimate/v1"
_MAX_JOBS = 64
_MAX_POOLS = 16
_MAX_SCENARIOS = 16
_LABEL = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}")
_MAX_MS = 3_600_000


class ContentionError(ValueError):
    """A contention model is outside its bounds or missing a required parameter."""


def _check(condition: bool, message: str) -> None:
    if not condition:
        raise ContentionError(message)


def _label(value: Any) -> bool:
    return isinstance(value, str) and bool(_LABEL.fullmatch(value))


@dataclass(frozen=True)
class Parameter:
    value: float | None
    provenance: Literal["observed", "declared", "estimated", "unknown"]
    reference: str

    def __post_init__(self) -> None:
        _check(_label(self.reference), "parameter needs a bounded provenance reference")
        _check(
            self.provenance in ("observed", "declared", "estimated", "unknown"),
            "unknown parameter provenance",
        )
        _check(
            (self.provenance == "unknown" and self.value is None)
            or (self.provenance != "unknown"
                and self.value is not None
                and type(self.value) in (int, float)
                and 0 <= self.value <= _MAX_MS
                and math.isfinite(self.value)),
            "parameter must be finite and nonnegative, or explicitly unknown",
        )  # fmt: skip

    def known(self, label: str) -> float:
        if self.value is None:
            raise ContentionError(f"{label} is unknown ({self.reference})")
        return self.value


_ZERO = Parameter(0, "declared", "no-additional-delay")
_ONE = Parameter(1, "declared", "single-item-dispatch")


@dataclass(frozen=True)
class RateLimit:
    starts: Parameter
    interval_ms: Parameter


@dataclass(frozen=True)
class Pool:
    kind: Literal["worker", "provider", "cpu", "gpu"]
    slots: Parameter
    rate_limit: RateLimit | None = None


@dataclass(frozen=True)
class OperationDemand:
    slots: Mapping[str, int]
    release_ms: Parameter = _ZERO
    batch_items: int = 1


@dataclass(frozen=True)
class ContentionScenario:
    name: str
    regime: Literal["cold", "warm"]
    max_in_flight: Parameter
    pools: Mapping[str, Pool]
    service_ms: Mapping[str, Parameter]
    dispatch_ms: Parameter = _ZERO
    max_batch_items: Parameter = _ONE


def _count(parameter: Parameter, label: str, upper: int) -> int:
    value = parameter.known(label)
    _check(value == int(value) and 1 <= value <= upper, f"{label} exceeds its supported bound")
    return int(value)


def _resolve(scenario, order, demands):
    _check(_label(scenario.name), "scenario requires an opaque name")
    _check(scenario.regime in ("cold", "warm"), "declare a cold or warm service regime")
    _check(0 < len(scenario.pools) <= _MAX_POOLS, "scenario needs bounded resource pools")
    _check(scenario.service_ms.keys() == set(order), "scenario needs a service time for every tool")
    slots, rates = {}, {}
    for name, pool in scenario.pools.items():
        _check(_label(name), "invalid pool name")
        _check(pool.kind in ("worker", "provider", "cpu", "gpu"), f"{name}: unknown pool kind")
        slots[name] = _count(pool.slots, f"{name} capacity", 64)
        if pool.rate_limit is not None:
            starts = _count(pool.rate_limit.starts, f"{name} admission count", _MAX_JOBS)
            window = pool.rate_limit.interval_ms.known(f"{name} admission interval")
            _check(window > 0, f"{name} admission interval must be positive")
            rates[name] = (starts, window)
    max_batch = _count(scenario.max_batch_items, "batch item limit", 256)
    for name in order:
        demand = demands[name]
        _check(
            type(demand.batch_items) is int and 1 <= demand.batch_items <= max_batch,
            f"{name}: declared batch exceeds the scenario limit",
        )
        _check(
            0 < len(demand.slots) <= _MAX_POOLS and demand.slots.keys() <= slots.keys(),
            f"{name}: resource demands must name known pools",
        )
        for pool_name, needed in demand.slots.items():
            _check(
                type(needed) is int and 1 <= needed <= slots[pool_name],
                f"{name}: demand exceeds {pool_name} capacity",
            )
    return (
        slots,
        rates,
        _count(scenario.max_in_flight, "maximum in-flight operations", 32),
        scenario.dispatch_ms.known("dispatch service time"),
        {name: scenario.service_ms[name].known(f"{name} service duration") for name in order},
        {name: demands[name].release_ms.known(f"{name} release time") for name in order},
    )


def _simulate(group, scenario, demands):
    order, deps = group["serial_order"], group["effective_dependencies"]
    slots, rates, concurrency, dispatch, service, release = _resolve(scenario, order, demands)
    used: Counter[str] = Counter()
    peak: Counter[str] = Counter()
    blocked: Counter[str] = Counter()
    admitted: dict[str, deque[float]] = {name: deque() for name in rates}
    pending = dict.fromkeys(order)
    running: dict[str, float] = {}
    completed: dict[str, float] = {}
    records = {}
    clock = next_dispatch = 0.0
    while pending or running:
        for name in list(running):
            if running[name] <= clock:
                completed[name] = running.pop(name)
                used.subtract(demands[name].slots)
        if not pending and not running:
            break
        wake = []
        for pool, starts in admitted.items():
            _, window = rates[pool]
            while starts and starts[0] + window <= clock:
                starts.popleft()
        for name in list(pending):
            if not all(dep in completed for dep in deps[name]):
                continue
            ready_at = max(release[name], max((completed[dep] for dep in deps[name]), default=0.0))
            if ready_at > clock:
                wake.append(ready_at)
                continue
            if len(running) >= concurrency or next_dispatch > clock:
                if next_dispatch > clock:
                    wake.append(next_dispatch)
                blocked["dispatch_or_in_flight"] += 1
                continue
            pools = demands[name].slots
            shortages = [pool for pool, need in pools.items() if used[pool] + need > slots[pool]]
            delayed = [
                pool for pool in pools if pool in rates and len(admitted[pool]) >= rates[pool][0]
            ]
            for pool in delayed:
                wake.append(admitted[pool][0] + rates[pool][1])
            if shortages or delayed:
                blocked.update(f"capacity:{name}" for name in shortages)
                blocked.update(f"rate:{name}" for name in delayed)
                continue
            del pending[name]
            used.update(pools)
            for pool in pools:
                peak[pool] = max(peak[pool], used[pool])
                if pool in admitted:
                    admitted[pool].append(clock)
            next_dispatch = clock + dispatch
            finish = next_dispatch + service[name]
            running[name] = finish
            records[name] = {
                "ready_ms": round(ready_at, 6),
                "admitted_ms": round(clock, 6),
                "finish_ms": round(finish, 6),
                "queue_ms": round(clock - ready_at, 6),
                "dispatch_ms": dispatch,
                "service_ms": service[name],
            }
        wake.extend(running.values())
        _check(
            bool(wake),
            "model cannot advance because an operation's dependencies or pools are blocked",
        )
        clock = min(wake)
    return {
        "status": "simulated",
        "regime": scenario.regime,
        "elapsed_ms": round(max(completed.values()), 6),
        "queue_ms": round(sum(row["queue_ms"] for row in records.values()), 6),
        "blocked_decisions": dict(blocked),
        "peak_slots_by_pool": dict(peak),
        "operations": records,
    }


def _profile_binding(profile, trace):
    if profile is None:
        return None
    _check(
        isinstance(trace, AgentTrace)
        and trace.metadata.get(SCOPE_KEY) is not None
        and profile.get("schema") == PROFILE_SCHEMA
        and profile.get("scope") == trace.metadata[SCOPE_KEY],
        "telemetry and native trace scopes differ",
    )
    digest = profile.get("profile_sha256")
    _check(
        digest == fingerprint({k: v for k, v in profile.items() if k != "profile_sha256"}),
        "the telemetry profile hash differs",
    )
    _check(
        any(row["ref"]["trace"] == trace.run_id for row in profile["spans"]),
        "the telemetry profile has no native window for this trace",
    )
    return digest


def _scenario_parameters(scenario: ContentionScenario) -> dict[str, Any]:
    _check(
        len(scenario.pools) <= _MAX_POOLS and len(scenario.service_ms) <= _MAX_JOBS,
        "scenario contains too many pools or operation measurements",
    )
    return asdict(scenario)


def estimate_contention(
    source: AgentTrace | Mapping[str, Any],
    *,
    parent: str | None,
    demands: Mapping[str, OperationDemand],
    baseline: ContentionScenario,
    candidates: Sequence[ContentionScenario],
    telemetry: Mapping[str, Any] | None = None,
    effect_guard: ResourceGuard | None = None,
) -> dict[str, Any]:
    """Compare named input scenarios on one native eligible tool group."""
    result: dict[str, Any] = {
        "schema": SCHEMA,
        "status": "abstained",
        "basis": "simulated",
        "requires_empirical_acceptance": True,
        "parent": parent,
        "baseline": None,
        "scenarios": [],
    }
    try:
        _check(0 < len(candidates) <= _MAX_SCENARIOS, "provide 1 to 16 candidate scenarios")
        names = [baseline.name, *(scenario.name for scenario in candidates)]
        _check(all(_label(name) for name in names) and len(set(names)) == len(names),
               "scenario names must be distinct opaque IDs")  # fmt: skip
        _check(
            len(demands) <= _MAX_JOBS
            and (
                len(source.events) if isinstance(source, AgentTrace) else len(source["operations"])
            )
            <= 512,
            "contention estimation needs a bounded native execution IR",
        )
        ir = build_execution_ir(source) if isinstance(source, AgentTrace) else source
        _check(ir.get("schema") == IR_SCHEMA, "unsupported execution IR version")
        group = next(
            (
                row
                for row in compile_schedule(ir, max_concurrency=1)["groups"]
                if row["parent"] == parent
            ),
            None,
        )
        if group is None:
            raise ContentionError("no native sibling tool group matches the selected parent")
        if group["status"] not in ("candidate", "no_gain"):
            raise ContentionError(f"native schedule abstained: {group['reasons'][0]}")
        _check(
            set(demands) == set(group["operations"]), "each native operation needs explicit demands"
        )
        result["ir_sha256"] = fingerprint(ir)
        result["native_plan_sha256"] = group["plan_hash"]
        result["telemetry_sha256"] = _profile_binding(telemetry, source)
        result["resource_effects_sha256"] = None
        if effect_guard is not None:
            if not isinstance(source, AgentTrace):
                raise ContentionError("effect guard requires the native trace")
            effects = resource_obligations(effect_guard, source, group["serial_order"], "schedule")
            result["resource_effects_sha256"] = effects["receipt_sha256"]
            if not effects["eligible"]:
                raise ContentionError(f"resource effects block scheduling: {effects['reasons'][0]}")
        original = _simulate(group, baseline, demands)
        result["baseline"] = {"scenario": baseline.name, **original}
        parameters = {
            "baseline": _scenario_parameters(baseline),
            "candidates": [_scenario_parameters(candidate) for candidate in candidates],
            "demands": {name: asdict(demand) for name, demand in demands.items()},
        }
        result["parameters"] = parameters
        result["parameters_sha256"] = fingerprint(parameters)
        legacy = {1: group}
        gains = []
        for candidate in candidates:
            try:
                scenario = _simulate(group, candidate, demands)
                gain = round(original["elapsed_ms"] - scenario["elapsed_ms"], 6)
                parallelism = _count(candidate.max_in_flight, "legacy concurrency", 32)
                if parallelism not in legacy:
                    legacy[parallelism] = next(
                        row
                        for row in compile_schedule(ir, max_concurrency=parallelism)["groups"]
                        if row["parent"] == parent
                    )
                native = legacy[parallelism]
                result["scenarios"].append({
                    "scenario": candidate.name, **scenario, "gain_ms": gain,
                    "legacy_unconstrained": {
                        "evidence": "simulated",
                        "observed_group_ms": native["observed_ms"],
                        "candidate_group_ms": native["predicted_ms"],
                        "critical_path_ms": native["critical_path_ms"],
                        "gain_ms": round(native["observed_ms"] - native["predicted_ms"], 6),
                    },
                })  # fmt: skip
                gains.append(gain)
            except ContentionError as exc:
                result["scenarios"].append(
                    {"scenario": candidate.name, "status": "abstained", "reason": str(exc)}
                )
        if gains:
            result["status"] = "available" if len(gains) == len(candidates) else "partial"
            result["scenario_gain_range_ms"] = [min(gains), max(gains)]
            result["uncertainty"] = "range across specified scenarios; no confidence level"
    except (ContentionError, ResourceEffectError) as exc:
        result["reason"] = str(exc)
    except (AttributeError, KeyError, TypeError, ValueError, RecursionError):
        result["reason"] = "invalid resource demand, execution IR, or contention scenario"
    return {**result, "receipt_sha256": fingerprint(result)}
