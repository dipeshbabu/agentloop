"""Evaluate contention predictions on held-out CPU and local wait workloads."""

from __future__ import annotations

import argparse
import itertools
import json
import platform
import statistics
import time
from dataclasses import asdict, dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path

from agentloop import conditioned_calibration
from agentloop.acceptance import AcceptanceContract, evaluate_acceptance
from agentloop.contention import (
    ContentionScenario,
    OperationDemand,
    Parameter,
    Pool,
    estimate_contention,
)
from agentloop.events import AgentEvent
from agentloop.experiment_types import fingerprint
from agentloop.harness import Harness, HarnessConfig
from agentloop.scheduling_types import ScheduleConfig, ToolCall
from agentloop.tool_scheduling import ToolScheduler, scheduling_policy
from agentloop.tracer import AgentTrace

REPETITIONS = 4


@dataclass(frozen=True)
class Case:
    id: str
    family: str
    jobs: tuple[int, ...]


def _task_sets():
    development = [
        Case(f"{family}-dev-{index}", family, tuple(base + j * spread for j in range(8)))
        for family, controls in (("cpu", ((400, 40), (700, 70), (900, 31))),
                                 ("wait", ((2, 1), (4, 1), (6, 1))))
        for index, (base, spread) in enumerate(controls)
    ]  # fmt: skip
    held_out = [
        Case(f"{family}-held-{index}", family, tuple(base + j * spread for j in range(size)))
        for family, controls in (("cpu", ((450, 11, 6), (600, 37, 9), (1100, 53, 12))),
                                 ("wait", ((3, 1, 6), (5, 1, 9), (4, 1, 12))))
        for index, (base, spread, size) in enumerate(controls)
    ]  # fmt: skip
    return development, held_out


def _observe(case, slots):
    durations: dict[str, float] = {}
    config = ScheduleConfig("contention-study", "1", "synthetic-tools", max_concurrency=slots)
    scheduler = ToolScheduler(
        Harness(HarnessConfig(mode="enforce", policies=(scheduling_policy(config),))).start_run(),
        config=config,
    )

    def callback(span, work):
        def invoke(context):
            started = time.perf_counter_ns()
            if case.family == "cpu":
                output = sum(value % 7 for value in range(work))
            else:
                time.sleep(work / 1000)
                output = work * 2
            durations[span] = (time.perf_counter_ns() - started) / 1_000_000
            return output

        return invoke

    calls = [
        ToolCall(f"job-{index}", callback(f"job-{index}", work), depends_on=(), reads=(),
                 writes=(), concurrent=True, effect="read_only")
        for index, work in enumerate(case.jobs)
    ]  # fmt: skip
    started = time.perf_counter_ns()
    try:
        result = scheduler.execute(calls)
    except Exception as error:  # noqa: BLE001 - preserve failed paired runs
        return {"status": "failed", "reason": type(error).__name__, "checks": {}, "metrics": {}}
    runtime = (time.perf_counter_ns() - started) / 1_000_000
    expected = [
        (work // 7) * 21 + ((work % 7) * ((work % 7) - 1)) // 2
        if case.family == "cpu"
        else work * 2
        for work in case.jobs
    ]
    correct = [outcome.value for outcome in result.outcomes] == expected
    return {
        "status": "ok" if result.completed else "failed",
        "metrics": {"runtime_ms": runtime, "quality": float(correct)},
        "checks": {"complete_and_correct": result.completed and correct},
        "service_ms": [durations.get(f"job-{index}") for index in range(len(case.jobs))],
    }


def _measure(cases):
    pairs = []
    for case in cases:
        for index in range(REPETITIONS):
            first, second = (("baseline", "candidate") if index % 2 == 0
                             else ("candidate", "baseline"))  # fmt: skip
            results = {
                arm: _observe(case, 1 if arm == "baseline" else 4) for arm in (first, second)
            }
            pairs.append({"case": case.id, "family": case.family, "repetition": index,
                          "first": first, **results})  # fmt: skip
    return pairs


def _valid(row):
    return row["status"] == "ok" and row["checks"].get("complete_and_correct") is True


def _fit_service(cases, pairs):
    by_id = {case.id: case for case in cases}
    parameters = {}
    for family in ("cpu", "wait"):
        unit = []
        dispatch: dict[str, list[float]] = {"baseline": [], "candidate": []}
        for pair in pairs:
            if pair["family"] != family:
                continue
            jobs = by_id[pair["case"]].jobs
            for arm in dispatch:
                row = pair[arm]
                if not _valid(row):
                    continue
                service = row["service_ms"]
                if arm == "baseline":
                    unit.extend(value / work for value, work in zip(service, jobs, strict=True))
                effective_slots = 1 if arm == "baseline" or family == "cpu" else 4
                work_bound = max(sum(service) / effective_slots, max(service))
                dispatch[arm].append(max(0, row["metrics"]["runtime_ms"] - work_bound) / len(jobs))
        if not unit or not all(dispatch.values()):
            raise ValueError(f"development had insufficient successful {family} runs")
        parameters[family] = {
            "ms_per_unit": statistics.median(unit),
            "dispatch_ms": {arm: statistics.median(values) for arm, values in dispatch.items()},
        }
    return parameters


def _model_trace(case, service):
    """Represent the frozen development-derived timing inputs with native tool spans."""
    origin = datetime(2026, 1, 1, tzinfo=UTC)
    trace = AgentTrace(case.id, run_id=case.id, started_at=origin.isoformat())
    offset = 0.0
    for name, duration in service.items():
        start = (origin + timedelta(milliseconds=offset)).isoformat()
        offset += duration
        end = (origin + timedelta(milliseconds=offset)).isoformat()
        trace.add_event(AgentEvent(
            name, case.id, "tool_call", name, start, end, duration,
            metadata={"depends_on": [], "agentloop.effects": {"effect": "none"}},
        ))  # fmt: skip
    return trace


def _prediction(case, parameters):
    development = parameters[case.family]
    source = f"{case.family}-development-only"
    work = {f"job-{index}": value * development["ms_per_unit"]
            for index, value in enumerate(case.jobs)}  # fmt: skip
    estimates = {name: Parameter(value, "estimated", source) for name, value in work.items()}

    def configuration(arm):
        capacity = 1 if arm == "baseline" or case.family == "cpu" else 4
        return ContentionScenario(
            arm,
            "warm",
            Parameter(1 if arm == "baseline" else 4, "declared", "protocol"),
            {
                "shared": Pool(
                    "cpu" if case.family == "cpu" else "worker",
                    Parameter(capacity, "declared", "protocol"),
                )
            },  # fmt: skip
            estimates,
            dispatch_ms=Parameter(development["dispatch_ms"][arm], "estimated", source),
        )

    return estimate_contention(
        _model_trace(case, work), parent=None,
        demands={name: OperationDemand({"shared": 1}) for name in work},
        baseline=configuration("baseline"), candidates=[configuration("candidate")],
    )  # fmt: skip


def _attempt_rows(case, pairs, estimate):
    for pair in pairs:
        if pair["case"] != case.id:
            continue
        for arm, prediction in (("baseline", estimate["baseline"]),
                                ("candidate", estimate["scenarios"][0])):  # fmt: skip
            observed = pair[arm]
            yield {
                "pass": arm,
                "task_cluster": case.id,
                "framework": case.family,
                "predicted": prediction.get("elapsed_ms"),
                "measured": observed["metrics"].get("runtime_ms"),
                "measured_basis": "observed" if _valid(observed) else "missing",
                "success": _valid(observed),
            }


def _summaries(rows):
    metrics = {}
    for predictor in ("no_change", "legacy", "constrained", "calibrated"):
        kept = [
            row for row in rows if row["actual_gain_ms"] is not None and row[predictor] is not None
        ]
        errors = [abs(row[predictor] - row["actual_gain_ms"]) for row in kept]
        nonzero = [error / abs(row["actual_gain_ms"])
                   for error, row in zip(errors, kept, strict=True) if row["actual_gain_ms"]]  # fmt: skip
        ranking = []
        for first, second in itertools.combinations(kept, 2):
            measured = first["actual_gain_ms"] - second["actual_gain_ms"]
            if measured:
                ordering = first[predictor] - second[predictor]
                ranking.append(float(measured * ordering > 0) if ordering else 0.5)
        metrics[predictor] = {
            "scored": len(kept),
            "abstained": len(rows) - len(kept),
            "mae_ms": statistics.mean(errors) if errors else None,
            "median_relative_error": statistics.median(nonzero) if nonzero else None,
            "sign_errors": sum((row[predictor] > 0) != (row["actual_gain_ms"] > 0) for row in kept),
            "pairwise_ranking_accuracy": statistics.mean(ranking) if ranking else None,
        }
    intervals = [
        row for row in rows if row["calibrated_interval_ms"] and row["actual_gain_ms"] is not None
    ]
    metrics["calibrated"]["interval_coverage"] = (
        statistics.mean(row["calibrated_interval_ms"][0] <= row["actual_gain_ms"]
                        <= row["calibrated_interval_ms"][1] for row in intervals) if intervals else None
    )  # fmt: skip
    return metrics


def run():
    development, held_out = _task_sets()
    contract = AcceptanceContract(
        5, min_quality=1, required_checks=("complete_and_correct",),
        repetitions=REPETITIONS, min_tasks=3,
    )  # fmt: skip
    plan = {
        "development": [asdict(case) for case in development],
        "held_out": [asdict(case) for case in held_out],
        "acceptance": contract.frozen(),
        "parallelism": 4,
        "comparators": ["no_change", "legacy", "constrained", "calibrated"],
        "legacy_inputs": "synthetic native timing windows from development-only service estimates",
    }
    plan_sha256 = fingerprint(plan)
    training = _measure(development)
    parameters = _fit_service(development, training)
    calibration_rows = [
        row
        for case in development
        for row in _attempt_rows(case, training, _prediction(case, parameters))
    ]
    calibration = conditioned_calibration.fit(
        calibration_rows, strata=(("pass", "framework"),), min_rows=4
    )
    frozen_predictions = {}
    for case in held_out:
        started = time.perf_counter_ns()
        estimate = _prediction(case, parameters)
        candidate, baseline = estimate["scenarios"][0], estimate["baseline"]
        left = conditioned_calibration.predict(
            calibration, {"pass": baseline["scenario"], "framework": case.family},
            baseline["elapsed_ms"], allow_unreviewed=True,
        )  # fmt: skip
        right = conditioned_calibration.predict(
            calibration, {"pass": candidate["scenario"], "framework": case.family},
            candidate["elapsed_ms"], allow_unreviewed=True,
        )  # fmt: skip
        calibrated = left["status"] == right["status"] == "calibrated"
        frozen_predictions[case.id] = {
            "receipt": estimate,
            "inference_ms": (time.perf_counter_ns() - started) / 1_000_000,
            "legacy": candidate["legacy_unconstrained"]["gain_ms"],
            "constrained": candidate["gain_ms"],
            "calibrated": left["prediction"] - right["prediction"] if calibrated else None,
            "calibrated_interval_ms": (
                [
                    left["interval"][0] - right["interval"][1],
                    left["interval"][1] - right["interval"][0],
                ]
                if calibrated
                else None
            ),
        }
    prediction_sha256 = fingerprint(frozen_predictions)
    measured = _measure(held_out)
    rows = []
    for case in held_out:
        pairs = [pair for pair in measured if pair["case"] == case.id]
        gains = [
            pair["baseline"]["metrics"]["runtime_ms"] - pair["candidate"]["metrics"]["runtime_ms"]
            for pair in pairs if _valid(pair["baseline"]) and _valid(pair["candidate"])
        ]  # fmt: skip
        rows.append({
            "case": case.id, "family": case.family, "matched_pairs": len(gains),
            "actual_gain_ms": statistics.median(gains) if gains else None,
            "no_change": 0.0, **frozen_predictions[case.id],
        })  # fmt: skip
    return {
        "schema": "agentloop.contention_benchmark/v1",
        "platform": platform.platform(),
        "python": platform.python_version(),
        "plan": plan,
        "plan_sha256": plan_sha256,
        "frozen_predictions_sha256": prediction_sha256,
        "development": training,
        "parameters": parameters,
        "calibration": calibration,
        "held_out": measured,
        "results": rows,
        "prediction_metrics": _summaries(rows),
        "acceptance": {
            family: evaluate_acceptance(
                contract,
                [pair for pair in measured if pair["family"] == family],
                primary="runtime_ms",
            )  # fmt: skip
            for family in ("cpu", "wait")
        },
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out", type=Path, required=True)
    args = parser.parse_args()
    report = run()
    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text(json.dumps(report, indent=2, sort_keys=True) + "\n",
                        encoding="utf-8", newline="\n")  # fmt: skip


if __name__ == "__main__":
    main()
