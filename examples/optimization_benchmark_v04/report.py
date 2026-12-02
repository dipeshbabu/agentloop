"""Turn the December 2026 benchmark's evidence into results.json and a summary (issue #442).

Every number here is computed from ``evaluation/*.json`` and the archived
traces. Measured values and estimates are kept apart, and so are detection,
candidates and verified removal.
"""

from __future__ import annotations

import json
import random
import statistics
from pathlib import Path
from typing import Any

from examples.optimization_benchmark_v04.run import (
    ABLATIONS,
    ACCEPTANCE,
    SEED,
    STEP_RULES,
    WORKLOADS,
    read,
    write_new,
)

BOOTSTRAP = 2000


def _per_task(runs: dict[str, list[dict]]) -> dict[str, dict[str, Any]]:
    """Mean quality and median runtime per task over repetitions; failures kept."""
    table = {}
    for task, attempts in runs.items():
        ok = [a for a in attempts if a["status"] == "ok"]
        table[task] = {
            "completed": len(ok) == len(attempts),
            "quality": statistics.fmean(a["quality"] for a in ok) if ok else 0.0,
            "runtime_ms": statistics.median(a["runtime_ms"] for a in ok) if ok else None,
        }
    return table


def _interval(values: list[float]) -> list[float] | None:
    if len(values) < 2:
        return None
    rng = random.Random(SEED)  # nosec B311 - reproducible bootstrap
    means = sorted(statistics.fmean(rng.choice(values) for _ in values) for _ in range(BOOTSTRAP))
    return [round(means[int(0.025 * BOOTSTRAP)], 2), round(means[int(0.975 * BOOTSTRAP) - 1], 2)]


def compare(base: dict, other: dict) -> dict[str, Any]:
    """Paired comparison on the same tasks: quality per task, runtime saving in percent."""
    worse = [t for t in base if other[t]["quality"] < base[t]["quality"] - 1e-9]
    better = [t for t in base if other[t]["quality"] > base[t]["quality"] + 1e-9]
    savings = [
        100.0 * (base[t]["runtime_ms"] - other[t]["runtime_ms"]) / base[t]["runtime_ms"]
        for t in base
        if base[t]["runtime_ms"] and other[t]["runtime_ms"] is not None
    ]
    return {
        "tasks": len(base),
        "incomplete": sum(1 for t in other if not other[t]["completed"]),
        "mean_quality": round(statistics.fmean(v["quality"] for v in other.values()), 3),
        "tasks_worse": len(worse),
        "tasks_better": len(better),
        "median_runtime_ms": round(statistics.median(
            v["runtime_ms"] for v in other.values() if v["runtime_ms"] is not None), 1),
        "mean_saving_pct": round(statistics.fmean(savings), 2) if savings else None,
        "saving_interval_pct": _interval(savings),
    }  # fmt: skip


def _aa_control(runs: dict[str, list[dict]]) -> dict[str, Any]:
    """Identical configuration against itself: repetition 0 versus 1, judged by the contract."""
    from agentloop.acceptance import AcceptanceContract, evaluate_acceptance

    def side(attempt):
        return {"status": attempt["status"],
                "metrics": {"quality": attempt.get("quality", 0.0),
                            "runtime_ms": attempt.get("runtime_ms")}}  # fmt: skip

    pairs = [{"case": task, "repetition": 0, "baseline": side(a[0]), "candidate": side(a[1])}
             for task, a in runs.items() if len(a) >= 2]  # fmt: skip
    contract = AcceptanceContract(**{**ACCEPTANCE, "repetitions": 1})
    verdict = evaluate_acceptance(contract, pairs, primary="runtime_ms")
    savings = [100.0 * (a[0]["runtime_ms"] - a[1]["runtime_ms"]) / a[0]["runtime_ms"]
               for a in runs.values() if len(a) >= 2 and a[0]["status"] == a[1]["status"] == "ok"]  # fmt: skip
    return {
        "verdict": verdict["verdict"],
        "accepted_a_no_op": verdict["verdict"] == "accepted",
        "mean_difference_pct": round(statistics.fmean(savings), 2) if savings else None,
        "difference_interval_pct": _interval(savings),
        "max_abs_difference_pct": round(max((abs(s) for s in savings), default=0.0), 1),
        "quality_identical": all(a[0].get("quality") == a[1].get("quality") for a in runs.values()),
    }


def _detected(out: Path, record: dict, rule: str) -> int:
    from agentloop.findings import build_diagnosis
    from agentloop.tracer import AgentTrace

    hits = 0
    for run in record["tuning_baseline"]:
        if run["status"] == "ok":
            findings = build_diagnosis(AgentTrace.from_json(out / run["trace"]))["findings"]
            hits += any(f["rule_id"] == rule for f in findings)
    return hits


def summarize(out: Path, workload: str, record: dict) -> dict[str, Any]:
    import hashlib

    def key(settings):
        return json.dumps(settings, sort_keys=True)

    tables = {k: _per_task(v) for k, v in record["held_out_runs"].items()}
    configs = record["configs"]
    base = tables[key(configs["none"])]
    methods = {name: {"config": settings, **compare(base, tables[key(settings)])}
               for name, settings in configs.items()}  # fmt: skip
    steps = []
    tuning_ok = sum(1 for r in record["tuning_baseline"] if r["status"] == "ok")
    for ablation in ABLATIONS[workload]:
        result = methods[f"ablation:{ablation}"]
        rule = STEP_RULES[(workload, ablation)]
        hits = _detected(out, record, rule)
        interval = result["saving_interval_pct"]
        steps.append({
            "step": ablation,
            "rule": rule,
            # Independent label: switching the step changes no held-out answer for the worse
            # and saves time with an interval above zero.
            "label": "removable" if result["tasks_worse"] == 0 and interval and interval[0] > 0
            else "needed" if result["tasks_worse"] else "no_measured_gain",
            "tasks_worse_without": result["tasks_worse"],
            "measured_saving_pct": result["mean_saving_pct"],
            "saving_interval_pct": interval,
            "detected_on_tuning_traces": f"{hits} of {tuning_ok}",
            "detected": hits * 2 >= tuning_ok > 0,
        })  # fmt: skip
    session = record["session"]
    report = session.get("report") or {}
    bindings = report.get("bindings") or []
    applicable = [b for b in bindings if b["status"] in {"proposed", "abstained", "shadow"}]
    predictions = []
    for name, candidate in (report.get("candidates") or {}).items():
        predicted = (candidate.get("evidence") or {}).get("predicted_savings") or {}
        predictions.append({"candidate": name, "pass": candidate["pass"]["id"], **predicted})
    v04 = methods["v04"]
    success = bool(session["review"].get("verified_improvement")) and v04["tasks_worse"] == 0
    saving_ms = None
    if v04["mean_saving_pct"] and base:
        saving_ms = (
            statistics.median(v["runtime_ms"] for v in base.values()) * v04["mean_saving_pct"] / 100
        )
    harmful = record.get("harmful_control")
    return {
        "methods": {k: v for k, v in methods.items() if not k.startswith("ablation:")},
        "ablations": {k[9:]: v for k, v in methods.items() if k.startswith("ablation:")},
        "steps": steps,
        "heuristic": record["heuristic"],
        "session": {
            "verdict": report.get("verdict"), "reason": report.get("reason"),
            "verified_improvement": session["review"].get("verified_improvement"),
            "recommendation": report.get("recommendation"),
            "bindings": [{k: b.get(k) for k in ("rule_id", "pass", "status", "candidate", "tasks")}
                         | ({"reason": (b.get("reasons") or [""])[0][:200]} if b.get("reasons") else {})
                         for b in bindings],
            "eligible_pass_coverage": f"{sum(1 for b in applicable if b['status'] == 'proposed')} "
                                      f"of {len(applicable)} bindings proposed a candidate",
            "attempts": report.get("attempts"), "wall_s": session["wall_s"],
            "acceptance_interval_pct": ((report.get("acceptance") or {}).get("effect") or {})
                                       .get("interval", {}).get("lower"),
            "predictions": predictions,
            "prediction_check": report.get("prediction_check"),
            "shadow_proposals": sorted(report.get("shadow_proposals") or {}),
            "intervention_success": success,
            "break_even_runs": round(session["wall_s"] * 1000 / saving_ms, 1)
            if saving_ms and saving_ms > 0 and success else None,
        },
        "negative_controls": {
            "identical_configuration": _aa_control(record["held_out_runs"][key(configs["none"])]),
            **({"harmful_candidate": {
                "verdict": (harmful.get("report") or {}).get("verdict"),
                "reason": (harmful.get("report") or {}).get("reason"),
                "recommended": bool(harmful["review"].get("verified_improvement")),
                "bindings": [(b["rule_id"], b.get("pass"), b["status"])
                             for b in (harmful.get("report") or {}).get("bindings") or []],
            }} if harmful else {}),
        },
        "costs": "unknown: local models, no provider prices",
        "run_ids": hashlib.sha256(json.dumps(sorted(record["held_out_runs"])).encode()).hexdigest()[:12],
    }  # fmt: skip


def report(out: Path) -> dict[str, Any]:
    protocol = read(out / "protocol.json")
    workloads = {w: summarize(out, w, read(out / "evaluation" / f"{w}.json")) for w in WORKLOADS}
    steps = [s for w in workloads.values() for s in w["steps"]]
    positives = [s for s in steps if s["label"] == "removable"]
    flagged = [s for s in steps if s["detected"]]
    hits = [s for s in flagged if s["label"] == "removable"]
    result = {
        "schema": "agentloop.optimization_benchmark_results/v2",
        "protocol_frozen_at": protocol["frozen_at"],
        "agentloop": protocol["agentloop"],
        "workloads": workloads,
        "detection": {
            "steps": len(steps),
            "labelled_removable": len(positives),
            "flagged": len(flagged),
            "true_positive": len(hits),
            "precision": round(len(hits) / len(flagged), 3) if flagged else None,
            "recall": round(len(hits) / len(positives), 3) if positives else None,
        },  # fmt: skip
        "verified_new_optimizations": [
            {
                "workload": w,
                "recommendation": v["session"]["recommendation"],
                "measured_saving_pct": v["methods"]["v04"]["mean_saving_pct"],
                "interval_pct": v["methods"]["v04"]["saving_interval_pct"],
            }
            for w, v in workloads.items()
            if v["session"]["intervention_success"]
        ],  # fmt: skip
    }
    write_new(out / "results.json", result)
    print(json.dumps(result, indent=2)[:6000])
    return result
