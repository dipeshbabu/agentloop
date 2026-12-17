"""Validate a reviewed batch-size change with local, exact per-item scoring."""

from __future__ import annotations

import argparse
import json
import platform
import tempfile
import time
from pathlib import Path

from agentloop.acceptance import AcceptanceContract
from agentloop.batch_experiments import BatchConstraints, batching_experiment_runner
from agentloop.constrained_passes import BATCH_ADAPTER, BATCH_PASS
from agentloop.execution_ir import EFFECTS_KEY
from agentloop.experiment_types import ExperimentRequest, canonical, fingerprint
from agentloop.optimization_search import (
    Evaluator,
    Intervention,
    Objective,
    SearchBudget,
    SearchSpec,
    run_search,
)
from agentloop.runtime import reset_runtime, should_auto_export
from agentloop.structural_types import STRUCTURAL_KEY, BatchItemOutcome, BatchResult, StageReference
from agentloop.tracer import trace_agent, trace_tool_call
from agentloop.transformations import default_registry, propose

STAGE = StageReference("lookup", "1", "synthetic-catalog:lookup", kind="tool")
CONSTRAINTS = {"provider_max_items": 4, "provider_max_payload_bytes": 16_384,
               "provider_ref": "synthetic-catalog"}  # fmt: skip


def _runner(size: int, *, invalid: bool = False):
    def invoke(request):
        time.sleep(0.004)  # deterministic minimum wait for each synthetic resource dispatch
        outcomes = [
            BatchItemOutcome(item.item_id, item.inputs * 3 + 1) for item in reversed(request.items)
        ]
        if invalid and len(outcomes) > 1:
            return BatchResult([outcomes[0]] * len(outcomes))
        return BatchResult(outcomes)

    return batching_experiment_runner(
        f"batch-{size}", invoke, stage=STAGE, items_path=("items",),
        constraints=BatchConstraints(batch_size=size, **CONSTRAINTS),
        implementation_ref="synthetic-catalog:v1", configuration_ref=f"items:{size}",
        why_ref="scoped-read-only-batch", on_item_failure="fail_task",
    )  # fmt: skip


def _observe(runner, case, values, deadline):
    request = ExperimentRequest("batch-preflight", case, runner.candidate_id, case, deadline,
                                canonical({"items": values}))  # fmt: skip
    started = time.perf_counter_ns()
    with (
        trace_agent("offline-catalog", metadata={"experiment_id": request.experiment_id}) as trace,
        trace_tool_call("request"),
    ):
        try:
            observed = runner.invoke(request)
        except Exception as exc:  # noqa: BLE001 - retain rejected and incomplete batch receipts
            observed = None
            error = type(exc).__name__
        else:
            error = None
    elapsed = (time.perf_counter_ns() - started) / 1_000_000
    evidence = trace.metadata.get(STRUCTURAL_KEY, {})
    # A second implementation computes the reference vector without using batch IDs.
    expected = [value + value + value + 1 for value in values]
    correct = observed is not None and observed.output == expected
    complete = evidence.get("state") == "completed"
    if not complete or observed is None:
        return trace, {
            "status": "error", "reason": error or "incomplete batch", "cost_usd": None,
            "receipt": {"batch": evidence, "reference_sha256": fingerprint(expected)},
        }  # fmt: skip
    return trace, {
        "quality": float(correct), "runtime_ms": elapsed, "cost_usd": None,
        "checks": {"complete_items": complete and correct},
        "receipt": {"batch": evidence, "reference_sha256": fingerprint(expected),
                    "output_sha256": fingerprint(observed.output)},
    }  # fmt: skip


def run() -> dict:
    if should_auto_export():
        raise ValueError("run this offline experiment with trace export disabled")
    setup_start = time.perf_counter_ns()
    tasks = {
        "t0": [4, 8, 4, 5, 9, 1, 0, 9],
        "t1": [7, -4, 6, 2, 1, 2, 4, 3, 4],
        "h0": [11, 10, 10, -3, 0, 0, 9],
        "h1": [-9, 3, 5, 5, 6, 6, 7, 7, 11, 0],
        "h2": [12, 2, -2, 8, 5, -1, 2, 11, 18, 4, 14],
        "h3": [41, 18, 21, 30, 15, 81, 6, 20, 6, -4, 6, 1],
    }
    baseline = _runner(1)
    trace, probe = _observe(baseline, "t0", tasks["t0"], time.monotonic() + 10)
    if not probe.get("checks", {}).get("complete_items"):
        raise RuntimeError(
            f"serial reference did not complete its development probe ({probe.get('reason')})"
        )
    for event in trace.events:
        if event.name == "lookup":
            event.metadata["depends_on"] = []
            event.metadata[EFFECTS_KEY] = {
                "effect": "read",
                "reads": ["lookup"],
                "idempotent": True,
                "authorization_scope": "local-fixture",
                "freshness_scope": "revision-1",
            }
    settings = {
        "adapter": BATCH_ADAPTER,
        "span_name": "lookup",
        "switch": {"file": "agent.json", "pointer": "/batch_size", "from": 1, "to": 4},
        "constraints": CONSTRAINTS,
        "on_item_failure": "fail_task",
    }
    with tempfile.TemporaryDirectory(prefix="agentloop-batch-study-") as folder:
        repo = Path(folder)
        (repo / "agent.json").write_text('{"batch_size": 1}\n', encoding="utf-8")
        candidate = propose(default_registry(), BATCH_PASS, settings, repo=repo, trace=trace)
    if candidate["status"] != "proposed":
        raise RuntimeError(f"batch preconditions were not met: {candidate['reasons']}")
    optimized = _runner(json.loads(candidate["_after"]["agent.json"])["batch_size"])
    setup_ms = (time.perf_counter_ns() - setup_start) / 1_000_000
    contract = AcceptanceContract(
        10, min_quality=1, required_checks=("complete_items",), repetitions=3, min_tasks=4,
    )  # fmt: skip
    spec = SearchSpec(
        interventions=[Intervention("batch-size")],
        objectives=[Objective("runtime_ms")],
        tuning_cases=["t0", "t1"],
        held_out_cases=["h0", "h1", "h2", "h3"],
        budget=SearchBudget(max_attempts=32, max_elapsed_s=60),
        acceptance=contract,
    )

    def evaluate(combination, case, context):
        selected = optimized if combination else baseline
        return _observe(selected, case, tasks[case], context.deadline)[1]

    search = run_search(spec, Evaluator(evaluate))
    # Explicit adversarial control exercises the native adapter's item identity checks.
    _, duplicate = _observe(_runner(4, invalid=True), "duplicate-control", tasks["h0"],
                            time.monotonic() + 10)  # fmt: skip
    if duplicate.get("status") != "error":
        raise RuntimeError("the duplicate item control falsely completed")
    return {
        "schema": "agentloop.batch_pass_benchmark/v1",
        "platform": platform.platform(),
        "python": platform.python_version(),
        "task_fingerprints": {name: fingerprint(items) for name, items in tasks.items()},
        "candidate": {key: value for key, value in candidate.items() if key != "_after"},
        "setup_ms_including_development_probe": setup_ms,
        "development_probe": probe,
        "search": search,
        "duplicate_control": duplicate,
    }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out", type=Path, required=True)
    args = parser.parse_args()
    reset_runtime()
    report = run()
    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text(json.dumps(report, indent=2, sort_keys=True) + "\n",
                        encoding="utf-8", newline="\n")  # fmt: skip


if __name__ == "__main__":
    main()
