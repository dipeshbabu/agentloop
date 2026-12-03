"""Freeze, evaluate and report the cross-run evidence evaluation (issue #443).

    python -m examples.cross_run_eval.run freeze --sources SRC --out OUT --large-model PATH
    python -m examples.cross_run_eval.run evaluate --out OUT
    python -m examples.cross_run_eval.run report --out OUT

It compares two ways of flagging an optional step from content fingerprints:

* ``per_trace``: the deterministic rule (``unchanged_output`` or
  ``repeated_result``) fires on at least half the discovery traces, as in the
  December 2026 benchmark;
* ``cross_run``: :func:`agentloop.cross_run.analyze_cohorts` finds the role on
  the same discovery traces, with its frozen defaults.

Both see only the **discovery** tasks. The labels come from single-step
ablations on separate **confirmation** tasks: a step is removable when
switching it off makes no confirmation task worse and saves time with a
bootstrap interval above zero. The tasks are new: none was used by the
November or December 2026 benchmarks. ``freeze`` records the tasks, splits,
features, role declarations, thresholds and hashes before any model runs.
``evaluate`` needs the large model's llama.cpp server on 127.0.0.1:8766.
"""

from __future__ import annotations

import argparse
import gzip
import json
import random
import shutil
import statistics
import sys
import time
from pathlib import Path
from typing import Any

from examples.optimization_benchmark_v04 import run as v04

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
PRIOR = (
    ROOT / "research/optimization-benchmark-2026-11/protocol.json",
    ROOT / "research/optimization-benchmark-2026-12/protocol.json",
)
SCHEMA = "agentloop.cross_run_eval/v1"
SEED = 443
SIZES = {"discovery": 16, "confirmation": 16}
REPETITIONS = 2
# The workloads with a content-capture role on an optional step. The lookup agent's
# optional change is a concurrency setting, which no role describes.
WORKLOADS = ("extraction", "math", "coding")
ROLES = {
    "extraction": {"check_answer": "check", "rephrase": "rephrase", "retrieve": "retrieve"},
    "math": {"check_math": "check"},
    "coding": {"review_code": "check"},
}
# Which role and which per-trace rule each ablation's step corresponds to.
STEPS = {
    ("extraction", "no_check"): ("check", "unchanged_output"),
    ("extraction", "no_second_round"): ("retrieve", "repeated_result"),
    ("math", "no_check"): ("check", "unchanged_output"),
    ("coding", "no_check"): ("check", "unchanged_output"),
}
CONDITION_ON = ("size",)


def _input_size(workload: str, task: dict) -> int:
    value = task["input"]
    if workload == "math":
        return len(value["question"])
    if workload == "coding":
        return len(value["prompt"])
    return len(value["question"]) + len(value["context"])


def _used() -> set[str]:
    used = set()
    for path in PRIOR:
        for family in v04.read(path)["splits"].values():
            for split in family.values():
                used.update(split)
    return used


def build_tasks(sources: Path) -> dict[str, list[dict]]:
    used = _used()
    rng = random.Random(SEED)  # nosec B311 - reproducible sampling
    total = sum(SIZES.values())
    gsm = [json.loads(line) for line in
           (sources / "gsm8k-test.jsonl").read_text(encoding="utf-8").splitlines() if line.strip()]  # fmt: skip
    math_items = [(f"gsm8k-{i}", item) for i, item in enumerate(gsm) if f"gsm8k-{i}" not in used]
    with gzip.open(sources / "HumanEval.jsonl.gz", "rt", encoding="utf-8") as handle:
        human = [json.loads(line) for line in handle if line.strip()]
    human = [item for item in human if item["task_id"] not in used]
    questions = [
        (qa, paragraph["context"])
        for article in v04.read(sources / "squad-dev-v2.0.json")["data"]
        for paragraph in article["paragraphs"]
        for qa in paragraph["qas"]
        if f"squad-{qa['id']}" not in used
    ]
    tasks = {
        "math": [{"id": task_id, "input": {"question": item["question"]},
                  "expected": item["answer"].split("####")[-1].strip().replace(",", "")}
                 for task_id, item in rng.sample(math_items, total)],
        "coding": [{"id": item["task_id"],
                    "input": {"prompt": item["prompt"], "entry_point": item["entry_point"]},
                    "expected": {"test": item["test"], "entry_point": item["entry_point"]}}
                   for item in rng.sample(human, min(total, len(human)))],
        "extraction": [{"id": f"squad-{qa['id']}",
                        "input": {"question": qa["question"], "context": context},
                        "expected": [a["text"] for a in qa["answers"]]}
                       for qa, context in rng.sample(questions, total)],
    }  # fmt: skip
    for workload, items in tasks.items():
        middle = statistics.median(_input_size(workload, t) for t in items)
        for item in items:
            item["scorer"] = {"type": "custom", "callable": f"scorers:{v04.SCORER[workload]}"}
            item["features"] = {"size": "long" if _input_size(workload, item) > middle else "short"}
    return tasks


def freeze(args) -> None:
    import agentloop
    from agentloop import cross_run

    out = Path(args.out).resolve()
    if (out / "protocol.json").exists():
        raise SystemExit(f"{out} is already frozen")
    sources = Path(args.sources)
    tasks = build_tasks(sources)
    out.mkdir(parents=True, exist_ok=True)
    shutil.copy(v04.HERE / "scorers.py", out / "scorers.py")
    splits = {}
    for workload in WORKLOADS:
        repo = out / "repos" / workload
        repo.mkdir(parents=True)
        for name in ("agent.py", "bench_model.py", "runner.py"):
            shutil.copy(v04.HERE / "agent_repo" / name, repo / name)
        settings = {"workload": workload, workload: v04.DEFAULTS[workload], "guard": None}
        (repo / "agent.json").write_text(json.dumps(settings, indent=2) + "\n", encoding="utf-8")
        ids = [task["id"] for task in tasks[workload]]
        splits[workload] = {"discovery": ids[: SIZES["discovery"]],
                            "confirmation": ids[SIZES["discovery"]:]}  # fmt: skip
        v04.write_new(out / "workloads" / f"{workload}.json",
                      {"schema_version": "1.0", "name": workload, "tasks": tasks[workload]})  # fmt: skip
    code = sorted([*HERE.rglob("*.py"), *v04.HERE.rglob("*.py"), ROOT / "agentloop/cross_run.py"])
    v04.write_new(out / "protocol.json", {
        "schema": SCHEMA, "seed": SEED, "sizes": SIZES, "repetitions": REPETITIONS,
        "frozen_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "excluded_prior_tasks": len(_used()), "splits": splits,
        "tasks_sha256": {w: v04.sha256(out / "workloads" / f"{w}.json") for w in WORKLOADS},
        "defaults": {w: v04.DEFAULTS[w] for w in WORKLOADS},
        "ablations": {w: v04.ABLATIONS[w] for w in WORKLOADS},
        "roles": ROLES, "steps": {f"{w}:{a}": list(v) for (w, a), v in STEPS.items()},
        "condition_on": list(CONDITION_ON),
        "feature_rule": "size is long when the task input is longer than the workload's median",
        "cross_run_defaults": cross_run.DEFAULTS,
        "label_rule": "removable: no confirmation task worse and a saving interval above zero",
        "per_trace_rule": "flagged: the rule fires on at least half the discovery traces",
        "sources": {p.name: v04.sha256(p) for p in sorted(sources.iterdir()) if p.is_file()},
        "model": {"file": Path(args.large_model).name, "sha256": v04.sha256(Path(args.large_model)),
                  "server": "--parallel 4 --ctx-size 8192"},
        "code": {str(p.relative_to(ROOT)).replace("\\", "/"): v04.sha256(p) for p in code
                 if "__pycache__" not in p.parts},
        "agentloop": {"version": agentloop.__version__, "commit": v04._commit()},
        "python": sys.version.split()[0], "platform": sys.platform,
    })  # fmt: skip
    print(f"frozen {sum(len(t) for t in tasks.values())} tasks under {out}")


def evaluate(args) -> None:
    out = Path(args.out).resolve()
    protocol = v04.read(out / "protocol.json")
    if (out / "evaluation" / "results.json").exists():
        raise SystemExit("already evaluated")
    rng = random.Random(SEED + 1)  # nosec B311 - reproducible run order
    started = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    for workload in WORKLOADS:
        tasks = {t["id"]: t for t in v04.read(out / "workloads" / f"{workload}.json")["tasks"]}
        split = protocol["splits"][workload]
        configs = {"none": v04.DEFAULTS[workload]}
        for ablation, delta in v04.ABLATIONS[workload].items():
            configs[f"ablation:{ablation}"] = {**v04.DEFAULTS[workload], **delta}
        runs: dict[str, dict[str, list]] = {name: {} for name in configs}
        for repetition in range(REPETITIONS):
            plan = [(t, "none") for t in split["discovery"]]
            plan += [(t, name) for t in split["confirmation"] for name in configs]
            rng.shuffle(plan)
            for task_id, name in plan:
                label = f"{name.replace(':', '-')}-r{repetition}"
                runs[name].setdefault(task_id, []).append(
                    v04.run_config(out, workload, configs[name], tasks[task_id], label)
                )
                print(f"{workload} r{repetition} {task_id} {name}", flush=True)
        v04.write_new(out / "evaluation" / f"{workload}.json", {"configs": configs, "runs": runs})
    v04.write_new(out / "evaluation" / "results.json", {
        "started_at": started, "finished_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())})  # fmt: skip


def task_features(out: Path, workload: str) -> dict[str, dict[str, Any]]:
    """Each task's declared features, from the workload or, when published, features.json."""
    tasks = out / "workloads" / f"{workload}.json"
    if tasks.exists():
        return {t["id"]: t["features"] for t in v04.read(tasks)["tasks"]}
    return v04.read(out / "features.json")[workload]


def report(out: Path) -> dict[str, Any]:
    from agentloop.cross_run import (
        analyze_cohorts,
        evaluate_findings,
        execution_signature,
        task_key,
    )
    from agentloop.findings import build_diagnosis
    from agentloop.tracer import AgentTrace
    from examples.optimization_benchmark_v04.report import _per_task, compare

    protocol = v04.read(out / "protocol.json")
    signatures, labels, steps = [], [], []
    timing = {"signature_ms": 0.0, "per_trace_ms": 0.0, "traces": 0}
    discovery_runs: dict[str, int] = {}
    for workload in WORKLOADS:
        record = v04.read(out / "evaluation" / f"{workload}.json")
        features = task_features(out, workload)
        split = protocol["splits"][workload]
        rules = {rule for (w, _), (_, rule) in STEPS.items() if w == workload}
        hits = dict.fromkeys(rules, 0)
        traces = 0
        for task_id in split["discovery"]:
            for attempt in record["runs"]["none"][task_id]:
                if attempt["status"] != "ok":
                    continue
                trace = AgentTrace.from_json(out / attempt["trace"])
                began = time.perf_counter()
                signatures.append(execution_signature(
                    trace, roles=protocol["roles"][workload], task_id=task_id,
                    workload=workload, features=features[task_id]))  # fmt: skip
                timing["signature_ms"] += (time.perf_counter() - began) * 1000
                began = time.perf_counter()
                found = {f["rule_id"] for f in build_diagnosis(trace)["findings"]}
                timing["per_trace_ms"] += (time.perf_counter() - began) * 1000
                timing["traces"] += 1
                traces += 1
                for rule in rules:
                    hits[rule] += rule in found
        discovery_runs[workload] = traces
        base = _per_task({t: record["runs"]["none"][t] for t in split["confirmation"]})
        for (w, ablation), (role, rule) in STEPS.items():
            if w != workload:
                continue
            other = _per_task(
                {t: record["runs"][f"ablation:{ablation}"][t] for t in split["confirmation"]}
            )
            result = compare(base, other)
            interval = result["saving_interval_pct"]
            label = ("removable" if result["tasks_worse"] == 0 and interval and interval[0] > 0
                     else "needed" if result["tasks_worse"] else "no_gain")  # fmt: skip
            labels.append({"cohort": {"workload": workload}, "role": role, "label": label,
                           "task_keys": [task_key(t) for t in split["confirmation"]]})  # fmt: skip
            steps.append({"workload": workload, "ablation": ablation, "role": role, "rule": rule,
                          "label": label, "ablation_result": result,
                          "per_trace": {"traces_flagged": hits[rule], "traces": traces,
                                        "flagged": 2 * hits[rule] >= traces > 0}})  # fmt: skip
    began = time.perf_counter()
    analysis = analyze_cohorts(signatures, strata=("workload",), condition_on=CONDITION_ON)
    timing["analysis_ms"] = (time.perf_counter() - began) * 1000
    scored = evaluate_findings(analysis, labels)
    by_role = {(r["cohort"]["workload"], r["role"]): r for r in scored["steps"]}
    rows = {
        (c["cohort"]["workload"], row["role"]): row
        for c in analysis["cohorts"]
        for row in c["roles"]
    }
    for step in steps:
        row = rows.get((step["workload"], step["role"]), {})
        step["cross_run"] = {
            "flagged": by_role[(step["workload"], step["role"])]["flagged"],
            "status": row.get("status"),
            "tasks": row.get("tasks"), "changed": row.get("changed"),
            "change_interval": row.get("change_interval"),
            "conditions": row.get("conditions"),
        }  # fmt: skip

    def score(flag: str) -> dict[str, Any]:
        flagged = [s for s in steps if s[flag]["flagged"]]
        hits = [s for s in flagged if s["label"] == "removable"]
        positives = [s for s in steps if s["label"] == "removable"]
        return {"flagged": len(flagged), "true_positive": len(hits),
                "false_positive": len(flagged) - len(hits),
                "false_negative": len(positives) - len(hits),
                "precision": round(len(hits) / len(flagged), 3) if flagged else None,
                "recall": round(len(hits) / len(positives), 3) if positives else None}  # fmt: skip

    traces = max(timing["traces"], 1)
    result = {
        "schema": SCHEMA,
        "protocol_frozen_at": protocol["frozen_at"],
        "cross_run_sha256": v04.sha256(ROOT / "agentloop/cross_run.py"),
        "steps": steps,
        "per_trace": score("per_trace"),
        "cross_run": {**score("cross_run"), "abstentions": analysis["abstentions"]},
        "evaluate_findings": {k: v for k, v in scored.items() if k != "steps"},
        "findings": [
            {k: v for k, v in f.items() if k != "task_keys"} for f in analysis["findings"]
        ],
        "cohorts": analysis["cohorts"],
        "discovery_runs": discovery_runs,
        "overhead": {
            "traces": timing["traces"],
            "signature_ms_per_trace": round(timing["signature_ms"] / traces, 3),
            "analysis_ms": round(timing["analysis_ms"], 3),
            "per_trace_rules_ms_per_trace": round(timing["per_trace_ms"] / traces, 3),
        },
    }
    v04.write_new(out / "results.json", result)
    print(json.dumps({k: result[k] for k in ("per_trace", "cross_run", "overhead")}, indent=2))
    return result


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    sub = parser.add_subparsers(dest="phase", required=True)
    f = sub.add_parser("freeze")
    for flag in ("--sources", "--out", "--large-model"):
        f.add_argument(flag, required=True)
    sub.add_parser("evaluate").add_argument("--out", required=True)
    sub.add_parser("report").add_argument("--out", required=True)
    args = parser.parse_args(argv)
    if args.phase == "freeze":
        freeze(args)
    elif args.phase == "evaluate":
        evaluate(args)
    else:
        report(Path(args.out).resolve())
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
