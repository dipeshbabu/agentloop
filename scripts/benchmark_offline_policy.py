"""Compare frozen retrieval policies under the same local attempt budget."""

from __future__ import annotations

import argparse
import hashlib
import heapq
import json
import platform
import time
from collections.abc import Callable
from pathlib import Path
from statistics import fmean
from typing import Any

from agentloop.acceptance import AcceptanceContract, evaluate_acceptance
from agentloop.experiment_artifacts import write_once
from agentloop.experiment_types import fingerprint
from agentloop.offline_policy import (
    FIXTURE_SCHEMA,
    LOG_SCHEMA,
    evaluate_logged_policy,
    freeze_offline_policy,
    freeze_offline_protocol,
    replay_fixture_policy,
)

_ACTIONS = ("sort", "heap", "unranked")
_POLICIES = dict(zip(("incumbent", "candidate", "wrong_answer"), _ACTIONS, strict=True))
_CASES = 12
_QUERIES = 8
_METRIC = "runtime_ms"


def _fixture(seed: int) -> dict[str, Any]:
    records = []
    for index in range(2_048):
        digest = hashlib.sha256(f"{seed}:{index}".encode("ascii")).digest()
        records.append((int.from_bytes(digest[:2], "big") % 1_024, index))
    count = 4 + seed % 8
    remaining = list(records)
    expected = []
    for _ in range(count):
        highest = max(remaining)
        expected.append(highest[1])
        remaining.remove(highest)
    return {"seed": seed, "records": records, "count": count, "expected": expected}


def _retrieval(action: str, records: list[tuple[int, int]], count: int) -> tuple[int, ...]:
    if action == "sort":
        ranked = sorted(records, reverse=True)[:count]
    elif action == "heap":
        ranked = heapq.nlargest(count, records)
    else:
        ranked = records[:count]
    return tuple(index for _, index in ranked)


def _measure(action: str, task: dict[str, Any]) -> dict[str, Any]:
    started = time.perf_counter_ns()
    try:
        results = [_retrieval(action, task["records"], task["count"]) for _ in range(_QUERIES)]
    except Exception as error:  # noqa: BLE001 - the benchmark retains failed attempts
        return {"status": "failed", "failure_type": type(error).__name__}
    elapsed = (time.perf_counter_ns() - started) / 1_000_000
    correct = all(result == tuple(task["expected"]) for result in results)
    return {
        "status": "ok",
        "metrics": {_METRIC: elapsed, "quality": float(correct)},
        "checks": {"independent_ranking": correct},
    }


def _capture_trials(
    output: Path,
    name: str,
    cases: dict[str, dict[str, Any]],
    decisions: dict[str, dict[str, str | None]],
    repetitions: int,
    *,
    measure: Callable[[str, dict[str, Any]], dict[str, Any]] | None = None,
) -> list[dict[str, Any]]:
    attempts = []
    policies = list(decisions)
    execute = _measure if measure is None else measure
    try:
        for index, (case, task) in enumerate(cases.items()):
            for repetition in range(repetitions):
                rotate = (index + repetition) % len(policies)
                order = policies[rotate:] + policies[:rotate]
                if (index + repetition) % 2:
                    order.reverse()
                results: dict[str, Any] = {"case": case, "repetition": repetition, "order": []}
                attempts.append(results)
                for label in order:
                    action = decisions[label][case]
                    if action is not None:
                        results["order"].append(label)
                        results[label] = execute(action, task)
    finally:
        write_once(output, name, attempts)
    return attempts


def _paired_rows(
    attempts: list[dict[str, Any]], baseline: str, candidate: str
) -> list[dict[str, Any]]:
    return [
        {
            "case": row["case"],
            "repetition": row["repetition"],
            "baseline": row[baseline],
            "candidate": row[candidate],
        }
        for row in attempts
    ]


def run_benchmark(directory: Path, *, repetitions: int = 6) -> dict[str, Any]:
    if type(repetitions) is not int or not 2 <= repetitions <= 12:
        raise ValueError("repetitions must be an integer from 2 to 12")
    cases = {f"retrieval-{index:02}": _fixture(4_211 + index * 7) for index in range(_CASES)}
    evaluation = {f"group-{case}": [case] for case in cases}
    protocol = freeze_offline_protocol(
        project="local-policy-retrieval",
        splits={"fit": {}, "validation": {}, "evaluation": evaluation},
        metric=_METRIC,
        scorer_sha256=fingerprint({case: task["expected"] for case, task in cases.items()}),
    )
    contract = AcceptanceContract(
        5.0,
        min_quality=1.0,
        min_tasks=_CASES,
        repetitions=repetitions,
        required_checks=("independent_ranking",),
    )
    policies = {
        name: freeze_offline_policy(
            protocol, policy_id=name, decisions=dict.fromkeys(cases, action)
        )
        for name, action in _POLICIES.items()
    }
    directory.mkdir(parents=True, exist_ok=False)
    write_once(directory, "protocol.json", protocol)
    for name, policy in policies.items():
        write_once(directory, f"{name}.json", policy)
    plan = {
        "protocol_hash": protocol["protocol_hash"],
        "policy_hashes": {name: policy["policy_hash"] for name, policy in policies.items()},
        "budget_attempts_per_policy": len(cases) * repetitions,
        "queries_per_attempt": _QUERIES,
        "acceptance": contract.frozen(),
        "source_sha256": hashlib.sha256(Path(__file__).read_bytes()).hexdigest(),
        "platform": platform.platform(),
        "python": platform.python_version(),
        "workload_sha256": fingerprint(cases),
        "workload": cases,
    }
    write_once(directory, "prospective-plan.json", plan)

    attempts = _capture_trials(
        directory,
        "attempts.json",
        cases,
        {name: policy["decisions"] for name, policy in policies.items()},
        repetitions,
    )

    prospective = {
        name: evaluate_acceptance(
            contract,
            _paired_rows(attempts, "incumbent", name),
            primary=_METRIC,
        )
        for name in ("candidate", "wrong_answer")
    }
    fixture_rows = []
    log_rows = []
    for case in cases:
        rows = [row for row in attempts if row["case"] == case]
        outcomes = {}
        for name, action in _POLICIES.items():
            measured = [
                row[name]["metrics"][_METRIC] for row in rows if row[name]["status"] == "ok"
            ]
            outcomes[action] = fmean(measured) if len(measured) == repetitions else None
        common = {"case_id": case, "group_id": f"group-{case}", "eligible_actions": list(_ACTIONS)}
        fixture_rows.append({**common, "outcomes": outcomes})
        log_rows.append(
            {
                **common,
                "selected_action": "sort",
                "propensities": {"sort": 1.0, "heap": 0.0, "unranked": 0.0},
                "outcome_status": "completed" if outcomes["sort"] is not None else "unknown",
                "observed_value": outcomes["sort"],
            }
        )
    fixture = {
        "schema": FIXTURE_SCHEMA,
        "protocol_hash": protocol["protocol_hash"],
        "rows": fixture_rows,
    }
    log = {"schema": LOG_SCHEMA, "protocol_hash": protocol["protocol_hash"], "rows": log_rows}
    write_once(directory, "fixture-evidence.json", fixture)
    write_once(directory, "incumbent-log.json", log)
    report = {
        "schema": "agentloop.prospective_policy_benchmark/v1",
        "plan_sha256": fingerprint(plan),
        "attempts_sha256": fingerprint(attempts),
        "attempts_per_policy": len(attempts),
        "observed_cost_usd": None,
        "paid_provider_calls": 0,
        "prospective": prospective,
        "fixture_replay": {
            name: replay_fixture_policy(protocol, policy, fixture)
            for name, policy in policies.items()
        },
        "incumbent_log_evaluation": evaluate_logged_policy(protocol, policies["candidate"], log),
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
                "attempts_per_policy": report["attempts_per_policy"],
                "prospective_verdicts": {
                    name: row["verdict"] for name, row in report["prospective"].items()
                },
                "incumbent_log": report["incumbent_log_evaluation"]["status"],
            }
        )
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
