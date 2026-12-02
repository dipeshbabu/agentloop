"""Freeze, evaluate and report the December 2026 optimization benchmark (issue #442).

    python -m examples.optimization_benchmark_v04.run freeze --sources SRC --out OUT \\
        --large-model PATH --small-model PATH --server PATH
    python -m examples.optimization_benchmark_v04.run evaluate --out OUT
    python -m examples.optimization_benchmark_v04.run report --out OUT

``freeze`` writes everything that decides the outcome before any model runs:
the fresh tasks (disjoint from every task the November 2026 benchmark used),
the agent repositories, the session configs, the method definitions, the
thresholds and the hashes of every file involved. ``evaluate`` needs two
llama.cpp servers: the large model on 127.0.0.1:8766 (``--parallel 4``) and
the small one on 127.0.0.1:8767. No phase overwrites an earlier phase's
evidence.
"""

from __future__ import annotations

import argparse
import gzip
import hashlib
import importlib.util
import json
import os
import random
import shutil
import subprocess  # nosec B404 - git, the agent runner and agentloop; fixed argv lists
import sys
import tempfile
import time
from collections import Counter
from pathlib import Path
from typing import Any

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
PRIOR = ROOT / "research/optimization-benchmark-2026-11/protocol.json"
SCHEMA = "agentloop.optimization_benchmark/v2"
SEED = 442
SIZES = {"tuning": 4, "held_out": 16}
WORKLOADS = ("extraction", "math", "lookup", "coding")
PARAGRAPHS = 6
REPETITIONS = 2

DEFAULTS: dict[str, dict[str, Any]] = {
    "extraction": {"model": "large", "second_round": True, "check": True},
    "math": {"model": "large", "max_steps": 6, "parse_retries": 2, "check": True},
    "lookup": {"model": "large", "max_concurrency": 1},
    "coding": {"model": "large", "max_repairs": 2, "check": True},
}
SCORER = {"extraction": "squad", "math": "gsm8k", "lookup": "squad", "coding": "humaneval"}

# What a single ablation changes, for the independent labels. Frozen before any run.
ABLATIONS: dict[str, dict[str, dict[str, Any]]] = {
    "extraction": {"no_check": {"check": False}, "no_second_round": {"second_round": False}},
    "math": {"no_check": {"check": False}},
    "lookup": {"concurrent": {"max_concurrency": 4}},
    "coding": {"no_check": {"check": False}},
}
# Which finding rule points at which ablation's step, for detection precision and recall.
STEP_RULES = {
    ("extraction", "no_check"): "unchanged_output",
    ("extraction", "no_second_round"): "repeated_result",
    ("math", "no_check"): "unchanged_output",
    ("lookup", "concurrent"): "parallelize_tools",
    ("coding", "no_check"): "unchanged_output",
}
# The v0.3 method: apply the change mapped to the most frequent top-ranked finding on
# the tuning traces. The mapping follows the November 2026 benchmark's, on these knobs.
HEURISTIC_MAPPING: dict[str, dict[str, dict[str, Any]]] = {
    "route_to_smaller_model": {"*": {"model": "small"}},
    "low_contribution": {"extraction": {"check": False}, "math": {"check": False},
                         "coding": {"check": False}},
    "semantic_redundancy": {"extraction": {"check": False}, "math": {"check": False},
                            "coding": {"check": False}},
    "parallelize_tools": {"lookup": {"max_concurrency": 4}},
    "remove_retry_loop": {"math": {"parse_retries": 0}, "coding": {"max_repairs": 1}},
    "add_schema_validation": {"math": {"parse_retries": 0}},
    "runaway_loop": {"math": {"max_steps": 4}, "coding": {"max_repairs": 1}},
}  # fmt: skip
MANUAL = {"model": "small"}  # what a developer commonly tries without a profiler
ACCEPTANCE = {"min_improvement_pct": 10.0, "max_quality_drop": 0.0, "repetitions": REPETITIONS,
              "min_tasks": 5, "seed": SEED}  # fmt: skip
BUDGET = {"max_attempts": 40, "max_elapsed_s": 7200}


def _stage(span, pointer, role, **extra):
    return {"span_name": span, "role": role, "effect": "none", "required": False,
            "compliance": False, "allow_skip": True,
            "switch": {"file": "agent.json", "pointer": pointer, "from": True, "to": False},
            **extra}  # fmt: skip


# The host's pass declarations, written from the agent code before any run.
PASSES: dict[str, dict[str, Any]] = {
    "extraction": {
        "stage.skip_unchanged_check": [_stage("check_answer", "/extraction/check", "verifier",
                                              when_skipped="pass_input_through")],
        "stage.skip_redundant_retrieval": [
            {**_stage("retrieve", "/extraction/second_round", "retriever", rounds="later",
                      freshness="static", also_skips=["rephrase"]), "effect": "read"}],
    },
    "math": {
        "stage.skip_unchanged_check": [_stage("check_math", "/math/check", "verifier",
                                              when_skipped="pass_input_through")],
        "retry.shadow_limits": {"adapter": "agentloop.loop_guards.loop_guard_policy",
                                "mode": "shadow",
                                "switch": {"file": "agent.json", "pointer": "/guard", "from": None}},
    },
    "lookup": {
        "schedule.concurrent_tools": {
            "adapter": "agentloop.tool_scheduling.ToolScheduler", "tools": ["judge_paragraph"],
            "switch": {"file": "agent.json", "pointer": "/lookup/max_concurrency", "from": 1, "to": 4},
            "on_error": "stop", "result_order": "serial", "rate_limit": {"max_concurrent_calls": 4},
        },
    },
    "coding": {
        "stage.skip_unchanged_check": [_stage("review_code", "/coding/check", "verifier",
                                              when_skipped="pass_input_through")],
    },
}  # fmt: skip
# Negative control: a deliberately harmful candidate the session must reject.
HARMFUL = {"config.json_set": [{"file": "agent.json", "pointer": "/extraction/model",
                                "expected": "large", "value": "small"}]}  # fmt: skip


# Helpers ----------------------------------------------------------------------------------


def sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def write_new(path: Path, value: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "x", encoding="utf-8", newline="\n") as handle:
        json.dump(value, handle, indent=2, sort_keys=True, ensure_ascii=False)
        handle.write("\n")


def read(path: Path) -> Any:
    return json.loads(path.read_text(encoding="utf-8"))


def git(repo: Path, *args: str) -> str:
    return subprocess.run(["git", *args], cwd=repo, check=True, capture_output=True,  # nosec B603 B607
                          text=True).stdout  # fmt: skip


def agentloop(*args: str, cwd: Path) -> subprocess.CompletedProcess[str]:
    return subprocess.run(  # nosec B603 - this interpreter, fixed module
        [sys.executable, "-c", "from agentloop.entrypoint import app; app()", *args],
        cwd=cwd, capture_output=True, text=True, encoding="utf-8", timeout=4 * 3600,
    )  # fmt: skip


def _env() -> dict[str, str]:
    return {"PYTHONPATH": str(ROOT)}


# Freeze -----------------------------------------------------------------------------------


def _prior_ids() -> set[str]:
    splits = read(PRIOR)["splits"]
    return {task for family in splits.values() for split in family.values() for task in split}


def build_tasks(sources: Path) -> dict[str, list[dict]]:
    used = _prior_ids()
    rng = random.Random(SEED)  # nosec B311 - reproducible sampling
    total = sum(SIZES.values())
    gsm = [
        json.loads(line)
        for line in (sources / "gsm8k-test.jsonl").read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    math_items = [(f"gsm8k-{i}", item) for i, item in enumerate(gsm) if f"gsm8k-{i}" not in used]
    with gzip.open(sources / "HumanEval.jsonl.gz", "rt", encoding="utf-8") as handle:
        human = [json.loads(line) for line in handle if line.strip()]
    human = [item for item in human if item["task_id"] not in used]
    articles = read(sources / "squad-dev-v2.0.json")["data"]
    questions = []
    for article_index, article in enumerate(articles):
        for paragraph_index, paragraph in enumerate(article["paragraphs"]):
            for qa in paragraph["qas"]:
                if f"squad-{qa['id']}" not in used:
                    questions.append((article_index, paragraph_index, qa, paragraph["context"]))
    tasks: dict[str, list[dict]] = {}
    tasks["math"] = [
        {"id": task_id, "input": {"question": item["question"]},
         "expected": item["answer"].split("####")[-1].strip().replace(",", "")}
        for task_id, item in rng.sample(math_items, total)
    ]  # fmt: skip
    tasks["coding"] = [
        {"id": item["task_id"], "input": {"prompt": item["prompt"], "entry_point": item["entry_point"]},
         "expected": {"test": item["test"], "entry_point": item["entry_point"]}}
        for item in rng.sample(human, total)
    ]  # fmt: skip
    picked = rng.sample(questions, 2 * total)
    tasks["extraction"] = [
        {"id": f"squad-{qa['id']}", "input": {"question": qa["question"], "context": context},
         "expected": [a["text"] for a in qa["answers"]]}
        for _, _, qa, context in picked[:total]
    ]  # fmt: skip
    tasks["lookup"] = []
    for article_index, paragraph_index, qa, context in picked[total:]:
        others = [p["context"] for i, p in enumerate(articles[article_index]["paragraphs"])
                  if i != paragraph_index]  # fmt: skip
        chosen = rng.sample(others, min(PARAGRAPHS - 1, len(others))) + [context]
        rng.shuffle(chosen)
        tasks["lookup"].append({"id": f"squad-{qa['id']}", "input": {"question": qa["question"],
                                "paragraphs": chosen}, "expected": [a["text"] for a in qa["answers"]]})  # fmt: skip
    for family, items in tasks.items():
        for item in items:
            item["scorer"] = {"type": "custom", "callable": f"scorers:{SCORER[family]}"}
    return tasks


def freeze(args) -> None:
    out = Path(args.out).resolve()
    if (out / "protocol.json").exists():
        raise SystemExit(f"{out} is already frozen")
    sources = Path(args.sources)
    tasks = build_tasks(sources)
    out.mkdir(parents=True, exist_ok=True)
    shutil.copy(HERE / "scorers.py", out / "scorers.py")
    splits = {}
    for workload in WORKLOADS:
        repo = out / "repos" / workload
        repo.mkdir(parents=True)
        for name in ("agent.py", "bench_model.py", "runner.py"):
            shutil.copy(HERE / "agent_repo" / name, repo / name)
        settings = {"workload": workload, workload: DEFAULTS[workload], "guard": None}
        (repo / "agent.json").write_text(json.dumps(settings, indent=2) + "\n", encoding="utf-8")
        git(repo, "init", "-q")
        git(repo, "config", "user.email", "benchmark@example.invalid")
        git(repo, "config", "user.name", "Benchmark")
        git(repo, "config", "core.autocrlf", "false")
        git(repo, "add", ".")
        git(repo, "commit", "-qm", f"{workload} agent, frozen")
        ids = [task["id"] for task in tasks[workload]]
        splits[workload] = {"tuning": ids[: SIZES["tuning"]], "held_out": ids[SIZES["tuning"] :]}
        write_new(out / "workloads" / f"{workload}.json",
                  {"schema_version": "1.0", "name": workload, "tasks": tasks[workload]})  # fmt: skip
        for name, passes in (("v04", PASSES[workload]),
                             *((("harmful", HARMFUL),) if workload == "extraction" else ())):  # fmt: skip
            write_new(out / "sessions" / f"{workload}-{name}.config.json", {
                "schema": "agentloop.session_config/v1", "repo": f"../repos/{workload}",
                "workload": f"../workloads/{workload}.json", **splits[workload],
                "runner": ["{python}", "runner.py"], "objective": "runtime_ms", "effects": {},
                "passes": passes, "acceptance": ACCEPTANCE, "budget": BUDGET, "timeout_s": 900,
                "env": _env(), "scorers": {"scorers": "../scorers.py"}, "seed": SEED,
            })  # fmt: skip
    import agentloop

    write_new(out / "protocol.json", {
        "schema": SCHEMA, "seed": SEED, "sizes": SIZES, "repetitions": REPETITIONS,
        "frozen_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "excluded_prior_tasks": len(_prior_ids()), "splits": splits,
        "tasks_sha256": {w: sha256(out / "workloads" / f"{w}.json") for w in WORKLOADS},
        "defaults": DEFAULTS, "ablations": ABLATIONS, "step_rules": {f"{w}:{a}": r for (w, a), r in STEP_RULES.items()},
        "heuristic_mapping": HEURISTIC_MAPPING, "manual": MANUAL, "passes": PASSES,
        "harmful_control": HARMFUL, "acceptance": ACCEPTANCE, "budget": BUDGET,
        "sources": {p.name: sha256(p) for p in sorted(sources.iterdir()) if p.is_file()},
        "models": {"large": {"file": Path(args.large_model).name, "sha256": sha256(Path(args.large_model))},
                   "small": {"file": Path(args.small_model).name, "sha256": sha256(Path(args.small_model))}},
        "server": {"file": Path(args.server).name, "sha256": sha256(Path(args.server)),
                   "large": "--parallel 4 --ctx-size 8192", "small": "--parallel 1 --ctx-size 4096"},
        "code": {str(p.relative_to(ROOT)).replace(os.sep, "/"): sha256(p)
                 for p in sorted(HERE.rglob("*.py")) if "__pycache__" not in p.parts},
        "agentloop": {"version": agentloop.__version__, "commit": _commit()},
        "python": sys.version.split()[0], "platform": sys.platform,
    })  # fmt: skip
    print(f"frozen {sum(len(t) for t in tasks.values())} tasks under {out}")


def _commit() -> str:
    try:
        return git(ROOT, "rev-parse", "HEAD").strip()
    except (subprocess.CalledProcessError, OSError):
        return "unknown"


# Running one configuration ---------------------------------------------------------------


def _scorers(out: Path):
    spec = importlib.util.spec_from_file_location("bench_scorers", out / "scorers.py")
    module = importlib.util.module_from_spec(spec)  # type: ignore[arg-type]
    spec.loader.exec_module(module)  # type: ignore[union-attr]
    return module


def run_config(out: Path, workload: str, settings: dict, task: dict, label: str) -> dict:
    """Run one task under one configuration in a scratch copy of the frozen repo."""
    from agentloop.tracer import AgentTrace

    repo = out / "repos" / workload
    with tempfile.TemporaryDirectory(prefix="bench-") as scratch:
        tree = Path(scratch) / "repo"
        shutil.copytree(repo, tree, ignore=shutil.ignore_patterns(".git"))
        data = read(tree / "agent.json")
        data[workload] = settings
        (tree / "agent.json").write_text(json.dumps(data), encoding="utf-8")
        trace_path = Path(scratch) / "trace.json"
        request = {"task_id": task["id"], "input": task["input"], "trace_path": str(trace_path)}
        started = time.perf_counter()
        done = subprocess.run(  # nosec B603 - this interpreter and the frozen runner
            [sys.executable, "runner.py"], cwd=tree, input=json.dumps(request) + "\n",
            capture_output=True, text=True, encoding="utf-8", timeout=900,
            env={**_minimal_env(), **_env()},
        )  # fmt: skip
        wall = (time.perf_counter() - started) * 1000
        if done.returncode != 0 or not trace_path.exists():
            return {"status": "failed", "error": done.stderr[-400:], "wall_ms": wall}
        trace = AgentTrace.from_json(trace_path)
        archive = (
            out
            / "evaluation"
            / "traces"
            / workload
            / f"{label}--{task['id'].replace('/', '_')}.json"
        )
        archive.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(trace_path, archive)
    output = trace.metadata.get("output")
    quality = getattr(_scorers(out), SCORER[workload])(output, task)
    return {"status": "ok", "quality": float(quality), "runtime_ms": trace.elapsed_ms,
            "wall_ms": round(wall, 1), "trace": str(archive.relative_to(out)).replace(os.sep, "/")}  # fmt: skip


def _minimal_env() -> dict[str, str]:
    keep = ("PATH", "SYSTEMROOT", "TEMP", "TMP", "HOME", "USERPROFILE", "LOCALAPPDATA")
    return {key: os.environ[key] for key in keep if key in os.environ}


# Evaluate ---------------------------------------------------------------------------------


def _top_finding(out: Path, workload: str, traces: list[str]) -> str | None:
    from agentloop.findings import build_diagnosis
    from agentloop.tracer import AgentTrace

    top = Counter()
    for path in traces:
        findings = build_diagnosis(AgentTrace.from_json(out / path))["findings"]
        if findings:
            top[findings[0]["rule_id"]] += 1
    return top.most_common(1)[0][0] if top else None


def _session(out: Path, workload: str, name: str) -> dict:
    """Plan, approve and run the unified v0.4 workflow; return its review."""
    sessions = out / "sessions"
    config = f"{workload}-{name}.config.json"
    target = f"{workload}-{name}-session"
    started = time.perf_counter()
    plan = json.loads(
        agentloop("session", "plan", config, "--out", target, "--json", cwd=sessions).stdout
    )
    ran = agentloop(
        "session", "run", config, "--out", target, "--approve", plan["plan_id"], cwd=sessions
    )
    review = json.loads(agentloop("session", "review", target, "--json", cwd=sessions).stdout)
    report = (
        read(sessions / target / "report.json")
        if (sessions / target / "report.json").exists()
        else {}
    )
    return {"plan_id": plan["plan_id"], "exit_code": ran.returncode, "stderr": ran.stderr[-400:],
            "wall_s": round(time.perf_counter() - started, 1), "review": review,
            "report": {k: report.get(k) for k in ("verdict", "reason", "recommendation", "bindings",
                       "candidates", "shadow_proposals", "prediction_check", "acceptance",
                       "attempts", "budget")}}  # fmt: skip


def _apply(workload: str, review: dict, out: Path) -> dict:
    """The configuration a recommendation describes, read from its diff's target file."""
    settings = dict(DEFAULTS[workload])
    if not review.get("verified_improvement"):
        return settings
    for name in review["recommendation"]:
        diff = review["candidates"][name]["diff"]
        after = [
            line[1:]
            for line in diff.splitlines()
            if line.startswith("+") and not line.startswith("+++")
        ]
        for line in after:
            key, _, value = line.strip().rstrip(",").partition(":")
            key = key.strip().strip('"')
            if key in settings:
                settings[key] = json.loads(value)
    return settings


def evaluate(args) -> None:
    out = Path(args.out).resolve()
    protocol = read(out / "protocol.json")
    if (out / "evaluation" / "results.json").exists():
        raise SystemExit("already evaluated")
    rng = random.Random(SEED + 1)  # nosec B311 - reproducible run order
    results: dict[str, Any] = {"started_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())}
    for workload in WORKLOADS:
        tasks = {t["id"]: t for t in read(out / "workloads" / f"{workload}.json")["tasks"]}
        split = protocol["splits"][workload]
        record: dict[str, Any] = {}
        # 1. Tuning baselines, for the v0.3 heuristic's findings.
        tuning = [run_config(out, workload, DEFAULTS[workload], tasks[t], f"tuning-none-{t}")
                  for t in split["tuning"]]  # fmt: skip
        record["tuning_baseline"] = tuning
        top = _top_finding(out, workload, [r["trace"] for r in tuning if r["status"] == "ok"])
        change = (HEURISTIC_MAPPING.get(top or "", {}).get(workload)
                  or HEURISTIC_MAPPING.get(top or "", {}).get("*") or {})  # fmt: skip
        record["heuristic"] = {"top_finding": top, "change": change}
        # 2. The unified v0.4 workflow, and the harmful control.
        record["session"] = _session(out, workload, "v04")
        if workload == "extraction":
            record["harmful_control"] = _session(out, workload, "harmful")
        # 3. Every distinct configuration on the held-out tasks, repeated, in shuffled order.
        configs = {"none": DEFAULTS[workload], "heuristic": {**DEFAULTS[workload], **change},
                   "manual": {**DEFAULTS[workload], **MANUAL},
                   "v04": _apply(workload, record["session"]["review"], out)}  # fmt: skip
        for ablation, delta in ABLATIONS[workload].items():
            configs[f"ablation:{ablation}"] = {**DEFAULTS[workload], **delta}
        distinct: dict[str, dict] = {}
        for name, settings in configs.items():
            distinct.setdefault(json.dumps(settings, sort_keys=True), settings)
        record["configs"] = configs
        runs: dict[str, dict[str, list]] = {key: {} for key in distinct}
        for repetition in range(REPETITIONS):
            for task_id in split["held_out"]:
                order = list(distinct)
                rng.shuffle(order)
                for key in order:
                    label = f"held-{hashlib.sha256(key.encode()).hexdigest()[:8]}-r{repetition}"
                    runs[key].setdefault(task_id, []).append(
                        run_config(out, workload, distinct[key], tasks[task_id], label)
                    )
                    print(f"{workload} r{repetition} {task_id} {key[:60]}", flush=True)
        record["held_out_runs"] = runs
        results[workload] = record
        write_new(out / "evaluation" / f"{workload}.json", record)
    results["finished_at"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    write_new(out / "evaluation" / "results.json", results)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    sub = parser.add_subparsers(dest="phase", required=True)
    f = sub.add_parser("freeze")
    for flag in ("--sources", "--out", "--large-model", "--small-model", "--server"):
        f.add_argument(flag, required=True)
    sub.add_parser("evaluate").add_argument("--out", required=True)
    sub.add_parser("report").add_argument("--out", required=True)
    args = parser.parse_args(argv)
    if args.phase == "freeze":
        freeze(args)
    elif args.phase == "evaluate":
        evaluate(args)
    else:
        from examples.optimization_benchmark_v04.report import report

        report(Path(args.out).resolve())
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
