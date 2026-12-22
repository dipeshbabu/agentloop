"""Measure chronological optimizer learning under a matched local trial budget."""

from __future__ import annotations

import argparse
import hashlib
import json
import platform
import time
from dataclasses import replace
from pathlib import Path
from typing import Any

import agentloop
from agentloop.acceptance import AcceptanceContract, evaluate_acceptance
from agentloop.experience_ledger import (
    ExperienceScope,
    _action,
    build_snapshot,
    export_snapshot,
    from_search_report,
    source_digest,
)
from agentloop.experiment_artifacts import write_once
from agentloop.experiment_types import fingerprint
from agentloop.intervention_selector import MIN_INDEPENDENT_CASES
from agentloop.learning_round import EVALUATION_SCHEMA, LearningRound
from agentloop.offline_policy import freeze_offline_protocol
from agentloop.optimization_search import (
    Intervention,
    Objective,
    SearchBudget,
    SearchSpec,
    run_search,
)
from agentloop.version import __version__
from scripts.benchmark_offline_policy import (
    _METRIC,
    _capture_trials,
    _fixture,
    _measure,
    _paired_rows,
)

PROJECT = "chronological_retrieval"
VERSIONS = {
    "source": "fixture_revision_1",
    "framework": "python",
    "model": "not_applicable",
    "strategy": "seeded_greedy_search_v2",
}
_ALTERNATIVES = ("fast_partial", "heap")


def _elapsed(started: int) -> float:
    return (time.perf_counter_ns() - started) / 1_000_000


def _execute(action: str, task: dict[str, Any]) -> dict[str, Any]:
    if action == "fast_partial":
        return _measure("heap", {**task, "count": min(task["count"], 4)})
    return _measure(action, task)


def _groups(name: str, seed: int, count: int, *, shift: bool) -> dict[str, dict[str, Any]]:
    groups = {}
    for index in range(count):
        group = f"{name}-{index:02}"
        ids = [f"{group}-{suffix}" for suffix in ("tuning", "held-1", "held-2")]
        groups[group] = {
            task: _fixture(seed + 8 * (3 * index + offset) + (4 if shift and offset else 0))
            for offset, task in enumerate(ids)
        }
    return groups


def _learn(
    root: Path, groups: dict[str, dict[str, Any]], action: str, contract: AcceptanceContract
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    started = time.perf_counter_ns()
    rows = []
    attempts = 0
    for group, cases in groups.items():
        tuning, first, second = cases
        spec = SearchSpec(
            interventions=[Intervention(action)],
            tuning_cases=[tuning],
            held_out_cases=[first, second],
            objectives=[Objective(_METRIC)],
            acceptance=contract,
            budget=SearchBudget(max_attempts=2 + 4 * contract.repetitions),
            case_digests={case: fingerprint(task) for case, task in cases.items()},
        )

        def evaluate(actions, case):
            measured = _execute(actions[0] if actions else "sort", cases[case])
            if measured["status"] != "ok":
                return {"status": "error", "reason": "retrieval did not complete"}
            return {**measured["metrics"], "checks": measured["checks"]}

        report = run_search(spec, evaluate)
        write_once(root, f"native/{group}.json", report)
        attempts += len(report["attempts"])
        scope = ExperienceScope(PROJECT, "retrieval", group, "held_out", "synthetic")
        rows.extend(
            from_search_report(
                report,
                expected_sha256=source_digest(report),
                cases={
                    tuning: replace(scope, task_group_id=f"{group}-tuning", split="tuning"),
                    first: scope,
                    second: scope,
                },
                decision_scope=replace(scope, task_group_id=f"{group}-decision"),
                source_revision=VERSIONS["source"],
                framework_version=VERSIONS["framework"],
                model_version=VERSIONS["model"],
            )
        )
    return rows, {"attempt_count": attempts, "elapsed_ms": _elapsed(started), "bill_usd": None}


def _empirical(model: dict[str, Any]) -> str:
    by_token = {_action(PROJECT, action): action for action in _ALTERNATIVES}
    values = [
        (cohort["measured_gain_pct"]["median"], by_token[cohort["action_ids"][0]])
        for cohort in model["cohorts"].values()
        if cohort["support"] == "supported"
        and len(cohort["action_ids"]) == 1
        and cohort["action_ids"][0] in by_token
    ]
    return max(values)[1] if values and max(values)[0] > 0 else "sort"


def _prospective_evidence(round_, proposal, scorer, trials):
    pairs = []
    for row in trials:
        case = row["case"]
        pair = {"case": case, "repetition": row["repetition"]}
        for side, policy, action in (
            ("baseline", "baseline", "sort"),
            ("candidate", "adaptive", proposal["candidate"]["decisions"][case]),
        ):
            observed = row[policy]
            pair[side] = {
                "action": action,
                "status": observed["status"],
                "metrics": observed.get("metrics", {}),
                "checks": observed.get("checks", {}),
            }
        pairs.append(pair)
    return {
        "schema": EVALUATION_SCHEMA,
        "plan_sha256": round_.plan_sha256,
        "proposal_sha256": proposal["sha256"],
        "scorer_sha256": scorer,
        "pairs": pairs,
    }


def run_benchmark(directory: Path, *, repetitions: int = 4) -> dict[str, Any]:
    if type(repetitions) is not int or not 2 <= repetitions <= 8:
        raise ValueError("repetitions must be an integer from 2 to 8")
    contract = AcceptanceContract(
        10,
        min_quality=1,
        min_tasks=2,
        repetitions=repetitions,
        required_checks=("independent_ranking",),
    )
    fit = {
        "initial": (
            "fast_partial",
            _groups("initial-fit", 222_000, MIN_INDEPENDENT_CASES, shift=False),
        ),
        "adverse": (
            "fast_partial",
            _groups("drift-fit", 226_000, MIN_INDEPENDENT_CASES, shift=True),
        ),
        "expanded": ("heap", _groups("expanded-fit", 228_000, MIN_INDEPENDENT_CASES, shift=True)),
    }
    phases = (("early", 224_000), ("shift", 225_004), ("later", 230_004))
    evaluations = {
        name: {f"{name}-evaluation-{index}": _fixture(seed + index * 8) for index in range(4)}
        for name, seed in phases
    }
    validation = {
        "early": ("fast_partial", _groups("early-check", 223_000, 2, shift=False)),
        "shift": ("fast_partial", _groups("shift-check", 225_200, 2, shift=True)),
        "later": ("heap", _groups("later-check", 229_000, 2, shift=True)),
    }
    directory.mkdir(parents=True, exist_ok=False)
    runtime = Path(agentloop.__file__).resolve().parent
    plan: dict[str, Any] = {
        "schema": "agentloop.learning_curve_plan/v1",
        "phase_order": [name for name, _ in phases],
        "contract": contract.frozen(),
        "fit": fit,
        "validation": validation,
        "evaluation": evaluations,
        "strategy_versions": VERSIONS,
        "agentloop_version": __version__,
        "runtime_source_sha256": {
            name: hashlib.sha256((runtime / name).read_bytes()).hexdigest()
            for name in (
                "acceptance.py",
                "learning_round.py",
                "optimization_search.py",
                "outcome_models.py",
                "intervention_selector.py",
            )
        },
        "candidate_trials_per_policy": 1,
        "evaluation_attempt_budget_per_policy": 8 * repetitions,
        "fixed_policies": {
            "static": "fast_partial",
            "fixed_heap": "heap",
            "noop": "sort",
            "harmful": "unranked",
        },
        "source_sha256": {
            path.name: hashlib.sha256(path.read_bytes()).hexdigest()
            for path in (Path(__file__), Path(__file__).with_name("benchmark_offline_policy.py"))
        },
        "platform": platform.platform(),
        "python": platform.python_version(),
    }
    write_once(directory, "plan.json", plan)
    training_rows: list[dict[str, Any]] = []
    series = []
    cumulative: dict[str, dict[str, Any]] = {}
    previous = None
    for name, _ in phases:
        acquisition = {}
        for label in (
            ("initial",) if name == "early" else ("adverse", "expanded") if name == "later" else ()
        ):
            chosen, groups = fit[label]
            collected, acquisition[label] = _learn(directory, groups, chosen, contract)
            training_rows.extend(collected)
        validation_action, validation_groups = validation[name]
        checked, acquisition["validation"] = _learn(
            directory, validation_groups, validation_action, contract
        )
        training = build_snapshot(PROJECT, training_rows)
        validation_snapshot = build_snapshot(PROJECT, checked)
        export_snapshot(directory / "snapshots", training, project_id=PROJECT)
        export_snapshot(directory / "snapshots", validation_snapshot, project_id=PROJECT)
        cases = evaluations[name]
        scorer = fingerprint({case: task["expected"] for case, task in cases.items()})
        protocol = freeze_offline_protocol(
            project=PROJECT,
            metric=_METRIC,
            scorer_sha256=scorer,
            splits={"fit": {}, "validation": {}, "evaluation": {case: [case] for case in cases}},
        )
        round_ = LearningRound.prepare(
            directory / "rounds",
            project_id=PROJECT,
            round_id=name,
            application_id="retrieval",
            evidence_kind="synthetic",
            versions=VERSIONS,
            protocol=protocol,
            case_digests={case: fingerprint(task) for case, task in cases.items()},
            action_order=["sort", *_ALTERNATIVES],
            training=training,
            validation=validation_snapshot,
            acceptance=contract,
            objective=Objective(_METRIC),
            attempt_budget=8 * repetitions,
            previous_review=previous,
        )
        started = time.perf_counter_ns()
        proposal = round_.fit(training, validation_snapshot)
        fit_ms = _elapsed(started)
        started = time.perf_counter_ns()
        empirical = _empirical(proposal["model"])
        selection_ms = _elapsed(started)
        actions = {
            "baseline": dict.fromkeys(cases, "sort"),
            "adaptive": proposal["candidate"]["decisions"],
            "empirical": dict.fromkeys(cases, empirical),
            **{
                policy: dict.fromkeys(cases, action)
                for policy, action in plan["fixed_policies"].items()
            },
        }
        write_once(directory, f"rounds-evidence/{name}/choices.json", actions)
        trials = _capture_trials(
            directory,
            f"rounds-evidence/{name}/attempts.json",
            cases,
            actions,
            repetitions,
            measure=_execute,
        )
        prospective = _prospective_evidence(round_, proposal, scorer, trials)
        assessed = round_.evaluate(prospective, expected_sha256=fingerprint(prospective))
        outcomes = _round_outcomes(
            trials,
            actions,
            contract,
            acquired=acquisition,
            fit_ms=fit_ms,
            empirical_ms=selection_ms,
            cumulative=cumulative,
        )
        review = round_.review(
            approved=assessed["reviewable_improvement"] and outcomes["adaptive"]["verified"],
            reviewer_ref=f"{name}-fixture-review",
        )
        previous = (name, review["sha256"])
        series.append(
            {
                "round": name,
                "plan_sha256": round_.plan_sha256,
                "review_sha256": review["sha256"],
                "draft_selection": proposal["selection"],
                "outcomes": outcomes,
                "fitting": acquisition,
                "calibration": proposal["validation"],
            }
        )
    result = {
        "schema": "agentloop.learning_curve/v1",
        "plan_sha256": fingerprint(plan),
        "rounds": series,
        "cost_usd": None,
        "paid_provider_calls": 0,
        "limits": "Synthetic retrieval, measured locally under fixed budgets and independent exact ranking.",
    }
    write_once(directory, "learning-curve.json", result)
    return result


def _round_outcomes(trials, actions, contract, *, acquired, fit_ms, empirical_ms, cumulative):
    comparisons = {
        policy: evaluate_acceptance(
            contract, _paired_rows(trials, "baseline", policy), primary=_METRIC
        )
        for policy in actions
        if policy != "baseline"
    }
    control_qualified = comparisons["noop"]["verdict"] != "accepted" and all(
        row["noop"].get("checks", {}).get("independent_ranking") is True for row in trials
    )
    known_opportunities = sum(
        control_qualified and comparisons[name]["verdict"] == "accepted"
        for name in ("static", "fixed_heap")
    )
    fit_overhead = sum(row["elapsed_ms"] for row in acquired.values())
    outcomes = {}
    for policy, judgement in comparisons.items():
        chosen = next(iter(actions[policy].values()))
        verified = control_qualified and chosen != "sort" and judgement["verdict"] == "accepted"
        overhead = (
            fit_overhead + (fit_ms if policy == "adaptive" else fit_ms + empirical_ms)
            if policy in {"adaptive", "empirical"}
            else 0.0
        )
        rows = _paired_rows(trials, "baseline", policy)
        saved_ms = (
            sum(
                row["baseline"]["metrics"][_METRIC] - row["candidate"]["metrics"][_METRIC]
                for row in rows
            )
            if verified
            else 0.0
        )
        measured_ms = sum(
            row[side].get("metrics", {}).get(_METRIC, 0.0)
            for row in rows
            for side in ("baseline", "candidate")
        )
        history = cumulative.setdefault(
            policy,
            {
                "trials": 0,
                "net_ms": 0.0,
                "elapsed_ms": 0.0,
                "first_trial": None,
                "first_verified_ms": None,
            },
        )
        history["trials"] += 1
        history["elapsed_ms"] += measured_ms + overhead
        history["net_ms"] += saved_ms - overhead
        if verified and history["first_trial"] is None:
            history["first_trial"] = history["trials"]
            history["first_verified_ms"] = history["elapsed_ms"]
        outcomes[policy] = {
            "action": chosen,
            "acceptance": judgement,
            "verified": verified,
            "control_qualified": control_qualified,
            "independent_tasks": len(actions[policy]),
            "measured_attempts": len(trials),
            "quality_failures": sum(
                row["candidate"].get("checks", {}).get("independent_ranking") is False
                for row in rows
            ),
            "precision_on_this_trial": float(verified)
            if chosen != "sort" and control_qualified and judgement["verdict"] != "indeterminate"
            else None,
            "recall_of_verified_alternatives": int(verified) / known_opportunities
            if known_opportunities and judgement["verdict"] != "indeterminate"
            else None,
            "fitting_and_selection_ms": overhead,
            "verified_sample_savings_ms": saved_ms,
            "cumulative_net_sample_ms": history["net_ms"],
            "attempts_to_first_verified": history["first_trial"],
            "time_to_first_verified_ms": history["first_verified_ms"],
        }
    return outcomes


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--repetitions", type=int, default=4)
    args = parser.parse_args()
    result = run_benchmark(args.out, repetitions=args.repetitions)
    print(
        json.dumps(
            {
                row["round"]: {name: item["verified"] for name, item in row["outcomes"].items()}
                for row in result["rounds"]
            }
        )
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
