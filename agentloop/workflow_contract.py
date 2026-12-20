"""Independent state and effect gates for frozen optimization sessions."""

from __future__ import annotations

import re
from collections import Counter
from pathlib import Path
from typing import Any

from agentloop.experiment_types import canonical, fingerprint, owned

SCHEMA = "agentloop.workflow_contract/v1"
RECEIPT_SCHEMA = "agentloop.workflow_evidence/v1"
REQUIRED_CHECK = "workflow_verified"
_LABEL = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}")
_KINDS = {"read", "write", "approval", "check", "external"}
_STATE_LIMIT = 65_536
_MAX_RULES = 64
_MAX_EVENTS = 1_024


def checker_sha256() -> str:
    from hashlib import sha256

    return sha256(Path(__file__).read_bytes()).hexdigest()


def _label(value: Any) -> bool:
    return isinstance(value, str) and bool(_LABEL.fullmatch(value))


def _state(value: Any) -> dict[str, Any]:
    if (
        not isinstance(value, dict)
        or len(value) > _MAX_RULES
        or not all(_label(key) for key in value)
        or len(canonical(value)) > _STATE_LIMIT
    ):
        raise ValueError("state needs bounded JSON fields with opaque names")
    return owned(value)


def _effect(value: Any) -> tuple[str, str, str]:
    if not isinstance(value, dict) or not all(
        _label(value.get(field)) for field in ("kind", "target", "scope")
    ):
        raise ValueError("effects need an explicit kind, target and authorization scope")
    kind, target, scope = value["kind"], value["target"], value["scope"]
    if kind not in _KINDS:
        raise ValueError("unsupported workflow effect kind")
    return kind, target, scope


def validate_contract(value: Any) -> dict[str, Any]:
    if (
        not isinstance(value, dict)
        or value.keys() != {"schema", "group", "initial", "final", "effects", "order"}
        or value["schema"] != SCHEMA
        or not _label(value["group"])
    ):
        raise ValueError("workflow contract needs a supported schema, group and explicit gates")
    initial, final = _state(value["initial"]), _state(value["final"])
    effects, order = value["effects"], value["order"]
    if not isinstance(effects, list) or len(effects) > _MAX_RULES:
        raise ValueError("workflow effect rule count is out of bounds")
    ids: set[str] = set()
    keys: set[tuple[str, str, str]] = set()
    for effect in effects:
        key = _effect(effect)
        if (
            effect.keys() != {"id", "kind", "target", "scope", "min", "max"}
            or not _label(effect["id"])
            or effect["id"] in ids
            or key in keys
            or type(effect["min"]) is not int
            or type(effect["max"]) is not int
            or not 0 <= effect["min"] <= effect["max"] <= _MAX_EVENTS
        ):
            raise ValueError("workflow effects need distinct IDs and finite write or action counts")
        keys.add(key)
        ids.add(effect["id"])
    if not isinstance(order, list) or len(order) > _MAX_RULES:
        raise ValueError("workflow ordering rule count is out of bounds")
    for pair in order:
        if (
            not isinstance(pair, list)
            or len(pair) != 2
            or not all(_label(name) and name in ids for name in pair)
            or pair[0] == pair[1]
        ):
            raise ValueError("workflow order must name two distinct declared effects")
    return {**owned(value), "initial": initial, "final": final}


def capture_observation(raw: Any, *, phase: str) -> dict[str, Any]:
    """Copy the trusted observer's data before invoking any other application code."""
    if (
        not isinstance(raw, dict)
        or raw.keys() != {"state", "effects", "completed"}
        or (raw["completed"] is not None and type(raw["completed"]) is not bool)
    ):
        raise ValueError("observer must return state, effects and independent completion")
    state = _state(raw["state"]) if raw["state"] is not None else None
    effects = raw["effects"]
    if effects is not None:
        if not isinstance(effects, list) or len(effects) > _MAX_EVENTS:
            raise ValueError("observed effects must be a bounded ordered list")
        for event in effects:
            _effect(event)
            if event.keys() != {"kind", "target", "scope"}:
                raise ValueError("observed effects must contain only kind, target and scope")
    if phase == "before" and effects not in (None, []):
        raise ValueError("the fixture must start with an empty effect log")
    return {"state": state, "effects": owned(effects), "completed": raw["completed"]}


def state_matches(observed: dict[str, Any] | None, expected: dict[str, Any]) -> bool | None:
    # Compare canonical values so true and 1, for example, remain distinct.
    return canonical(observed) == canonical(expected) if observed is not None else None


def evaluate_workflow(
    contract: dict[str, Any],
    before: dict[str, Any],
    after: dict[str, Any],
    *,
    completed: bool,
    output_scored: bool,
    attempt: str,
    observer: str,
    observer_sha256: str,
) -> dict[str, Any]:
    """Report independent outcomes without copying fixture state into results."""
    invariants: dict[str, dict[str, Any]] = {}

    def record(name: str, passed: bool | None, **witness: Any) -> None:
        invariants[name] = {
            "status": "unknown" if passed is None else "passed" if passed else "failed",
            "witness": witness,
        }

    record("completion", after.get("completed") if completed else False, runner_completed=completed)
    record("output_evidence", True if output_scored else None)
    for phase, observation, expected in (
        ("initial", before, contract["initial"]),
        ("final", after, contract["final"]),
    ):
        state = observation.get("state")
        record(
            f"{phase}_state",
            state_matches(state, expected),
            observed_sha256=fingerprint(state) if state is not None else None,
            expected_sha256=fingerprint(expected),
            observation_error=observation.get("error"),
        )
    events = after.get("effects") if before.get("effects") == [] else None
    rules = {_effect(rule): rule for rule in contract["effects"]}
    counts: Counter[str] = Counter()
    first: dict[str, int] = {}
    last: dict[str, int] = {}
    unknown_effects = []
    if events is not None:
        for index, event in enumerate(events):
            key = _effect(event)
            rule = rules.get(key)
            if rule is None:
                unknown_effects.append(index)
                continue
            identity = rule["id"]
            counts[identity] += 1
            first.setdefault(identity, index)
            last[identity] = index
    record(
        "authorized_effects",
        not unknown_effects if events is not None else None,
        unauthorized_event_indices=unknown_effects,
        observation_error=after.get("error") or before.get("error"),
    )
    for rule in rules.values():
        identity, minimum, maximum = rule["id"], rule["min"], rule["max"]
        count = counts[identity] if events is not None else None
        record(
            f"effect:{identity}",
            minimum <= count <= maximum if count is not None else None,
            count=count, minimum=minimum, maximum=maximum,
        )  # fmt: skip
    for index, (earlier, later) in enumerate(contract["order"]):
        end, start = last.get(earlier), first.get(later)
        record(
            f"order:{index}",
            (start is None or (end is not None and end < start)) if events is not None else None,
            earlier=earlier, later=later, last_earlier=end, first_later=start,
        )  # fmt: skip
    observed = Counter(row["status"] for row in invariants.values())
    status = "failed" if observed["failed"] else "unknown" if observed["unknown"] else "passed"
    body = {
        "schema": RECEIPT_SCHEMA,
        "status": status,
        "attempt": attempt,
        "observer": observer,
        "observer_sha256": observer_sha256,
        "contract_sha256": fingerprint(contract),
        "effects_sha256": fingerprint(events) if events is not None else None,
        "checks": invariants,
        "coverage": {name: observed[name] for name in ("passed", "failed", "unknown")},
    }
    return {**body, "receipt_sha256": fingerprint(body)}
