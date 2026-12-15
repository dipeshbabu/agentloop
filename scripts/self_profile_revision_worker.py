"""Trusted benchmark worker for one explicitly selected local AgentLoop revision."""

from __future__ import annotations

import argparse
import hashlib
import json
import sys
import tempfile
import time
import tracemalloc
from contextlib import nullcontext
from pathlib import Path
from typing import Any

_MAX_TRACE_BYTES = 8 * 1024 * 1024


def _digest(value: Any) -> str:
    data = json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False)
    return hashlib.sha256(data.encode("utf-8")).hexdigest()


def profile(source: bytes, *, instrumented: bool, memory: bool) -> dict[str, Any]:
    from agentloop.acceptance import AcceptanceContract
    from agentloop.entrypoint import _analysis_payload
    from agentloop.execution_ir import build_execution_ir
    from agentloop.html_report import analysis_to_html
    from agentloop.optimization_search import (
        Intervention,
        Objective,
        SearchBudget,
        SearchSpec,
        run_search,
    )
    from agentloop.store import SQLiteTraceStore
    from agentloop.timing_sensitivity import timing_sensitivity
    from agentloop.tracer import AgentTrace, bind_trace_context, trace_tool_call

    timings = {}
    observed = AgentTrace("agentloop-revision-profile") if instrumented else None

    def stage(name, operation):
        started = time.perf_counter_ns()
        with trace_tool_call(name) if observed else nullcontext():
            result = operation()
        timings[name] = (time.perf_counter_ns() - started) / 1_000_000
        return result

    probe = SearchSpec(
        interventions=[Intervention("probe")],
        tuning_cases=["tuning"],
        held_out_cases=["held-a", "held-b"],
        objectives=[Objective("runtime_ms")],
        acceptance=AcceptanceContract(5, min_quality=1, min_tasks=2, repetitions=2),
        budget=SearchBudget(max_attempts=10),
    )

    with tempfile.TemporaryDirectory(prefix="agentloop-self-profile-") as directory:
        started = time.perf_counter_ns()
        if memory:
            tracemalloc.start()
        try:
            with bind_trace_context(observed) if observed else nullcontext():
                trace = stage("decode_trace", lambda: AgentTrace.from_dict(json.loads(source)))
                store = stage(
                    "create_trace_store",
                    lambda: SQLiteTraceStore(str(Path(directory) / "self-profile.sqlite3")),
                )
                stage("store_trace", lambda: store.save_trace(trace, project_id="self-profile"))
                stored = stage(
                    "read_trace",
                    lambda: store.get_trace(trace.run_id, project_id="self-profile"),
                )
                if stored is None:
                    raise ValueError("the trace store did not return the saved trace")
                ir = stage("build_execution_ir", lambda: build_execution_ir(stored))
                timing = stage(
                    "timing_sensitivity", lambda: timing_sensitivity(ir, max_simulations=8)
                )
                analysis = stage("analyze_trace", lambda: _analysis_payload(stored))
                html = stage("render_html", lambda: analysis_to_html(analysis))
                search = stage(
                    "search_bookkeeping",
                    lambda: run_search(
                        probe,
                        lambda actions, task: {
                            "quality": 1.0,
                            "runtime_ms": 75 if actions else 100,
                        },
                    ),
                )
            elapsed = (time.perf_counter_ns() - started) / 1_000_000
            peak = tracemalloc.get_traced_memory()[1] if memory else None
        finally:
            if memory:
                tracemalloc.stop()
            if observed:
                observed.finish()
    return {
        "schema": "agentloop.self_profile_revision_trial/v1",
        "metrics": {"elapsed_ms": elapsed, "peak_python_allocations_bytes": peak},
        "stage_ms": timings,
        "hashes": {
            "trace": _digest(stored.to_dict()),
            "ir": _digest(ir),
            "timing_sensitivity": _digest(timing),
            "analysis": _digest(analysis),
            "html": hashlib.sha256(html.encode("utf-8")).hexdigest(),
            "search": search["report_sha256"],
        },
        "contract": {
            "storage_roundtrip": _digest(stored.to_dict()) == _digest(trace.to_dict()),
            "complete_analysis": analysis["report"]["analysis_complete"] is True
            and analysis["diagnosis"]["analysis_complete"] is True,
            "operations_preserved": len(ir["operations"]) == len(trace.events),
            "search_probe": search["decision"]["status"] == "recommend_for_review"
            and search["held_out"]["pairs"] == 4,
        },
        "profile": observed.to_dict() if observed else None,
    }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--checkout", type=Path, required=True)
    parser.add_argument("--trace", type=Path, required=True)
    parser.add_argument("--instrumented", action="store_true")
    parser.add_argument("--memory", action="store_true")
    args = parser.parse_args()
    checkout = args.checkout.resolve()
    sys.path.insert(0, str(checkout))
    import agentloop

    if Path(agentloop.__file__).resolve().parent != (checkout / "agentloop").resolve():
        parser.error("AgentLoop did not load from the selected checkout")
    with args.trace.open("rb") as stream:
        source = stream.read(_MAX_TRACE_BYTES + 1)
    if len(source) > _MAX_TRACE_BYTES:
        parser.error("trace fixture exceeds the 8 MiB limit")
    results = profile(source, instrumented=args.instrumented, memory=args.memory)
    print(json.dumps(results, allow_nan=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
