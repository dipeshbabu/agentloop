"""Compare static and calibrated trial ordering on fresh local retrieval tasks."""

from __future__ import annotations

import argparse
import hashlib
import json
import platform
import time
from dataclasses import asdict
from pathlib import Path
from typing import Any

from agentloop.acceptance import AcceptanceContract, evaluate_acceptance
from agentloop.experiment_artifacts import write_once
from agentloop.experiment_types import fingerprint
from agentloop.intervention_selector import (
    CALIBRATED,
    MIN_INDEPENDENT_CASES,
    STATIC,
    CalibratedEstimate,
    replay_selection,
    select_intervention,
)
from agentloop.optimization_search import Intervention
from agentloop.study_statistics import task_weighted_summary
from scripts.benchmark_offline_policy import (
    _ACTIONS,
    _METRIC,
    _capture_trials,
    _fixture,
    _paired_rows,
)

_EVALUATION_CASES = 12
_ATTEMPT_BUDGET = 1


def _contract(min_tasks: int, repetitions: int) -> AcceptanceContract:
    return AcceptanceContract(
        5.0,
        min_quality=1.0,
        min_tasks=min_tasks,
        repetitions=repetitions,
        required_checks=("independent_ranking",),
    )


def _estimate(
    action: str,
    attempts: list[dict[str, Any]],
    groups: dict[str, list[str]],
    *,
    key: str,
    contract: AcceptanceContract,
) -> tuple[CalibratedEstimate, dict[str, Any]]:
    reports = {}
    failures = set()
    quality_complete = True
    rows_by_case: dict[str, list[dict[str, Any]]] = {
        case: [] for ids in groups.values() for case in ids
    }
    for row in attempts:
        rows_by_case[row["case"]].append(row)
    for group, ids in groups.items():
        rows = [row for case in ids for row in rows_by_case[case]]
        reports[group] = evaluate_acceptance(
            contract, _paired_rows(rows, "sort", action), primary=_METRIC
        )
        for row in rows:
            observed = row[action].get("checks", {}).get("independent_ranking")
            if observed is None:
                quality_complete = False
            elif observed is False:
                failures.add(group)
    effects = [
        (group, report["effect"]["case_summary"]["mean"]) for group, report in reports.items()
    ]
    band = task_weighted_summary(
        effects,
        {
            "confidence": contract.confidence,
            "samples": contract.bootstrap_samples,
            "seed": contract.seed,
        },
    )["interval"]
    outcomes = [report["verdict"] for report in reports.values()]
    estimate = CalibratedEstimate(
        calibration_key=key,
        independent_cases=band["task_count"],
        quality_failures=len(failures) if quality_complete or failures else None,
        verified_probability=(outcomes.count("accepted") + 1) / (len(outcomes) + 2)
        if "indeterminate" not in outcomes
        else None,
        net_value_interval=(band["lower"], band["upper"]) if band["status"] == "computed" else None,
    )
    return estimate, reports


def run_benchmark(directory: Path, *, repetitions: int = 6) -> dict[str, Any]:
    if type(repetitions) is not int or not 2 <= repetitions <= 12:
        raise ValueError("repetitions must be an integer from 2 to 12")
    groups = {
        f"fit-{index}": [f"fit-{index}-first", f"fit-{index}-second"]
        for index in range(MIN_INDEPENDENT_CASES)
    }
    fit_ids = [case for ids in groups.values() for case in ids]
    fitting = {case: _fixture(17_101 + index * 17) for index, case in enumerate(fit_ids)}
    evaluation = {
        f"held-out-{index:02}": _fixture(91_103 + index * 19) for index in range(_EVALUATION_CASES)
    }
    trial_contract = _contract(_EVALUATION_CASES, repetitions)
    fit_contract = _contract(2, repetitions)
    directory.mkdir(parents=True, exist_ok=False)
    plan = {
        "schema": "agentloop.selector_benchmark_plan/v1",
        "fit_groups": groups,
        "fit_workload": fitting,
        "evaluation_workload": evaluation,
        "fit_contract": fit_contract.frozen(),
        "evaluation_contract": trial_contract.frozen(),
        "attempt_budget": _ATTEMPT_BUDGET,
        "eligible_actions": list(_ACTIONS),
        "source_sha256": {
            path.name: hashlib.sha256(path.read_bytes()).hexdigest()
            for path in (Path(__file__), Path(__file__).with_name("benchmark_offline_policy.py"))
        },
        "platform": platform.platform(),
        "python": platform.python_version(),
    }
    write_once(directory, "plan.json", plan)
    training = _capture_trials(
        directory,
        "fit-attempts.json",
        fitting,
        {action: dict.fromkeys(fitting, action) for action in _ACTIONS},
        repetitions,
    )
    plan_digest = fingerprint(plan)
    fit_digest = fingerprint(training)
    calibration_key = fingerprint({"plan": plan_digest, "fit_attempts": fit_digest})
    estimates = {}
    native_fit = {}
    for action in _ACTIONS:
        estimates[action], native_fit[action] = _estimate(
            action, training, groups, key=calibration_key, contract=fit_contract
        )
    write_once(
        directory,
        "calibration.json",
        {
            "key": calibration_key,
            "fit_attempts_sha256": fit_digest,
            "estimates": {name: asdict(estimate) for name, estimate in estimates.items()},
            "fit_decisions": native_fit,
        },
    )

    decisions = {}
    selection_time = {}
    actions = [Intervention(action) for action in _ACTIONS]
    for policy in (STATIC, CALIBRATED):
        started = time.perf_counter_ns()
        decision = select_intervention(
            actions,
            remaining_attempts=_ATTEMPT_BUDGET,
            policy=policy,
            calibration_key=calibration_key,
            estimates=estimates,
        )
        selection_time[policy.policy_id] = (time.perf_counter_ns() - started) / 1_000_000
        replay_selection(decision)
        decisions[policy.policy_id] = decision
    write_once(directory, "selection.json", decisions)

    planned = {
        "baseline": dict.fromkeys(evaluation, "sort"),
        **{
            name: dict.fromkeys(evaluation, decision["selected"])
            for name, decision in decisions.items()
        },
    }
    trials = _capture_trials(
        directory, "evaluation-attempts.json", evaluation, planned, repetitions
    )
    comparisons = {}
    for name, decision in decisions.items():
        action = decision["selected"]
        dispatched = action is not None
        acceptance = (
            evaluate_acceptance(
                trial_contract, _paired_rows(trials, "baseline", name), primary=_METRIC
            )
            if dispatched
            else None
        )
        verified = int(
            action != "sort" and acceptance is not None and acceptance["verdict"] == "accepted"
        )
        quality_failures = sum(
            row[name].get("checks", {}).get("independent_ranking") is False
            for row in trials
            if name in row
        )
        comparisons[name] = {
            "selected": action,
            "selection_reason": decision["reason"],
            "selection_overhead_ms": selection_time[name],
            "attempt_budget": _ATTEMPT_BUDGET,
            "trials_dispatched": int(dispatched),
            "attempts_to_first_verified": 1 if verified else None,
            "verified_improvement_rate": verified / _ATTEMPT_BUDGET,
            "abstained_trials": int(not dispatched),
            "quality_failures": quality_failures,
            "acceptance": acceptance,
        }
    report = {
        "schema": "agentloop.selector_benchmark/v1",
        "plan_sha256": plan_digest,
        "fit_attempts_sha256": fit_digest,
        "selection_sha256": fingerprint(decisions),
        "evaluation_attempts_sha256": fingerprint(trials),
        "observed_cost_usd": None,
        "paid_provider_calls": 0,
        "comparison": comparisons,
    }
    write_once(directory, "report.json", report)
    return report


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--repetitions", type=int, default=6)
    args = parser.parse_args()
    report = run_benchmark(args.out, repetitions=args.repetitions)
    print(
        json.dumps(
            {
                name: {
                    "selected": row["selected"],
                    "verified_improvement_rate": row["verified_improvement_rate"],
                }
                for name, row in report["comparison"].items()
            }
        )
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
