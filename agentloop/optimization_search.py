"""Bounded, seeded multi-objective search over candidate interventions (issue #402).

The search decides which combination of interventions to recommend for review.
It never applies or deploys one. You supply the interventions, the cases, and an
``evaluate`` callback that runs one combination on one case and reports what
happened; the search owns ordering, budgets and bookkeeping.

```python
spec = SearchSpec(
    interventions=[Intervention("reuse", conflicts_with={"no_cache"}), Intervention("parallel")],
    tuning_cases=["t1", "t2"],
    held_out_cases=["h1", "h2"],
    objectives=[Objective("runtime_ms", "min"), Objective("cost_usd", "min")],
    quality_floor=0.0,  # allowed quality drop versus the baseline, per case
    budget=SearchBudget(max_attempts=60, max_elapsed_s=600),
    seed=7,
)
report = run_search(spec, evaluate)
```

``evaluate(interventions, case_id)`` returns a mapping with ``quality``
(a number, required), the objective metrics (numbers, or ``None`` when
unknown), and optionally ``"status": "error"``. An exception marks the attempt
``failed``; ``KeyboardInterrupt`` or the ``cancel`` event marks it
``interrupted`` and ends the search. Every attempt is kept.

Order of work:

1. The baseline (no interventions) on every tuning case.
2. Each single intervention on every tuning case.
3. Greedy combination: starting from the best single that keeps quality, add
   the next compatible intervention while it improves the primary objective.
   Combinations are only tried when no declared conflict exists; each reports
   its interaction (its gain minus the sum of its parts' gains).
4. Once, at the end: the selected combination and the baseline on the
   held-out cases, which are never seen during tuning.

Budgets stop the search early and say why (issue #434). The report's
``budget`` block records, for time and cost, the limit, what was used, any
overshoot, how the limit was enforced and whether it was a hard limit:

* A plain ``evaluate`` callback is cooperative: limits are checked between
  attempts, so one slow or expensive attempt can overshoot them, and the
  report says by how much.
* An :class:`Evaluator` can declare what it enforces. ``enforces_deadline``
  means it stops at ``context.deadline``, which makes the time limit hard.
  ``max_attempt_cost_usd`` is an upper bound on one attempt's cost: the search
  reserves it before dispatch and refuses an attempt whose bound does not fit
  in what is left, which makes the cost limit hard as long as no attempt
  exceeds its bound (an attempt that does is recorded, and the limit is then
  reported as soft).
* Unknown consumption is never counted as zero. Every attempt's cost is
  counted, including failed, errored and interrupted ones (``cost_usd`` in a
  result, or :class:`AttemptFailedError`). An attempt whose cost is unknown counts
  at its declared bound; with no bound, a cost budget can't be checked, so the
  search stops (``cost_unknown``) rather than guess.
* Cancellation reaches the evaluator as ``context.cancel``. An attempt still
  running when the search is cancelled is kept as ``interrupted``, with its
  cost, and never retried.

An incomplete search (any stop reason) is never recommended.

Without an acceptance contract, the held-out decision is the original one: any
positive mean gain in the primary objective without a per-case quality drop
beyond ``quality_floor``. The decision says so (``policy``). With
``acceptance=AcceptanceContract(...)`` (issue #435), the held-out phase runs
repeated, counterbalanced pairs and the decision requires absolute quality,
completion and checks, a practical effect whose interval clears the frozen
threshold, and secondary and tail limits. It can then also be
``indeterminate``: not enough evidence either way. See ``agentloop.acceptance``.
"""

from __future__ import annotations

import hashlib
import json
import math
import random
import statistics
import threading
import time
from collections import defaultdict
from collections.abc import Callable, Mapping, Sequence
from dataclasses import asdict, dataclass, field
from typing import Any

from agentloop.acceptance import AcceptanceContract, evaluate_acceptance

SCHEMA = "agentloop.optimization_search/v2"
# Clock tolerance before an evaluator that enforces deadlines counts as late.
DEADLINE_TOLERANCE_S = 0.5


class SearchError(ValueError):
    """The search specification is invalid; nothing was evaluated."""


class _AttemptIntegrityError(ValueError):
    """The evaluator cannot safely record or replay an attempt."""


def _name(value: Any, label: str) -> str:
    if not isinstance(value, str) or not value.strip() or len(value) > 128:
        raise SearchError(f"{label} must be nonempty text of at most 128 characters")
    return value


@dataclass(frozen=True)
class Intervention:
    name: str
    conflicts_with: frozenset[str] = field(default_factory=frozenset)

    def __post_init__(self) -> None:
        _name(self.name, "intervention name")
        object.__setattr__(self, "conflicts_with", frozenset(self.conflicts_with))


@dataclass(frozen=True)
class Objective:
    metric: str
    direction: str = "min"

    def __post_init__(self) -> None:
        _name(self.metric, "objective metric")
        if self.metric == "quality":
            raise SearchError("quality is a constraint, not an objective")
        if self.direction not in {"min", "max"}:
            raise SearchError("objective direction must be 'min' or 'max'")


@dataclass(frozen=True)
class SearchBudget:
    max_attempts: int = 100
    max_elapsed_s: float = 3600.0
    max_cost_usd: float | None = None

    def __post_init__(self) -> None:
        if type(self.max_attempts) is not int or not 1 <= self.max_attempts <= 100_000:
            raise SearchError("max_attempts must be an integer from 1 to 100000")
        elapsed = _number(self.max_elapsed_s)
        if elapsed is None or not 0 < elapsed <= 86_400:
            raise SearchError("max_elapsed_s must be positive and at most a day")
        if self.max_cost_usd is not None:
            cost = _number(self.max_cost_usd)
            if cost is None or cost <= 0:
                raise SearchError("max_cost_usd must be finite and positive when set")


@dataclass(frozen=True)
class AllocationEstimate:
    """Prior evidence used to order optional tuning evaluations."""

    verified_probability: float
    gain_interval_pct: tuple[float, float]
    expected_duration_s: float
    expected_cost_usd: float | None = None

    def __post_init__(self) -> None:
        probability = _number(self.verified_probability)
        duration = _number(self.expected_duration_s)
        interval = self.gain_interval_pct
        if probability is None or not 0 <= probability <= 1:
            raise SearchError("allocation probability must be finite and between zero and one")
        if duration is None or duration < 0:
            raise SearchError("estimated allocation duration must be finite and nonnegative")
        if (
            not isinstance(interval, tuple)
            or len(interval) != 2
            or any(_number(bound) is None for bound in interval)
            or interval[0] > interval[1]
        ):
            raise SearchError("allocation gain needs an ordered finite interval")
        if self.expected_cost_usd is not None:
            cost = _number(self.expected_cost_usd)
            if cost is None or cost < 0:
                raise SearchError("estimated allocation cost must be finite and nonnegative")
            object.__setattr__(self, "expected_cost_usd", cost)
        object.__setattr__(self, "verified_probability", probability)
        object.__setattr__(self, "expected_duration_s", duration)
        object.__setattr__(self, "gain_interval_pct", (float(interval[0]), float(interval[1])))


class AttemptFailedError(Exception):
    """Raised by an evaluator for a failed attempt whose cost it knows.

    Any other exception is a failure of unknown cost.
    """

    def __init__(
        self,
        reason: str,
        *,
        cost_usd: float | None = None,
        receipt: Mapping[str, Any] | None = None,
    ) -> None:
        super().__init__(reason)
        self.cost_usd = cost_usd
        self.receipt = receipt


@dataclass(frozen=True)
class AttemptContext:
    """What an :class:`Evaluator` is told about one attempt."""

    deadline: float  # on the search clock; the whole time budget's end
    cancel: threading.Event  # set when the search is cancelled
    cost_remaining_usd: float | None  # cost budget left before this attempt, if any
    clock: Callable[[], float] = time.monotonic

    def remaining_s(self) -> float:
        return max(0.0, self.deadline - self.clock())


@dataclass(frozen=True)
class Evaluator:
    """An evaluate function plus the limits it enforces itself.

    ``run(interventions, case_id, context)`` returns the same mapping as a
    plain ``evaluate``. Declare only what the evaluator really guarantees: the
    report calls a limit hard on the strength of these declarations.
    """

    run: Callable[[tuple[str, ...], str, AttemptContext], Mapping[str, Any]]
    enforces_deadline: bool = False
    max_attempt_cost_usd: float | None = None

    def __post_init__(self) -> None:
        if not callable(self.run):
            raise SearchError("Evaluator.run must be callable")
        if type(self.enforces_deadline) is not bool:
            raise SearchError("enforces_deadline must be True or False")
        bound = self.max_attempt_cost_usd
        if bound is not None and (
            isinstance(bound, bool)
            or not isinstance(bound, int | float)
            or not math.isfinite(bound)
            or bound < 0
        ):
            raise SearchError("max_attempt_cost_usd must be a finite non-negative number")


def process_evaluator(
    command: Callable[[tuple[str, ...], str], Sequence[str]],
    *,
    cwd: str,
    max_attempt_cost_usd: float | None = None,
) -> Evaluator:
    """Evaluate each attempt by running a host-approved command (no shell).

    ``command(interventions, case_id)`` returns the argv. The command prints
    the result mapping as JSON on its last output line (within the last 2000
    characters). It gets the time left in the budget and is stopped, with its
    child processes, when that runs out or the search is cancelled, so the
    time limit is hard (see ``agentloop.process_tree``). Its cost is whatever
    it reports, or unknown when it is stopped or fails.
    """
    from agentloop.process_tree import run_process_tree

    def run(combo: tuple[str, ...], case: str, context: AttemptContext) -> Mapping[str, Any]:
        remaining = context.remaining_s()
        if remaining <= 0:
            raise AttemptFailedError("no time left in the budget", cost_usd=0.0)
        outcome = run_process_tree(
            list(command(combo, case)), cwd=cwd, timeout=min(remaining, 3600), cancel=context.cancel
        )
        receipt = {
            key: outcome[key] for key in ("outcome", "exit_code", "termination") if key in outcome
        }
        if outcome["outcome"] == "failed_to_start":
            raise AttemptFailedError(f"command could not start ({outcome['error']})", cost_usd=0.0)
        if outcome["outcome"] != "exited":
            return {
                "status": "error",
                "reason": f"command {outcome['outcome']}",
                "receipt": receipt,
            }
        lines = [line for line in outcome["output_tail"].splitlines() if line.strip()]
        try:
            result = json.loads(lines[-1]) if lines else None
        except ValueError:
            result = None
        if not isinstance(result, dict):
            return {
                "status": "error",
                "reason": "the command printed no JSON result",
                "receipt": receipt,
            }
        if outcome["exit_code"] != 0:
            result = {
                **result,
                "status": "error",
                "reason": f"command exited with code {outcome['exit_code']}",
            }
        return {**result, "receipt": receipt}

    return Evaluator(run=run, enforces_deadline=True, max_attempt_cost_usd=max_attempt_cost_usd)


@dataclass(frozen=True)
class SearchSpec:
    interventions: Sequence[Intervention]
    tuning_cases: Sequence[str]
    held_out_cases: Sequence[str]
    objectives: Sequence[Objective]
    quality_floor: float = 0.0
    budget: SearchBudget = field(default_factory=SearchBudget)
    seed: int = 0
    max_combination_size: int = 3
    case_digests: Mapping[str, str] = field(default_factory=dict)
    acceptance: AcceptanceContract | None = None
    reserve_held_out_attempts: bool = True

    def __post_init__(self) -> None:
        names = [item.name for item in self.interventions]
        if not names or len(names) != len(set(names)) or len(names) > 64:
            raise SearchError("interventions must be 1 to 64 uniquely named items")
        for item in self.interventions:
            unknown = item.conflicts_with - set(names)
            if unknown:
                raise SearchError(f"{item.name} conflicts with unknown {sorted(unknown)}")
        for label, cases in (("tuning", self.tuning_cases), ("held-out", self.held_out_cases)):
            if not cases or len(set(cases)) != len(cases):
                raise SearchError(f"{label} cases must be a nonempty list of unique ids")
            for case in cases:
                _name(case, f"{label} case id")
        shared = set(self.tuning_cases) & set(self.held_out_cases)
        if shared:
            raise SearchError(f"cases appear in both tuning and held-out sets: {sorted(shared)}")
        digests = dict(self.case_digests)
        tuning = {digests[c] for c in self.tuning_cases if c in digests}
        held = {digests[c] for c in self.held_out_cases if c in digests}
        if tuning & held:
            raise SearchError("a held-out case has the same content digest as a tuning case")
        if not self.objectives or len({o.metric for o in self.objectives}) != len(self.objectives):
            raise SearchError("objectives must be a nonempty list of distinct metrics")
        if not isinstance(self.quality_floor, int | float) or not 0 <= self.quality_floor <= 1:
            raise SearchError("quality_floor is the allowed drop, from 0 to 1")
        if type(self.seed) is not int:
            raise SearchError("seed must be an integer")
        if type(self.max_combination_size) is not int or not 1 <= self.max_combination_size <= 8:
            raise SearchError("max_combination_size must be from 1 to 8")
        if self.acceptance is not None and not isinstance(self.acceptance, AcceptanceContract):
            raise SearchError("acceptance must be an AcceptanceContract")
        if type(self.reserve_held_out_attempts) is not bool:
            raise SearchError("reserve_held_out_attempts must be a boolean")

    def frozen(self) -> dict[str, Any]:
        frozen = {
            "interventions": [
                {"name": i.name, "conflicts_with": sorted(i.conflicts_with)}
                for i in self.interventions
            ],
            "tuning_cases": list(self.tuning_cases),
            "held_out_cases": list(self.held_out_cases),
            "objectives": [{"metric": o.metric, "direction": o.direction} for o in self.objectives],
            "quality_floor": self.quality_floor,
            "budget": {
                "max_attempts": self.budget.max_attempts,
                "max_elapsed_s": self.budget.max_elapsed_s,
                "max_cost_usd": self.budget.max_cost_usd,
            },
            "seed": self.seed,
            "max_combination_size": self.max_combination_size,
            "acceptance": None if self.acceptance is None else self.acceptance.frozen(),
        }
        if self.acceptance is not None and self.reserve_held_out_attempts:
            frozen["reserve_held_out_attempts"] = True
        return frozen


class _StopSearchError(Exception):
    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


class _Runner:
    def __init__(self, spec, evaluator: Evaluator, cancel, clock):
        self.spec, self.evaluator, self.clock = spec, evaluator, clock
        self.cancel = cancel if cancel is not None else threading.Event()
        self.started = clock()
        self.deadline = self.started + spec.budget.max_elapsed_s
        self.attempts: list[dict[str, Any]] = []
        self.measured_cost = 0.0  # costs attempts reported
        self.cost_upper_bound = 0.0  # plus the declared bound for each unknown cost
        self.unknown_cost_attempts = 0
        self.cost_bound_exceeded = 0
        self.late_attempts = 0  # finished after the deadline they were given

    def _check_budget(self) -> None:
        budget = self.spec.budget
        if self.cancel.is_set():
            raise _StopSearchError("cancelled")
        if len(self.attempts) >= budget.max_attempts:
            raise _StopSearchError("attempt_budget_exhausted")
        if self.clock() >= self.deadline:
            raise _StopSearchError("time_budget_exhausted")
        if budget.max_cost_usd is not None:
            if self.cost_upper_bound >= budget.max_cost_usd:
                raise _StopSearchError("cost_budget_exhausted")
            bound = self.evaluator.max_attempt_cost_usd
            if bound is not None and self.cost_upper_bound + bound > budget.max_cost_usd + 1e-12:
                # Reservation: the next attempt could cost more than is left.
                raise _StopSearchError("cost_budget_insufficient_for_next_attempt")

    def attempt(
        self, combo: tuple[str, ...], case: str, phase: str, extra: Mapping[str, Any] | None = None
    ) -> dict[str, Any]:
        self._check_budget()
        budget = self.spec.budget
        record: dict[str, Any] = {
            "index": len(self.attempts),
            "phase": phase,
            "interventions": list(combo),
            "case": case,
            **(extra or {}),
        }
        remaining_cost = (
            None if budget.max_cost_usd is None else budget.max_cost_usd - self.cost_upper_bound
        )
        context = AttemptContext(self.deadline, self.cancel, remaining_cost, self.clock)
        start = self.clock()
        reported_cost: Any = None
        stop: str | None = None
        try:
            raw = self.evaluator.run(combo, case, context)
        except KeyboardInterrupt:
            record.update(status="interrupted", reason="interrupted by the caller")
            stop = "interrupted"
        except AttemptFailedError as error:
            record.update(status="failed", reason=str(error)[:500])
            reported_cost = error.cost_usd
            if isinstance(error.receipt, Mapping):
                record["receipt"] = json.loads(json.dumps(error.receipt, default=str))
        except _AttemptIntegrityError:
            raise
        except Exception as error:  # noqa: BLE001 - every failure is retained as evidence
            record.update(status="failed", reason=f"{type(error).__name__}: {error}"[:500])
        else:
            record.update(_validated(raw, self.spec))
            if isinstance(raw, Mapping):
                reported_cost = raw.get("cost_usd")
                receipt = raw.get("receipt")
                if isinstance(receipt, Mapping):
                    record["receipt"] = json.loads(json.dumps(receipt, default=str))
        finished = self.clock()
        record["evaluation_s"] = round(finished - start, 6)
        if self.evaluator.enforces_deadline and finished > self.deadline + DEADLINE_TOLERANCE_S:
            record["late_s"] = round(finished - self.deadline, 6)
            self.late_attempts += 1
        if stop is None and self.cancel.is_set():
            # Still running when the search was cancelled: whatever it returned
            # is partial evidence, kept but never used.
            record.update(
                status="interrupted", reason="the search was cancelled during the attempt"
            )
            record.pop("metrics", None)
            stop = "cancelled"
        self._account(record, reported_cost)
        self.attempts.append(record)
        if stop is not None:
            raise _StopSearchError(stop)
        if (
            budget.max_cost_usd is not None
            and record["cost_usd"] is None
            and self.evaluator.max_attempt_cost_usd is None
        ):
            raise _StopSearchError("cost_unknown")
        return record

    def _account(self, record: dict[str, Any], reported: Any) -> None:
        """Record an attempt's cost; unknown cost is never counted as zero."""
        cost = _number(reported)
        if cost is not None and cost < 0:
            cost = None
        record["cost_usd"] = cost
        bound = self.evaluator.max_attempt_cost_usd
        if cost is None:
            self.unknown_cost_attempts += 1
            if bound is not None:
                record["cost_upper_bound_usd"] = bound
                self.cost_upper_bound += bound
            return
        self.measured_cost += cost
        self.cost_upper_bound += cost
        if bound is not None and cost > bound + 1e-12:
            record["cost_bound_exceeded"] = True
            self.cost_bound_exceeded += 1

    def budget_report(self, stop_reason: str | None) -> dict[str, Any]:
        budget, elapsed = self.spec.budget, self.clock() - self.started
        hard_time = self.evaluator.enforces_deadline and self.late_attempts == 0
        report: dict[str, Any] = {
            "stop_reason": stop_reason,
            "attempts": {"limit": budget.max_attempts, "used": len(self.attempts)},
            "time": {
                "limit_s": budget.max_elapsed_s,
                "elapsed_s": round(elapsed, 6),
                "overshoot_s": round(max(0.0, elapsed - budget.max_elapsed_s), 6),
                "enforcement": "evaluator_deadline"
                if self.evaluator.enforces_deadline
                else "checked_between_attempts",
                "hard_limit": hard_time,
                "late_attempts": self.late_attempts,
            },
            "cost": None,
        }
        if budget.max_cost_usd is not None:
            bound = self.evaluator.max_attempt_cost_usd
            unbounded_unknown = bound is None and self.unknown_cost_attempts > 0
            report["cost"] = {
                "limit_usd": budget.max_cost_usd,
                "measured_usd": round(self.measured_cost, 6),
                "upper_bound_usd": None if unbounded_unknown else round(self.cost_upper_bound, 6),
                "unknown_cost_attempts": self.unknown_cost_attempts,
                "overshoot_usd": None
                if unbounded_unknown
                else round(max(0.0, self.cost_upper_bound - budget.max_cost_usd), 6),
                "enforcement": "reserved_per_attempt_bound"
                if bound is not None
                else "checked_between_attempts",
                "hard_limit": bound is not None and self.cost_bound_exceeded == 0,
                "attempts_over_bound": self.cost_bound_exceeded,
            }
        return report


def _number(value: Any) -> float | None:
    if not isinstance(value, bool) and isinstance(value, (int, float)):
        try:
            if math.isfinite(value):
                return float(value)
        except OverflowError:
            pass
    return None


def _metric(raw: Mapping[str, Any], name: str) -> float | None:
    value = _number(raw.get(name))
    if name in {"runtime_ms", "cost_usd"} and value is not None and value < 0:
        return None
    return value


def _validated(raw: Any, spec: SearchSpec) -> dict[str, Any]:
    if not isinstance(raw, Mapping):
        return {"status": "invalid", "reason": "evaluate must return a mapping"}
    if raw.get("status", "ok") not in {"ok", "error"}:
        return {"status": "invalid", "reason": "status must be 'ok' or 'error'"}
    if raw.get("status") == "error":
        return {"status": "error", "reason": str(raw.get("reason", "reported an error"))[:500]}
    quality = _number(raw.get("quality"))
    if quality is None:
        return {"status": "invalid", "reason": "quality must be a finite number"}
    metrics: dict[str, float | None] = {"quality": quality}
    for objective in spec.objectives:
        metrics[objective.metric] = _metric(raw, objective.metric)
    if "cost_usd" in raw and "cost_usd" not in metrics:
        metrics["cost_usd"] = _metric(raw, "cost_usd")
    if spec.acceptance is not None:
        for metric in spec.acceptance.secondary_limits:
            metrics.setdefault(metric, _metric(raw, metric))
    result: dict[str, Any] = {"status": "ok", "metrics": metrics}
    checks = raw.get("checks")
    if checks is not None:
        if not isinstance(checks, Mapping) or not all(
            isinstance(name, str) and isinstance(passed, bool) for name, passed in checks.items()
        ):
            return {"status": "invalid", "reason": "checks must map names to true or false"}
        result["checks"] = dict(checks)
    return result


def run_search(
    spec: SearchSpec,
    evaluate: Evaluator | Callable[[tuple[str, ...], str], Mapping[str, Any]],
    *,
    cancel: threading.Event | None = None,
    clock: Callable[[], float] = time.monotonic,
    allocation_estimates: Mapping[str, AllocationEstimate] | None = None,
) -> dict[str, Any]:
    """Run the search. Returns a report for review; never applies anything.

    ``evaluate`` is an :class:`Evaluator`, or a plain ``evaluate(interventions,
    case_id)`` callback, which is treated as cooperative: it enforces nothing.
    Supply ``allocation_estimates`` to use measured prior evidence for tuning order,
    prune deterministically disqualified trials, and reserve held-out capacity.
    """
    if not isinstance(spec, SearchSpec):
        raise SearchError("spec must be a SearchSpec")
    if isinstance(evaluate, Evaluator):
        evaluator = evaluate
    elif callable(evaluate):
        legacy = evaluate
        evaluator = Evaluator(run=lambda combo, case, context: legacy(combo, case))
    else:
        raise SearchError("evaluate must be an Evaluator or callable")
    runner = _Runner(spec, evaluator, cancel, clock)
    rng = random.Random(spec.seed)  # nosec B311 - seeded tie order, not security
    primary = spec.objectives[0]
    conflicts = {i.name: i.conflicts_with for i in spec.interventions}
    results: dict[tuple[str, ...], dict[str, Any]] = {}
    planned = _planned(spec)
    held_out_reservation = (
        planned["held_out"] if spec.acceptance and spec.reserve_held_out_attempts else 0
    )
    allocation = (
        _AdaptiveAllocation(runner, allocation_estimates, held_out_reservation)
        if allocation_estimates is not None
        else None
    )
    stop_reason = None
    selected: tuple[str, ...] = ()
    skipped_combination = None
    try:
        if allocation is not None:
            runner._check_budget()
            reason = allocation.reservation_limit(2 * len(spec.tuning_cases))
            if reason is not None:
                raise _StopSearchError(reason)
        results[()] = _measure(runner, (), spec.tuning_cases, "baseline")
        singles: list[tuple[str, ...]] = [(i.name,) for i in spec.interventions]
        rng.shuffle(singles)  # seeded: deterministic tie order, not a quality signal
        if allocation is None:
            for combo in singles:
                results[combo] = _measure(runner, combo, spec.tuning_cases, "single")
        else:
            baseline = results[()]
            if any(
                row["status"] != "ok" or row["metrics"].get(primary.metric) is None
                for row in baseline.values()
            ):
                raise _StopSearchError("incomplete_tuning_baseline")
            for combo in allocation.order(singles):
                rows = allocation.evaluate(combo, "single", baseline)
                if rows is not None:
                    results[combo] = rows
        selected, skipped_combination = _greedy(
            runner, spec, results, conflicts, primary, held_out_reservation, allocation
        )
        if not selected and allocation is not None and allocation.blocked is not None:
            raise _StopSearchError(allocation.blocked)
    except _StopSearchError as stop:
        stop_reason = stop.reason

    summaries = {combo: _summarize(row, results.get(()), spec) for combo, row in results.items()}
    pareto = _pareto(summaries, spec)
    held_out = None
    pairs: list[dict[str, Any]] = []
    if stop_reason is None and selected:
        try:
            if spec.acceptance is None:
                held_out = {
                    "baseline": _measure(runner, (), spec.held_out_cases, "held_out"),
                    "selected": _measure(runner, selected, spec.held_out_cases, "held_out"),
                }
            else:
                _paired(runner, selected, spec, pairs)
        except _StopSearchError as stop:
            stop_reason = stop.reason
    acceptance = None
    if spec.acceptance is not None and stop_reason is None and selected:
        acceptance = evaluate_acceptance(
            spec.acceptance,
            pairs,
            primary=primary.metric,
            direction=primary.direction,
            directions={o.metric: o.direction for o in spec.objectives},
        )
    decision = _decision(selected, summaries, held_out, spec, stop_reason, acceptance)
    elapsed = clock() - runner.started
    report = {
        "schema": SCHEMA,
        "specification": spec.frozen(),
        "stop_reason": stop_reason,
        "attempts": runner.attempts,
        "candidates": [
            {"interventions": list(combo), **summary}
            for combo, summary in sorted(
                summaries.items(), key=lambda item: (len(item[0]), item[0])
            )
        ],
        "pareto": [list(combo) for combo in pareto],
        "selected": list(selected),
        "held_out": _held_out_summary(held_out, spec)
        if held_out
        else ({"pairs": len(pairs), "acceptance": acceptance} if spec.acceptance else None),
        "decision": decision,
        "planned_attempts": planned,
        "budget": runner.budget_report(stop_reason),
        "overhead": {
            "attempts": len(runner.attempts),
            "elapsed_s": round(elapsed, 6),
            "evaluation_s": round(sum(a.get("evaluation_s", 0.0) for a in runner.attempts), 6),
            "measured_cost_usd": round(runner.measured_cost, 6)
            if spec.budget.max_cost_usd
            else None,
        },
        "deployed": False,
    }
    if skipped_combination is not None:
        report["skipped_combination"] = {
            "interventions": list(skipped_combination),
            "reason": "reserved_held_out_attempts",
        }
    if allocation is not None:
        report["allocation"] = {
            **allocation.report(),
            "latency_break_even": _latency_break_even(primary, acceptance, pairs, elapsed),
        }
    report["report_sha256"] = hashlib.sha256(
        json.dumps(_stable(report), sort_keys=True).encode("utf-8")
    ).hexdigest()
    return report


def _planned(spec: SearchSpec) -> dict[str, Any]:
    """Attempts each phase needs, fixed before the search starts.

    Combinations are chosen adaptively, so only their upper bound is known.
    """
    tuning, held = len(spec.tuning_cases), len(spec.held_out_cases)
    singles = len(spec.interventions)
    repetitions = 1 if spec.acceptance is None else spec.acceptance.repetitions
    return {
        "baseline": tuning,
        "single": tuning * singles,
        "combination_at_most": tuning * max(0, singles - 1) if spec.max_combination_size > 1 else 0,
        "held_out": 2 * held * repetitions,
    }


def _stable(report: dict[str, Any]) -> dict[str, Any]:
    """The report without wall-clock fields, for a reproducible digest."""
    copy = json.loads(json.dumps(report, default=str))
    copy.pop("overhead", None)
    budget = copy.get("budget") or {}
    budget.pop("time", None)
    for attempt in copy["attempts"]:
        attempt.pop("evaluation_s", None)
        attempt.pop("late_s", None)
        receipt = attempt.get("receipt")
        if isinstance(receipt, dict):
            receipt.pop("termination", None)
    return copy


def _measure(runner, combo, cases, phase) -> dict[str, Any]:
    return {case: runner.attempt(combo, case, phase) for case in cases}


def _latency_break_even(primary, acceptance, pairs, elapsed) -> dict[str, Any] | None:
    if (
        primary.metric != "runtime_ms"
        or primary.direction != "min"
        or acceptance is None
        or acceptance["verdict"] != "accepted"
    ):
        return None
    gains: dict[str, list[float]] = defaultdict(list)
    for pair in pairs:
        before, after = (pair[side]["metrics"]["runtime_ms"] for side in ("baseline", "candidate"))
        gains[pair["case"]].append(before - after)
    saved_ms = statistics.fmean(statistics.fmean(case) for case in gains.values())
    if saved_ms <= 0:
        return None
    overhead_ms = elapsed * 1_000
    projected_runs = overhead_ms / saved_ms
    if not math.isfinite(projected_runs) or projected_runs < 0:
        return None
    return {
        "search_elapsed_ms": round(overhead_ms, 6),
        "mean_paired_savings_ms": round(saved_ms, 6),
        "estimated_future_runs": math.ceil(projected_runs),
    }


class _AdaptiveAllocation:
    def __init__(
        self, runner: _Runner, estimates: Mapping[str, AllocationEstimate], reserved_attempts: int
    ) -> None:
        self.runner = runner
        self.spec = runner.spec
        self.reserved_attempts = reserved_attempts
        names = {item.name for item in self.spec.interventions}
        contract = self.spec.acceptance
        if not reserved_attempts or contract is None:
            raise SearchError(
                "adaptive allocation requires a frozen contract and held-out reservation"
            )
        self.contract = contract
        if (
            not isinstance(estimates, Mapping)
            or len(estimates) > len(names)
            or not estimates.keys() <= names
            or not all(isinstance(value, AllocationEstimate) for value in estimates.values())
        ):
            raise SearchError("allocation estimates must belong to eligible interventions")
        self.estimates = dict(estimates)
        self.decisions: list[dict[str, Any]] = []
        self.blocked: str | None = None

    def reservation_limit(self, requested: int) -> str | None:
        budget = self.spec.budget
        attempts = requested + self.reserved_attempts
        if len(self.runner.attempts) + attempts > budget.max_attempts:
            return "reserved_held_out_attempts"
        if budget.max_cost_usd is not None:
            bound = self.runner.evaluator.max_attempt_cost_usd
            if bound is None:
                return "unbounded_held_out_cost"
            if self.runner.cost_upper_bound + attempts * bound > budget.max_cost_usd + 1e-12:
                return "reserved_held_out_cost"
        return None

    def _priority(self, combo: tuple[str, ...]) -> tuple[int, float]:
        budget = self.spec.budget
        prior = self.estimates.get(combo[0])
        if prior is None or (budget.max_cost_usd is not None and prior.expected_cost_usd is None):
            return 1, 0.0
        low, high = prior.gain_interval_pct
        benefit = prior.verified_probability * (low / 2 + high / 2)
        if benefit <= 0:
            return 1, 0.0
        share = min(1e9, prior.expected_duration_s / budget.max_elapsed_s)
        if budget.max_cost_usd is not None and prior.expected_cost_usd is not None:
            share += min(1e9, prior.expected_cost_usd / budget.max_cost_usd)
        score = math.log(benefit) - math.log(max(share, 1 / budget.max_attempts))
        return 0, -score

    def order(self, singles: list[tuple[str, ...]]) -> list[tuple[str, ...]]:
        scheduled = []
        for combo in singles:
            prior = self.estimates.get(combo[0])
            if prior is not None and (
                prior.verified_probability == 0 or prior.gain_interval_pct[1] <= 0
            ):
                self._record(combo, "single", "deferred", "nonpositive_prior", 0)
            else:
                scheduled.append(combo)
        return sorted(scheduled, key=self._priority)

    def _record(self, combo, phase, status, reason, count):
        self.decisions.append(
            {
                "interventions": list(combo),
                "phase": phase,
                "status": status,
                "reason": reason,
                "attempts": count,
                "planned_attempts": len(self.spec.tuning_cases),
            }
        )

    def evaluate(self, combo, phase, baseline) -> dict[str, Any] | None:
        reason = self.reservation_limit(len(self.spec.tuning_cases))
        if reason is not None:
            self.blocked = reason
            self._record(combo, phase, "deferred", reason, 0)
            return None
        start = len(self.runner.attempts)
        rows = {}
        try:
            for case in self.spec.tuning_cases:
                row = self.runner.attempt(combo, case, phase)
                reason = self._rejection(row, baseline[case])
                if reason is not None:
                    self._record(combo, phase, "stopped", reason, len(self.runner.attempts) - start)
                    return None
                rows[case] = row
        except _StopSearchError as stop:
            self._record(
                combo, phase, "interrupted", stop.reason, len(self.runner.attempts) - start
            )
            raise
        self._record(combo, phase, "completed", None, len(rows))
        return rows

    def _rejection(self, row: dict[str, Any], baseline: dict[str, Any]) -> str | None:
        if row["status"] != "ok":
            return "tuning_execution_failed"
        contract = self.contract
        quality = row["metrics"]["quality"]
        if (
            (contract.min_quality is not None and quality < contract.min_quality)
            or baseline["metrics"]["quality"] - quality
            > min(self.spec.quality_floor, contract.max_quality_drop) + 1e-12
            or any(row.get("checks", {}).get(name) is False for name in contract.required_checks)
        ):
            return "tuning_quality_failed"
        if row["metrics"].get(self.spec.objectives[0].metric) is None:
            return "missing_tuning_objective"
        return None

    def report(self) -> dict[str, Any]:
        bound = self.runner.evaluator.max_attempt_cost_usd
        return {
            "policy": "adaptive_tuning/v1",
            "reserved_held_out_attempts": self.reserved_attempts,
            "reserved_held_out_cost_usd": _number(bound * self.reserved_attempts)
            if bound is not None and self.spec.budget.max_cost_usd is not None
            else None,
            "estimates": {name: asdict(estimate) for name, estimate in self.estimates.items()},
            "decisions": self.decisions,
        }


def _paired(runner, selected, spec, pairs) -> None:
    """Repeated, counterbalanced held-out pairs: who runs first alternates.

    Pairs are appended as they finish, so a search stopped part-way still
    reports how far it got.
    """
    for repetition in range(spec.acceptance.repetitions):
        for index, case in enumerate(spec.held_out_cases):
            order = "baseline_first" if (repetition + index) % 2 == 0 else "candidate_first"
            sides = [((), "baseline"), (selected, "candidate")]
            if order == "candidate_first":
                sides.reverse()
            records = {}
            for combo, side in sides:
                extra = {"repetition": repetition, "order": order, "side": side}
                records[side] = runner.attempt(combo, case, "held_out", extra)
            pairs.append({"case": case, "repetition": repetition, **records})


def _greedy(
    runner,
    spec,
    results,
    conflicts,
    primary,
    held_out_reservation: int,
    allocation: _AdaptiveAllocation | None = None,
) -> tuple[tuple[str, ...], tuple[str, ...] | None]:
    baseline = _summarize(results[()], None, spec)
    acceptable = [
        combo
        for combo in results
        if combo and _summarize(results[combo], results[()], spec)["quality_ok"]
    ]
    scored = [
        (combo, _summarize(results[combo], results[()], spec)["means"].get(primary.metric))
        for combo in acceptable
    ]
    scored = [(combo, value) for combo, value in scored if value is not None]
    base_value = baseline["means"].get(primary.metric)
    if not scored or base_value is None:
        return (), None
    better = lambda a, b: a < b if primary.direction == "min" else a > b  # noqa: E731
    scored.sort(key=lambda item: item[1] if primary.direction == "min" else -item[1])
    current, current_value = scored[0]
    if not better(current_value, base_value):
        return (), None
    for candidate, _ in scored[1:]:
        if len(current) >= spec.max_combination_size:
            break
        name = candidate[0]
        if any(name in conflicts[m] or m in conflicts[name] for m in current):
            continue
        combo = tuple(sorted((*current, name)))
        if combo in results:
            continue
        # Evaluate a combination on all tuning cases or keep the best known candidate.
        if allocation is not None:
            rows = allocation.evaluate(combo, "combination", results[()])
            if rows is None:
                continue
        elif (
            held_out_reservation
            and len(runner.attempts) + len(spec.tuning_cases) + held_out_reservation
            > spec.budget.max_attempts
        ):
            return current, combo
        else:
            rows = _measure(runner, combo, spec.tuning_cases, "combination")
        results[combo] = rows
        summary = _summarize(results[combo], results[()], spec)
        value = summary["means"].get(primary.metric)
        if summary["quality_ok"] and value is not None and better(value, current_value):
            current, current_value = combo, value
    return current, None


def _summarize(rows, baseline_rows, spec) -> dict[str, Any]:
    ok = {case: row for case, row in rows.items() if row["status"] == "ok"}
    complete = len(ok) == len(rows)
    means = {}
    for metric in ["quality", *(o.metric for o in spec.objectives)]:
        values = [row["metrics"].get(metric) for row in ok.values()]
        known = [v for v in values if v is not None]
        means[metric] = (
            round(statistics.fmean(known), 6)
            if known and len(known) == len(values) and complete
            else None
        )
    quality_ok = complete
    regressions = []
    if baseline_rows is not None:
        for case, row in rows.items():
            base = baseline_rows.get(case)
            if row["status"] != "ok" or base is None or base["status"] != "ok":
                quality_ok = False
                continue
            drop = base["metrics"]["quality"] - row["metrics"]["quality"]
            if drop > spec.quality_floor + 1e-12:
                quality_ok = False
                regressions.append({"case": case, "quality_drop": round(drop, 6)})
    return {
        "complete": complete,
        "failed_cases": sorted(case for case, row in rows.items() if row["status"] != "ok"),
        "means": means,
        "quality_ok": quality_ok,
        "quality_regressions": regressions,
    }


def _pareto(summaries, spec) -> list[tuple[str, ...]]:
    eligible = {
        combo: summary
        for combo, summary in summaries.items()
        if summary["quality_ok"] or combo == ()
        if all(summary["means"].get(o.metric) is not None for o in spec.objectives)
    }

    def dominates(a, b) -> bool:
        no_worse, better = True, False
        for objective in spec.objectives:
            x, y = a["means"][objective.metric], b["means"][objective.metric]
            if objective.direction == "max":
                x, y = -x, -y
            if x > y:
                no_worse = False
            if x < y:
                better = True
        return no_worse and better

    front = [
        combo
        for combo, summary in eligible.items()
        if not any(dominates(other, summary) for key, other in eligible.items() if key != combo)
    ]
    return sorted(front, key=lambda combo: (len(combo), combo))


def _held_out_summary(held_out, spec) -> dict[str, Any]:
    base = _summarize(held_out["baseline"], None, spec)
    selected = _summarize(held_out["selected"], held_out["baseline"], spec)
    gains: dict[str, float | None] = {}
    for objective in spec.objectives:
        b, s = base["means"].get(objective.metric), selected["means"].get(objective.metric)
        if b is None or s is None:
            gains[objective.metric] = None
        else:
            gains[objective.metric] = round((b - s) if objective.direction == "min" else (s - b), 6)
    return {"baseline": base, "selected": selected, "net_gain": gains}


def _decision(selected, summaries, held_out, spec, stop_reason, acceptance=None) -> dict[str, Any]:
    policy = "acceptance_contract" if spec.acceptance is not None else "legacy_positive_mean_gain"
    if stop_reason is not None:
        return {
            "status": "incomplete",
            "reason": f"the search stopped early: {stop_reason}",
            "recommendation": None,
            "policy": policy,
        }
    if not selected:
        return {
            "status": "no_improvement",
            "reason": "no intervention improved the primary objective without a quality regression",
            "recommendation": None,
            "policy": policy,
        }
    interaction = _interaction(selected, summaries, spec)
    if acceptance is not None:
        verdict = acceptance["verdict"]
        if verdict == "accepted":
            return {
                "status": "recommend_for_review",
                "reason": "met the frozen acceptance contract on repeated held-out pairs",
                "recommendation": list(selected),
                "interaction": interaction,
                "policy": policy,
            }
        reasons = acceptance[
            "rejected_because" if verdict == "rejected" else "indeterminate_because"
        ]
        return {
            "status": verdict,
            "reason": reasons[0] if reasons else verdict,
            "recommendation": None,
            "policy": policy,
        }
    held = _held_out_summary(held_out, spec)
    primary = spec.objectives[0].metric
    if not held["selected"]["quality_ok"]:
        return {
            "status": "rejected",
            "reason": "the selected combination regressed quality on held-out cases",
            "recommendation": None,
            "policy": policy,
        }
    gain = held["net_gain"].get(primary)
    if gain is None or gain <= 0:
        return {
            "status": "rejected",
            "reason": "the selected combination did not improve the primary objective on held-out cases",
            "recommendation": None,
            "policy": policy,
        }
    return {
        "status": "recommend_for_review",
        "reason": "improved the primary objective on held-out cases without a quality regression; "
        "no practical threshold or uncertainty was required (no acceptance contract)",
        "recommendation": list(selected),
        "interaction": interaction,
        "policy": policy,
    }


def _interaction(selected, summaries, spec) -> float | None:
    """The combination's tuning gain minus the sum of its parts' gains."""
    primary = spec.objectives[0].metric
    parts = [(name,) for name in selected]
    if len(selected) < 2 or not all(p in summaries for p in parts):
        return None
    base = summaries[()]["means"].get(primary)
    whole = summaries[tuple(selected)]["means"].get(primary)
    singles = [summaries[p]["means"].get(primary) for p in parts]
    if base is None or whole is None or None in singles:
        return None
    sign = 1 if spec.objectives[0].direction == "min" else -1
    combined_gain = sign * (base - whole)
    sum_parts = sum(sign * (base - single) for single in singles)
    return round(combined_gain - sum_parts, 6)


__all__ = [
    "AttemptContext",
    "AttemptFailedError",
    "Evaluator",
    "Intervention",
    "Objective",
    "SCHEMA",
    "SearchBudget",
    "SearchError",
    "SearchSpec",
    "process_evaluator",
    "run_search",
]
