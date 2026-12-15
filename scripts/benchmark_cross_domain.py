"""Counterbalanced, local comparisons with a development-only AgentLoop search."""

from __future__ import annotations

import argparse
import importlib.metadata
import json
import math
import platform
import statistics
import time
from contextlib import nullcontext
from dataclasses import asdict
from pathlib import Path

from agentloop.acceptance import AcceptanceContract, evaluate_acceptance
from agentloop.experiment_types import fingerprint
from agentloop.findings import build_diagnosis
from agentloop.interventions import build_intervention, trace_fingerprint
from agentloop.optimization_search import (
    Evaluator,
    Intervention,
    Objective,
    SearchBudget,
    SearchSpec,
    run_search,
)
from agentloop.quality import build_quality_report
from agentloop.replay import ReplayGates
from agentloop.runtime import reset_runtime, should_auto_export
from agentloop.studies import summarize_study
from agentloop.system_telemetry import sample_process
from agentloop.tracer import AgentTrace, trace_agent
from scripts.cross_domain_workloads import FAMILIES, cases, dispatch, inputs, tool_graph

ARMS = ("baseline", "static", "manual", "agentloop", "no_change", "harmful")
REPETITIONS = 3
QUALITY = ("exact_output", "observed_state_effects")


def _trace_sample(case, variant, state, *, instrument=True, path=None, repetition=None):
    context = trace_agent(case.family) if instrument else nullcontext()
    resource_start = sample_process()
    timer = time.perf_counter_ns()
    output, evidence, error = None, None, None
    with context as trace:
        try:
            output, evidence = dispatch(case, variant, *state)
        except Exception as exc:  # noqa: BLE001 - preserve failed individual runs
            error = type(exc).__name__
    elapsed_ns = time.perf_counter_ns() - timer
    resource_end = sample_process()
    actual = output == case.expected and error is None
    effects_ok = error is None and (evidence is None or evidence["status"] == "passed")
    if case.family == "stateful" and evidence is None:
        effects_ok = False
    trace_sha256 = None
    if trace is not None and path is not None:
        trace.metadata.update(
            {"synthetic": True, "case_id": case.name, "repetition": repetition, "output": output,
             "quality_score": float(actual and effects_ok), "success": actual and effects_ok}
        )  # fmt: skip
        trace.export_json(path)
        trace_sha256 = trace_fingerprint(trace)
    cpu = 1_000 * sum(
        resource_end[field] - resource_start[field] for field in ("cpu_user_s", "cpu_system_s")
    )
    return {
        "status": "ok" if error is None else "failed",
        "reason": error,
        "metrics": {"quality": float(actual), "runtime_ms": elapsed_ns / 1_000_000},
        "checks": {"exact_output": actual, "observed_state_effects": effects_ok},
        "output_sha256": fingerprint(output) if error is None else None,
        "tool_calls": sum(event.event_type == "tool_call" for event in trace.events)
        if trace is not None else None,
        "model_calls": 0,
        "retry_calls": 0,
        "tokens": None,
        "cost_usd": None,
        "resource_scope": "local process",
        "process_cpu_ms": cpu if cpu >= 0 else None,
        "rss_bytes_after": resource_end["rss_bytes"],
        "workflow": evidence,
        "native_trace_sha256": trace_sha256,
    }  # fmt: skip


def _contract(min_tasks: int) -> AcceptanceContract:
    return AcceptanceContract(
        5, min_quality=1, required_checks=QUALITY, repetitions=REPETITIONS,
        min_tasks=min_tasks, max_tail_regression_pct=25,
    )  # fmt: skip


def _nominate(group, state):
    selected_cases = {case.name: case for case in group if case.partition != "held_out"}
    spec = SearchSpec(
        interventions=[Intervention("cached", frozenset({"indexed"})),
                       Intervention("indexed", frozenset({"cached"}))],
        tuning_cases=[case.name for case in group if case.partition == "development"],
        held_out_cases=[case.name for case in group if case.partition == "selection"],
        objectives=[Objective("runtime_ms")],
        budget=SearchBudget(max_attempts=40, max_elapsed_s=90),
        max_combination_size=1,
        case_digests={name: fingerprint(asdict(case)) for name, case in selected_cases.items()},
        acceptance=_contract(2),
    )  # fmt: skip
    retained = []

    def evaluate(combination, name, context):
        if context.cancel.is_set() or context.remaining_s() <= 0:
            return {"status": "error", "reason": "development budget ended"}
        variant = combination[0] if combination else "baseline"
        raw = _trace_sample(selected_cases[name], variant, state)
        retained.append({"case": name, "variant": variant, **raw})
        if raw["status"] != "ok":
            return {"status": "error", "reason": raw["reason"], "cost_usd": None}
        return {
            "quality": raw["metrics"]["quality"],
            "runtime_ms": raw["metrics"]["runtime_ms"],
            "checks": raw["checks"],
            "cost_usd": None,
        }

    started = time.perf_counter_ns()
    report = run_search(spec, Evaluator(evaluate))
    elapsed = (time.perf_counter_ns() - started) / 1_000_000
    decision = report["decision"]
    nominee = decision["recommendation"] if decision["status"] == "recommend_for_review" else None
    return {
        "nominee": nominee[0] if nominee else None,
        "decision": decision,
        "search_report_sha256": report["report_sha256"],
        "search_ms": elapsed,
        "search_attempts": report["attempts"],
        "recorded_attempts": retained,
        "planned_attempts": report["planned_attempts"],
    }


def _holdout(group, state, nomination, traces=None):
    rows = []
    not_run = []
    selected = nomination["nominee"]
    for case_index, case in enumerate(group):
        for repetition in range(REPETITIONS):
            # Rotate the order to give each comparator time before and after the baseline.
            offset = (case_index * REPETITIONS + repetition) % len(ARMS)
            sequence = (*ARMS[offset:], *ARMS[:offset])
            attempts = {}
            for arm in sequence:
                variant = (
                    selected if arm == "agentloop" else "baseline" if arm == "no_change" else arm
                )
                if variant is None:
                    not_run.append({"case": case.name, "repetition": repetition,
                                    "arm": arm, "reason": "development search abstained"})  # fmt: skip
                    continue
                path = (
                    traces / f"{case.name}.{repetition}.{arm}.json" if traces is not None else None
                )
                attempts[arm] = _trace_sample(
                    case, variant, state, path=path, repetition=repetition
                )
            rows.append(
                {"case": case.name, "repetition": repetition, "order": sequence, "arms": attempts}
            )
    verdicts = {}
    for arm in ARMS[1:]:
        if arm == "agentloop" and selected is None:
            verdicts[arm] = {"status": "abstained"}
            continue
        pairs = [
            {"case": row["case"], "repetition": row["repetition"],
             "baseline": row["arms"]["baseline"], "candidate": row["arms"][arm]}
            for row in rows
        ]  # fmt: skip
        evaluated = evaluate_acceptance(_contract(len(group)), pairs, primary="runtime_ms")
        valid = evaluated["verdict"] == "accepted"
        if arm == "harmful" and valid:
            raise RuntimeError(f"harmful control passed on {group[0].family}")
        baseline = [pair["baseline"]["metrics"]["runtime_ms"] for pair in pairs]
        candidate = [pair["candidate"]["metrics"]["runtime_ms"] for pair in pairs]
        median_gain = statistics.median(
            old - new for old, new in zip(baseline, candidate, strict=True)
        )
        total_gain = sum(baseline) - sum(candidate)
        known_tools = all(pair[side]["tool_calls"] is not None
                          for pair in pairs for side in ("baseline", "candidate"))  # fmt: skip
        verdicts[arm] = {
            "status": "control" if arm == "no_change" else evaluated["verdict"],
            "verified_improvement": valid and arm not in {"no_change", "harmful"},
            "acceptance": evaluated,
            "measured_median_gain_ms": median_gain,
            "measured_total_gain_ms": total_gain,
            "baseline_p95_ms": _p95(baseline),
            "candidate_p95_ms": _p95(candidate),
            "candidate_wrong_outputs": sum(
                not pair["candidate"]["checks"]["exact_output"] for pair in pairs
            ),
            "candidate_effect_failures": sum(
                not pair["candidate"]["checks"]["observed_state_effects"] for pair in pairs
            ),
            "observed_candidate_minus_baseline_tool_calls": sum(
                pair["candidate"]["tool_calls"] - pair["baseline"]["tool_calls"] for pair in pairs
            )
            if known_tools
            else None,
        }
        if arm == "agentloop":
            verdicts[arm]["search_overhead_ms"] = nomination["search_ms"]
            verdicts[arm]["net_ms_over_measured_holdout"] = total_gain - nomination["search_ms"]
            verdicts[arm]["break_even_at_median_gain_runs"] = (
                math.ceil(nomination["search_ms"] / median_gain)
                if valid and median_gain > 0
                else None
            )
    return {"rows": rows, "not_run": not_run, "verdicts": verdicts}


def _native_study(directory: Path, group, result, nomination):
    conditions: dict[str, list[str]] = {}
    for row in result["rows"]:
        for arm in row["arms"]:
            filename = f"{row['case']}.{row['repetition']}.{arm}.json"
            conditions.setdefault(arm, []).append(filename)
    manifest = {
        "schema_version": "1.0",
        "name": group[0].family,
        "baseline": "baseline",
        "conditions": conditions,
        "pairing_keys": ["case_id", "repetition"],
    }
    path = directory / f"{group[0].family}.study.json"
    path.write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")
    study = summarize_study(path)
    nominal = {
        "manifest": path.name,
        "manifest_sha256": fingerprint(manifest),
        "runs_by_arm": {arm: data["run_count"] for arm, data in study["conditions"].items()},
    }
    nominee = nomination["nominee"]
    if nominee is None:
        return {**nominal, "intervention": "no held-out candidate nominated"}
    for case, row in zip(group, result["rows"][::REPETITIONS], strict=True):
        if not all(
            row["arms"][arm]["checks"]["observed_state_effects"]
            for arm in ("baseline", "agentloop")
        ):
            continue
        prefix = f"{case.name}.{row['repetition']}"
        baseline = AgentTrace.from_json(directory / f"{prefix}.baseline.json")
        candidate = AgentTrace.from_json(directory / f"{prefix}.agentloop.json")
        diagnosis = build_diagnosis(baseline)
        matching = [
            finding
            for finding in diagnosis["findings"]
            if finding["rule_id"] in {"parallelize_tools", "cache_context", "batch_model_calls"}
        ]
        if not matching:
            continue
        quality = build_quality_report(
            [{"id": case.name, "expected": case.expected}],
            baseline_trace=baseline,
            candidate_trace=candidate,
            min_score=1,
        )
        record = build_intervention(
            baseline,
            candidate,
            target_finding_ids=[matching[0]["finding_id"]],
            intervention_type="fixture_configuration",
            configuration={"variant": nominee},
            metadata={
                "basis": "one paired finding, held-out family acceptance reported separately"
            },
            diagnosis=diagnosis,
            gates=ReplayGates(min_quality_score=1),
            quality_report=quality,
        )
        name = f"{case.name}.intervention.json"
        (directory / name).write_text(
            json.dumps(record.to_dict(), indent=2) + "\n", encoding="utf-8"
        )
        return {**nominal, "intervention": name, "receipt_sha256": fingerprint(record.to_dict())}
    return {**nominal, "intervention": "no matching native finding for the observed candidate"}


def _p95(values):
    ordered = sorted(values)
    return ordered[max(0, math.ceil(len(ordered) * 0.95) - 1)] if ordered else None


def _overhead(group, state):
    rows = []
    for index, case in enumerate(group):
        flags = (False, True) if index % 2 == 0 else (True, False)
        measurements = {
            flag: _trace_sample(case, "baseline", state, instrument=flag) for flag in flags
        }
        plain, traced = measurements[False], measurements[True]
        rows.append({
            "case": case.name, "instrumented_first": flags[0],
            "plain_ms": plain["metrics"]["runtime_ms"], "traced_ms": traced["metrics"]["runtime_ms"],
            "matched": plain["checks"] == traced["checks"] and plain["output_sha256"] == traced["output_sha256"],
        })  # fmt: skip
    differences = [row["traced_ms"] - row["plain_ms"] for row in rows if row["matched"]]
    return {"rows": rows, "median_ms": statistics.median(differences) if differences else None,
            "p95_ms": _p95(differences)}  # fmt: skip


def _selection_metrics(results):
    true_positive = false_positive = false_negative = 0
    for family in results.values():
        if family.get("status") == "unavailable":
            continue
        evidence = family["holdout"]["verdicts"]
        nominated = family["development"]["nominee"] is not None
        accepted = evidence["agentloop"].get("verified_improvement", False)
        available = accepted or any(
            evidence[arm]["verified_improvement"] for arm in ("static", "manual")
        )
        true_positive += nominated and accepted
        false_positive += nominated and not accepted
        false_negative += available and not accepted
    return {
        "basis": "family-level development nominations against independent held-out outcomes",
        "true_positive": true_positive,
        "false_positive": false_positive,
        "missed_verified_comparator_families": false_negative,
        "precision": true_positive / (true_positive + false_positive) if true_positive + false_positive else None,
        "recall": true_positive / (true_positive + false_negative) if true_positive + false_negative else None,
    }  # fmt: skip


def run(repository: Path, *, trace_directory: Path | None = None):
    if should_auto_export():
        raise ValueError("disable automatic trace export for the offline benchmark")
    started = time.perf_counter_ns()
    queries = cases()
    sources, corpus = inputs(repository)
    try:
        graph_version = importlib.metadata.version("langgraph")
        graph = tool_graph()
    except (ImportError, importlib.metadata.PackageNotFoundError):
        graph_version, graph = None, None
    state = (sources, corpus, graph)
    plan = {
        "cases": [asdict(case) for case in queries],
        "source_sha256": {path: fingerprint(source) for path, source in sources.items()},
        "retrieval_corpus_sha256": fingerprint(corpus),
        "held_out_acceptance": _contract(4).frozen(),
        "selection_acceptance": _contract(2).frozen(),
        "arms": list(ARMS),
        "manual_comparator": "fixed fixture implementation authored with the harness, no participant data",
        "repetitions": REPETITIONS,
        "model_calls": "local non-LLM workloads",
        "langgraph_version": graph_version,
    }
    plan_sha256 = fingerprint(plan)
    if trace_directory is not None:
        trace_directory.mkdir(parents=True, exist_ok=True)
    setup_ms = (time.perf_counter_ns() - started) / 1_000_000
    results = {}
    for family in FAMILIES:
        group = [case for case in queries if case.family == family]
        held = [case for case in group if case.partition == "held_out"]
        if family == "tool_graph" and graph is None:
            results[family] = {
                "status": "unavailable",
                "reason": "optional LangGraph runtime is unavailable",
                "planned_but_unrun": [
                    {"case": case.name, "repetition": repetition, "arm": arm}
                    for case in held for repetition in range(REPETITIONS) for arm in ARMS
                ],
            }  # fmt: skip
            continue
        pilot = next(case for case in group if case.partition == "development")
        pilot_observation = _trace_sample(pilot, "baseline", state)
        nomination = _nominate(group, state)
        frozen_nomination = fingerprint(nomination)
        independent = _holdout(held, state, nomination, traces=trace_directory)
        native = (
            _native_study(trace_directory, held, independent, nomination)
            if trace_directory
            else None
        )
        results[family] = {
            "status": "measured",
            "development_pilot": {"case": pilot.name, **pilot_observation},
            "development": nomination,
            "frozen_nomination_sha256": frozen_nomination,
            "holdout": independent,
            "native_study": native,
            "instrumentation_overhead": _overhead(held, state),
        }
    return {
        "schema": "agentloop.cross_domain_benchmark/v1",
        "platform": platform.platform(),
        "python": platform.python_version(),
        "plan": plan,
        "plan_sha256": plan_sha256,
        "fixture_setup_ms": setup_ms,
        "independent_human_effort_ms": None,
        "measurements": results,
        "recommendation_metrics": _selection_metrics(results),
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repo", type=Path, default=Path.cwd())
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--trace-directory", type=Path)
    arguments = parser.parse_args()
    reset_runtime()
    result = run(arguments.repo, trace_directory=arguments.trace_directory)
    arguments.out.parent.mkdir(parents=True, exist_ok=True)
    arguments.out.write_text(
        json.dumps(result, separators=(",", ":"), sort_keys=True) + "\n",
        encoding="utf-8",
        newline="\n",
    )


if __name__ == "__main__":
    main()
