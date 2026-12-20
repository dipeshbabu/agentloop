"""A frozen acceptance contract for held-out optimization evidence (issue #435).

A positive mean difference is not an improvement. Timing noise between
identical runs can be large, a tiny gain may not be worth a change, and
"quality didn't drop" can approve a candidate whose baseline was already
wrong. An :class:`AcceptanceContract` is fixed before any candidate is chosen
and states what a recommendation needs:

* **Absolute quality.** Every held-out run of the candidate must reach
  ``min_quality``; a baseline that fails the task too does not excuse it.
* **Relative quality.** No case may drop more than ``max_quality_drop`` below
  its paired baseline.
* **Completion and side effects.** Every candidate run must complete, and
  each ``required_checks`` entry must be reported ``True`` in its result's
  ``checks``.
* **Practical effect with uncertainty.** Each case runs ``repetitions``
  times as a counterbalanced pair. Relative gains are averaged within a case
  first, so repetitions are never counted as independent tasks; a bootstrap
  over cases then gives an interval. It must lie wholly at or above
  ``min_improvement_pct``, from at least ``min_tasks`` cases.
* **Secondary limits.** Each metric in ``secondary_limits`` may regress by at
  most that percentage (case means); the primary metric's
  ``tail_quantile`` may regress by at most ``max_tail_regression_pct``.

The verdict is ``accepted``, ``rejected`` (evidence against: a quality,
completion or limit failure, or an interval wholly below the threshold) or
``indeterminate`` (not enough evidence either way: missing values, too few
cases, or an interval that straddles the threshold). Unknown values never
count as passing. The interval describes these cases under these conditions;
it is not a guarantee about other workloads.
"""

from __future__ import annotations

import math
from collections import defaultdict
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any, TypeGuard

from agentloop.study_statistics import task_weighted_summary

SCHEMA = "agentloop.acceptance/v1"


class AcceptanceError(ValueError):
    """An acceptance contract is invalid."""


def _finite(value: Any) -> TypeGuard[float]:
    return not isinstance(value, bool) and isinstance(value, int | float) and math.isfinite(value)


@dataclass(frozen=True)
class AcceptanceContract:
    min_improvement_pct: float
    min_quality: float | None = None
    max_quality_drop: float = 0.0
    required_checks: Sequence[str] = ()
    repetitions: int = 3
    min_tasks: int = 5
    secondary_limits: Mapping[str, float] = field(default_factory=dict)
    tail_quantile: float = 0.9
    max_tail_regression_pct: float | None = None
    confidence: float = 0.95
    bootstrap_samples: int = 2000
    seed: int = 0
    required_baseline_checks: Sequence[str] = ()

    def __post_init__(self) -> None:
        if not _finite(self.min_improvement_pct) or not 0 <= self.min_improvement_pct < 100:
            raise AcceptanceError("min_improvement_pct must be from 0 up to 100")
        if self.min_quality is not None and not _finite(self.min_quality):
            raise AcceptanceError("min_quality must be a finite number when set")
        if not _finite(self.max_quality_drop) or not 0 <= self.max_quality_drop <= 1:
            raise AcceptanceError("max_quality_drop must be from 0 to 1")
        checks = tuple(self.required_checks)
        if (
            isinstance(self.required_checks, str)
            or not all(isinstance(name, str) and name for name in checks)
            or len(set(checks)) != len(checks)
        ):
            raise AcceptanceError("required_checks must be distinct, nonempty names")
        object.__setattr__(self, "required_checks", checks)
        baseline = tuple(self.required_baseline_checks)
        if (
            isinstance(self.required_baseline_checks, str)
            or not all(isinstance(name, str) and name for name in baseline)
            or len(set(baseline)) != len(baseline)
        ):
            raise AcceptanceError("required_baseline_checks must be distinct, nonempty names")
        object.__setattr__(self, "required_baseline_checks", baseline)
        if type(self.repetitions) is not int or not 1 <= self.repetitions <= 100:
            raise AcceptanceError("repetitions must be an integer from 1 to 100")
        if type(self.min_tasks) is not int or not 2 <= self.min_tasks <= 10_000:
            raise AcceptanceError("min_tasks must be an integer of at least 2")
        limits = dict(self.secondary_limits)
        for metric, allowed in limits.items():
            if not isinstance(metric, str) or not metric or not _finite(allowed) or allowed < 0:
                raise AcceptanceError("secondary_limits maps metric names to allowed regression %")
        object.__setattr__(self, "secondary_limits", limits)
        if not _finite(self.tail_quantile) or not 0.5 <= self.tail_quantile < 1:
            raise AcceptanceError("tail_quantile must be from 0.5 up to 1")
        tail = self.max_tail_regression_pct
        if tail is not None and (not _finite(tail) or tail < 0):
            raise AcceptanceError("max_tail_regression_pct must be a non-negative number")
        if not _finite(self.confidence) or not 0.5 <= self.confidence < 1:
            raise AcceptanceError("confidence must be from 0.5 up to 1")
        if type(self.bootstrap_samples) is not int or not 200 <= self.bootstrap_samples <= 100_000:
            raise AcceptanceError("bootstrap_samples must be from 200 to 100000")
        if type(self.seed) is not int:
            raise AcceptanceError("seed must be an integer")

    def frozen(self) -> dict[str, Any]:
        return {
            "schema": SCHEMA,
            "min_improvement_pct": self.min_improvement_pct,
            "min_quality": self.min_quality,
            "max_quality_drop": self.max_quality_drop,
            "required_checks": list(self.required_checks),
            "repetitions": self.repetitions,
            "min_tasks": self.min_tasks,
            "secondary_limits": dict(sorted(self.secondary_limits.items())),
            "tail_quantile": self.tail_quantile,
            "max_tail_regression_pct": self.max_tail_regression_pct,
            "confidence": self.confidence,
            "bootstrap_samples": self.bootstrap_samples,
            "seed": self.seed,
            **(
                {"required_baseline_checks": list(self.required_baseline_checks)}
                if self.required_baseline_checks
                else {}
            ),
        }


def _quantile(values: list[float], fraction: float) -> float:
    ordered = sorted(values)
    position = (len(ordered) - 1) * fraction
    low = int(position)
    high = min(low + 1, len(ordered) - 1)
    return ordered[low] + (ordered[high] - ordered[low]) * (position - low)


def _change_pct(baseline: float, candidate: float, direction: str) -> float | None:
    """Relative improvement of candidate over baseline, in percent (positive is better)."""
    if baseline <= 0:
        return None
    gain = (baseline - candidate) if direction == "min" else (candidate - baseline)
    return 100.0 * gain / baseline


def evaluate_acceptance(
    contract: AcceptanceContract,
    pairs: Sequence[Mapping[str, Any]],
    *,
    primary: str,
    direction: str = "min",
    directions: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    """Judge paired held-out evidence against a frozen contract.

    Each pair is ``{"case", "repetition", "baseline", "candidate"}``, where each
    side is an attempt record: ``status`` (``"ok"`` when it completed),
    ``metrics`` and optionally ``checks``. Every planned pair must be passed,
    including failed ones: they are part of the denominator.
    """
    directions = dict(directions or {})
    rejected: list[str] = []
    unknown: list[str] = []
    gains: list[tuple[str, float | None]] = []
    secondary: dict[str, list[tuple[str, float | None]]] = defaultdict(list)
    tail_values: dict[str, list[float]] = {"baseline": [], "candidate": []}
    baseline_below_floor = 0
    for pair in pairs:
        case = str(pair["case"])
        base, cand = pair["baseline"], pair["candidate"]
        label = f"case {case} repetition {pair.get('repetition', 0)}"
        if cand.get("status") != "ok":
            rejected.append(f"{label}: the candidate did not complete ({cand.get('status')})")
            gains.append((case, None))
            continue
        if base.get("status") != "ok":
            unknown.append(f"{label}: the baseline did not complete ({base.get('status')})")
            gains.append((case, None))
            continue
        bm, cm = base.get("metrics") or {}, cand.get("metrics") or {}
        bq, cq = bm.get("quality"), cm.get("quality")
        if not (_finite(bq) and _finite(cq)):
            unknown.append(f"{label}: quality is missing")
        else:
            if contract.min_quality is not None:
                if cq < contract.min_quality:
                    rejected.append(
                        f"{label}: candidate quality {cq:g} is below the required {contract.min_quality:g}"
                    )
                if bq < contract.min_quality:
                    baseline_below_floor += 1
            if bq - cq > contract.max_quality_drop + 1e-12:
                rejected.append(f"{label}: quality fell {bq - cq:g} below the paired baseline")
        checks = cand.get("checks") or {}
        for name in contract.required_checks:
            if name not in checks:
                unknown.append(f"{label}: check {name!r} was not reported")
            elif checks[name] is not True:
                rejected.append(f"{label}: check {name!r} failed")
        baseline_checks = base.get("checks") or {}
        missing_baseline = [
            name
            for name in contract.required_baseline_checks
            if baseline_checks.get(name) is not True
        ]
        if missing_baseline:
            unknown.append(f"{label}: baseline did not verify checks {missing_baseline}")
            gains.append((case, None))
            continue
        b, c = bm.get(primary), cm.get(primary)
        gain = None
        if _finite(b) and _finite(c):
            gain = _change_pct(b, c, direction)
            if gain is not None:
                tail_values["baseline"].append(float(b))
                tail_values["candidate"].append(float(c))
        if gain is None:
            unknown.append(f"{label}: {primary} is missing or its baseline is not positive")
        gains.append((case, gain))
        for metric in contract.secondary_limits:
            sb, sc = bm.get(metric), cm.get(metric)
            change = (
                _change_pct(sb, sc, directions.get(metric, "min"))
                if _finite(sb) and _finite(sc)
                else None
            )
            if change is None and _finite(sb) and _finite(sc) and sb == sc == 0:
                change = 0.0  # zero both sides: no regression
            if change is None:
                unknown.append(f"{label}: {metric} is missing or its baseline is not positive")
            secondary[metric].append((case, None if change is None else -change))

    settings = {
        "confidence": contract.confidence,
        "samples": contract.bootstrap_samples,
        "seed": contract.seed,
    }
    effect = task_weighted_summary(gains, settings)
    interval = effect["interval"]
    tasks = interval["task_count"]
    threshold = contract.min_improvement_pct
    effect_status = "unknown"
    if tasks < contract.min_tasks:
        unknown.append(
            f"{tasks} cases have a measured {primary} change; the contract needs {contract.min_tasks}"
        )
    elif interval["status"] != "computed":
        unknown.append("the improvement interval could not be computed")
    else:
        lower, upper = interval["lower"], interval["upper"]
        if upper < threshold or upper <= 0:
            effect_status = "below_threshold"
            rejected.append(
                f"the {primary} improvement interval [{lower:.2f}%, {upper:.2f}%] is below the "
                f"required {threshold:g}%"
            )
        elif lower >= threshold and lower > 0:
            effect_status = "meets_threshold"
        else:
            effect_status = "straddles_threshold"
            unknown.append(
                f"the {primary} improvement interval [{lower:.2f}%, {upper:.2f}%] overlaps the "
                f"required {threshold:g}%; more paired evidence is needed"
            )

    limits = {}
    for metric, allowed in contract.secondary_limits.items():
        summary = task_weighted_summary(secondary[metric], settings)
        regression = summary["task_summary"]["mean"]
        complete = summary["observation_summary"]["missing_count"] == 0
        limits[metric] = {
            "allowed_regression_pct": allowed,
            "mean_regression_pct": regression,
            "complete": complete,
        }
        if regression is not None and regression > allowed + 1e-9:
            rejected.append(
                f"{metric} regressed {regression:.2f}% on average; {allowed:g}% is allowed"
            )

    tail = None
    if contract.max_tail_regression_pct is not None:
        if tail_values["baseline"] and tail_values["candidate"]:
            q_base = _quantile(tail_values["baseline"], contract.tail_quantile)
            q_cand = _quantile(tail_values["candidate"], contract.tail_quantile)
            change = _change_pct(q_base, q_cand, direction)
            regression = None if change is None else -change
            tail = {
                "quantile": contract.tail_quantile,
                "baseline": q_base,
                "candidate": q_cand,
                "regression_pct": regression,
                "allowed_regression_pct": contract.max_tail_regression_pct,
            }
            if regression is None:
                unknown.append(f"the {primary} tail baseline is not positive")
            elif regression > contract.max_tail_regression_pct + 1e-9:
                rejected.append(
                    f"{primary} p{round(contract.tail_quantile * 100)} regressed "
                    f"{regression:.2f}%; {contract.max_tail_regression_pct:g}% is allowed"
                )
        else:
            unknown.append(f"no paired {primary} values to judge the tail")

    verdict = "rejected" if rejected else "indeterminate" if unknown else "accepted"
    return {
        "schema": SCHEMA,
        "verdict": verdict,
        "contract": contract.frozen(),
        "primary": {"metric": primary, "direction": direction},
        "pairs": len(pairs),
        "effect": {
            "status": effect_status,
            "unit": "percent improvement over the paired baseline, averaged per case",
            "case_summary": effect["task_summary"],
            "interval": interval,
            "planned_cases": effect["planned_task_count"],
        },
        "secondary_limits": limits,
        "tail": tail,
        "baseline_runs_below_quality_floor": baseline_below_floor,
        "rejected_because": rejected[:50],
        "indeterminate_because": unknown[:50],
    }


__all__ = ["SCHEMA", "AcceptanceContract", "AcceptanceError", "evaluate_acceptance"]
