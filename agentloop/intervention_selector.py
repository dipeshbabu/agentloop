"""Offline ordering of host-approved alternatives for one experiment."""

from __future__ import annotations

import math
import re
from collections.abc import Mapping, Sequence
from dataclasses import asdict, dataclass
from typing import Any

from agentloop.judgment_types import canonical
from agentloop.optimization_search import Intervention

SCHEMA = "agentloop.intervention_selection/v1"
MIN_INDEPENDENT_CASES = 5
_MAX_ACTIONS = 64
_IDENTIFIER = re.compile(r"[A-Za-z0-9_.:-]{1,128}")
_FALLBACK = frozenset({"unseen", "stale_calibration", "sparse", "unsupported_estimate"})


class SelectionError(ValueError):
    """A selection input or saved receipt is invalid."""


def _identifier(value: str, label: str) -> None:
    if not isinstance(value, str) or not _IDENTIFIER.fullmatch(value):
        raise SelectionError(f"{label} must be an opaque identifier")


def _finite(value: float) -> bool:
    try:
        return type(value) in (int, float) and math.isfinite(value)
    except OverflowError:
        return False


@dataclass(frozen=True, slots=True)
class SelectorPolicy:
    """Stable identity of a selection rule."""

    policy_id: str
    version: int

    def __post_init__(self) -> None:
        _identifier(self.policy_id, "policy ID")
        if type(self.version) is not int or self.version < 1:
            raise SelectionError("policy version must be a positive integer")


STATIC = SelectorPolicy("static", 1)
CALIBRATED = SelectorPolicy("calibrated_net_value", 1)


@dataclass(frozen=True, slots=True)
class CalibratedEstimate:
    """Prior evidence in one frozen cohort, scorer, objective and calibration scope."""

    calibration_key: str
    independent_cases: int
    quality_failures: int | None
    verified_probability: float | None
    net_value_interval: tuple[float, float] | None

    def __post_init__(self) -> None:
        _identifier(self.calibration_key, "calibration key")
        cases, failures = self.independent_cases, self.quality_failures
        if type(cases) is not int or cases < 0:
            raise SelectionError("independent case count must be a nonnegative integer")
        if failures is not None and (type(failures) is not int or not 0 <= failures <= cases):
            raise SelectionError("quality failures must be within the independent case count")
        p = self.verified_probability
        if p is not None and (not _finite(p) or not 0 <= p <= 1):
            raise SelectionError("verified probability must be finite and between zero and one")
        interval = self.net_value_interval
        if interval is not None and (
            not isinstance(interval, tuple)
            or len(interval) != 2
            or not all(_finite(value) for value in interval)
            or interval[0] > interval[1]
        ):
            raise SelectionError(
                "net-value interval must have two finite, inclusive ordered bounds"
            )


def _evidence_status(estimate: CalibratedEstimate | None, calibration_key: str | None) -> str:
    if estimate is None:
        return "unseen"
    if calibration_key is None or estimate.calibration_key != calibration_key:
        return "stale_calibration"
    if estimate.quality_failures:
        return "adverse_history"
    if estimate.independent_cases < MIN_INDEPENDENT_CASES:
        return "sparse"
    interval, p = estimate.net_value_interval, estimate.verified_probability
    if estimate.quality_failures is None or interval is None or p is None:
        return "unsupported_estimate"
    if interval[1] <= 0 or p == 0:
        return "nonpositive_value"
    return "uncertain_value" if interval[0] <= 0 else "supported_positive"


def _order(
    rows: list[dict[str, Any]], policy: SelectorPolicy, remaining_attempts: int
) -> tuple[SelectorPolicy | None, list[str], str]:
    if remaining_attempts == 0:
        return None, [], "budget_exhausted"
    if not rows:
        return None, [], "no_eligible_actions"
    safe = [row for row in rows if row["evidence_status"] != "adverse_history"]
    if not safe:
        return None, [], "adverse_history"
    if policy == STATIC:
        return STATIC, [row["action"] for row in safe], "host_order"

    ranked = [row for row in safe if row["evidence_status"] == "supported_positive"]
    if policy == CALIBRATED and ranked:
        ranked.sort(key=lambda row: (-row["score"], -row["estimate"]["verified_probability"]))
        return CALIBRATED, [row["action"] for row in ranked], "calibrated_order"

    # Fallback can offer a first isolated trial when prior evidence is missing.
    # It must not turn a negative, ambiguous or adverse result into a preference.
    fallback_statuses = _FALLBACK if policy == CALIBRATED else _FALLBACK | {"supported_positive"}
    fallback = [row["action"] for row in safe if row["evidence_status"] in fallback_statuses]
    if fallback:
        reason = "insufficient_calibration" if policy == CALIBRATED else "unsupported_policy"
        return STATIC, fallback, reason
    return None, [], "no_supported_gain"


def select_intervention(
    eligible_actions: Sequence[Intervention],
    *,
    remaining_attempts: int,
    policy: SelectorPolicy = CALIBRATED,
    calibration_key: str | None = None,
    estimates: Mapping[str, CalibratedEstimate] | None = None,
) -> dict[str, Any]:
    """Plan at most the next single trial from a host-gated, ordered action set.

    The host computes remaining attempts and gates each action for current
    effects, conflicts, correctness requirements and time/cost capacity.
    The returned ordering and point-mass probabilities describe a decision
    rule. No intervention is dispatched.
    """
    if type(remaining_attempts) is not int or not 0 <= remaining_attempts <= 100_000:
        raise SelectionError("remaining attempts must be an integer from zero to 100000")
    if not isinstance(policy, SelectorPolicy):
        raise SelectionError("policy must be a SelectorPolicy")
    if calibration_key is not None:
        _identifier(calibration_key, "calibration key")
    if (
        not isinstance(eligible_actions, Sequence)
        or len(eligible_actions) > _MAX_ACTIONS
        or not all(isinstance(action, Intervention) for action in eligible_actions)
    ):
        raise SelectionError("supply at most 64 eligible Intervention values")
    names = [action.name for action in eligible_actions]
    for name in names:
        _identifier(name, "action name")
    if len(names) != len(set(names)):
        raise SelectionError("eligible action names must be distinct")
    estimates = {} if estimates is None else estimates
    if (
        not isinstance(estimates, Mapping)
        or len(estimates) > len(names)
        or not estimates.keys() <= set(names)
        or not all(isinstance(estimate, CalibratedEstimate) for estimate in estimates.values())
    ):
        raise SelectionError("estimates must map eligible action names to calibrated estimates")

    rows = []
    for name in names:
        estimate = estimates.get(name)
        status = _evidence_status(estimate, calibration_key)
        interval = None if estimate is None else estimate.net_value_interval
        evidence = None if estimate is None else asdict(estimate)
        if evidence is not None and interval is not None:
            evidence["net_value_interval"] = list(interval)
        rows.append(
            {
                "action": name,
                "estimate": evidence,
                "evidence_status": status,
                "score": interval[0]
                if status == "supported_positive" and interval is not None
                else None,
            }
        )
    applied, order, reason = _order(rows, policy, remaining_attempts)
    selected = order[0] if order else None
    for row in rows:
        row["decision_probability"] = None if selected is None else float(row["action"] == selected)
    return {
        "schema": SCHEMA,
        "requested_policy": asdict(policy),
        "applied_policy": None if applied is None else asdict(applied),
        "calibration_key": calibration_key,
        "remaining_attempts": remaining_attempts,
        "minimum_independent_cases": MIN_INDEPENDENT_CASES,
        "actions": rows,
        "ordering": order,
        "selected": selected,
        "reason": reason,
        "seed": None,
    }


def replay_selection(receipt: Mapping[str, Any]) -> dict[str, Any]:
    """Recompute a saved decision from its recorded inputs and check the result."""
    if not isinstance(receipt, Mapping) or receipt.get("schema") != SCHEMA:
        raise SelectionError("unsupported selection receipt schema")
    try:
        rows = receipt["actions"]
        if not isinstance(rows, list) or len(rows) > _MAX_ACTIONS:
            raise SelectionError("invalid receipt action set")
        actions, estimates = [], {}
        for row in rows:
            name = row["action"]
            actions.append(Intervention(name))
            if row["estimate"] is not None:
                estimate = dict(row["estimate"])
                if estimate["net_value_interval"] is not None:
                    estimate["net_value_interval"] = tuple(estimate["net_value_interval"])
                estimates[name] = CalibratedEstimate(**estimate)
        replayed = select_intervention(
            actions,
            remaining_attempts=receipt["remaining_attempts"],
            policy=SelectorPolicy(**receipt["requested_policy"]),
            calibration_key=receipt["calibration_key"],
            estimates=estimates,
        )
        matches = canonical(replayed) == canonical(dict(receipt))
    except (TypeError, ValueError, KeyError):
        raise SelectionError("invalid selection receipt inputs") from None
    if not matches:
        raise SelectionError("selection receipt does not match deterministic replay")
    return replayed
