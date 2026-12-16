"""Profile AgentLoop analysis and verify a host-authored report-reuse proposal."""

from __future__ import annotations

import argparse
import difflib
import hashlib
import json
import platform
import subprocess  # nosec B404 - read-only Git and the fixed trusted benchmark worker
import sys
import time
import tracemalloc
from collections.abc import Callable
from contextlib import nullcontext
from pathlib import Path
from typing import Any

import agentloop
from agentloop.acceptance import AcceptanceContract, evaluate_acceptance
from agentloop.entrypoint import _analysis_payload
from agentloop.execution_ir import build_execution_ir
from agentloop.experiment_artifacts import write_bytes_once, write_once
from agentloop.experiment_types import canonical, fingerprint
from agentloop.findings import build_diagnosis
from agentloop.html_report import analysis_to_html
from agentloop.interoperability.validation import parse_json_bytes
from agentloop.optimizer import build_optimization_plan
from agentloop.studies import summarize_values
from agentloop.timing_sensitivity import timing_sensitivity
from agentloop.tracer import AgentTrace, bind_trace_context, trace_tool_call
from agentloop.transformations import validation_environment
from agentloop.version import __version__
from scripts.benchmark_graph import synthetic_trace
from scripts.measure_instrumentation import timed

_ROOT = Path(__file__).resolve().parents[1]
_SHAPES = ("serial", "fanout")
_MODES = ("baseline", "noop", "reuse_report", "instrumented")
_SCHEMA = "agentloop.self_profile/v1"
_MAX_RECORDED_TRACE_BYTES = 8 * 1024 * 1024


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _git(*args: str, cwd: Path = _ROOT) -> subprocess.CompletedProcess[str]:
    return subprocess.run(  # nosec B603 B607 - static read-only argv, no shell
        ["git", *args],
        cwd=cwd,
        check=True,
        capture_output=True,
        text=True,
        timeout=30,
    )


def _verify_source(source_revision: str) -> dict[str, str]:
    if len(source_revision) != 40 or any(
        char not in "0123456789abcdef" for char in source_revision
    ):
        raise ValueError("source_revision must be a forty-character Git commit")
    if _git("rev-parse", "HEAD").stdout.strip() != source_revision:
        raise ValueError("the checked-out HEAD differs from the requested source revision")
    package = Path(agentloop.__file__).resolve().parent
    if package != (_ROOT / "agentloop").resolve():
        raise ValueError("run with AgentLoop imported from the pinned source checkout")
    if _git("status", "--porcelain", "--untracked-files=all", "--", "agentloop").stdout:
        raise ValueError("the runtime package must match the pinned source checkout")
    return {
        relative: _sha((_ROOT / relative).read_bytes())
        for relative in _git("ls-files", "--", "agentloop").stdout.splitlines()
        if relative.endswith(".py")
    }


def _verify_revision_checkout(checkout: Path, revision: str) -> dict[str, str]:
    if len(revision) != 40 or any(char not in "0123456789abcdef" for char in revision):
        raise ValueError("each source revision must be a forty-character Git commit")
    if _git("rev-parse", "HEAD", cwd=checkout).stdout.strip() != revision:
        raise ValueError("checked-out HEAD differs from its pinned source revision")
    folders = ("agentloop", "dashboard")
    if _git("status", "--porcelain", "--untracked-files=all", "--", *folders, cwd=checkout).stdout:
        raise ValueError("runtime package files must match their pinned revision")
    return {
        relative: _sha((checkout / relative).read_bytes())
        for relative in _git("ls-files", "--", *folders, cwd=checkout).stdout.splitlines()
        if relative.endswith(".py")
    }


def _revision_attempt(
    root, relative, checkout, source, *, worker, instrumented=False, memory=False
):
    row: dict[str, Any] = {"status": "failed", "metrics": {}}
    started = time.perf_counter_ns()
    argv = [sys.executable, "-I", str(worker), "--checkout", str(checkout), "--trace", str(source)]
    if instrumented:
        argv.append("--instrumented")
    if memory:
        argv.append("--memory")
    try:
        result = subprocess.run(  # nosec B603 - fixed trusted driver, opted-in local source checkout
            argv,
            cwd=root,
            env=validation_environment(),
            capture_output=True,
            check=False,
            timeout=90,
        )
        row["subprocess_ms"] = (time.perf_counter_ns() - started) / 1_000_000
        if result.returncode:
            row.update(exit_code=result.returncode, stderr_sha256=_sha(result.stderr))
        else:
            payload = parse_json_bytes(result.stdout)
            if (
                not isinstance(payload, dict)
                or payload.get("schema") != "agentloop.self_profile_revision_trial/v1"
                or not isinstance(payload.get("metrics"), dict)
                or not isinstance(payload.get("hashes"), dict)
                or not isinstance(payload.get("contract"), dict)
            ):
                raise ValueError("worker returned an unsupported trial receipt")
            elapsed = payload["metrics"].get("elapsed_ms")
            peak = payload["metrics"].get("peak_python_allocations_bytes")
            if (
                type(elapsed) not in (int, float)
                or elapsed < 0
                or (memory and (type(peak) is not int or peak < 0))
                or set(payload["hashes"])
                != {"trace", "ir", "timing_sensitivity", "analysis", "html", "search"}
                or set(payload["contract"])
                != {
                    "storage_roundtrip",
                    "complete_analysis",
                    "operations_preserved",
                    "search_probe",
                }
            ):
                raise ValueError("worker trial lacks the required measurements or contract checks")
            row.update(payload, status="ok")
    except (OSError, ValueError, subprocess.SubprocessError) as error:
        row["error_type"] = type(error).__name__
    except KeyboardInterrupt:
        row["status"] = "cancelled"
        raise
    finally:
        write_once(root, relative, row)
    return row


def _check_revision_trial(row, reference):
    if row["status"] == "ok":
        checks = {
            "output_equivalent": row["hashes"] == reference.get("hashes"),
            "contract": bool(row["contract"])
            and all(value is True for value in row["contract"].values()),
        }
        row = {
            **row,
            "checks": checks,
            "metrics": {**row["metrics"], "quality": float(all(checks.values()))},
        }
    return row


def _trace_fixture(shape: str, size: int) -> AgentTrace:
    trace = synthetic_trace(shape, size)
    trace.metadata.update(synthetic=True, source="self-profile-fixture")
    # The graph fixture has distinct tool names. Add repeated read names
    # so the analysis compares findings and rankings as well as empty graphs.
    for index, event in enumerate(trace.events):
        event.name = ("load_index", "read_document")[index % 2]
    return trace


def _proposal() -> bytes:
    relative = "agentloop/entrypoint.py"
    original = (_ROOT / relative).read_text(encoding="utf-8")
    call = "    diagnosis = build_diagnosis(trace, sort_by=sort_by)\n"
    if original.count(call) != 1:
        raise ValueError("the pinned analyzer no longer matches the report-reuse proposal")
    replacement = "    diagnosis = build_diagnosis(trace, sort_by=sort_by, report=report)\n"
    return "".join(
        difflib.unified_diff(
            original.splitlines(keepends=True),
            original.replace(call, replacement).splitlines(keepends=True),
            fromfile=f"a/{relative}",
            tofile=f"b/{relative}",
        )
    ).encode("utf-8")


def _pipeline(source: bytes, mode: str) -> tuple[dict[str, Any], str]:
    def stage(name: str, operation: Callable[[], Any]) -> Any:
        scope = trace_tool_call(name) if mode == "instrumented" else nullcontext()
        with scope:
            return operation()

    trace = stage("ingest_trace", lambda: AgentTrace.from_dict(json.loads(source)))
    ir = stage("build_execution_ir", lambda: build_execution_ir(trace))
    sensitivity = stage("timing_sensitivity", lambda: timing_sensitivity(ir, max_simulations=8))
    report = stage("trace_report", trace.report)
    diagnosis = stage(
        "build_diagnosis",
        lambda: build_diagnosis(trace, report=report if mode == "reuse_report" else None),
    )
    plan = stage("build_optimization_plan", lambda: build_optimization_plan(trace, report=report))
    analysis = {
        "trace": trace.to_dict(),
        "report": report,
        "diagnosis": diagnosis,
        "optimization": plan,
    }
    html = stage("render_html", lambda: analysis_to_html(analysis))
    return {"analysis": analysis, "ir": ir, "timing_sensitivity": sensitivity}, html


def _checks(
    output: tuple[dict[str, Any], str], expected: dict[str, Any], size: int
) -> dict[str, bool]:
    packet, html = output
    analysis = packet["analysis"]
    return {
        "analysis": fingerprint(analysis) == expected["analysis_sha256"],
        "ir": fingerprint(packet["ir"]) == expected["ir_sha256"],
        "timing_sensitivity": fingerprint(packet["timing_sensitivity"])
        == expected["timing_sha256"],
        "html": _sha(html.encode("utf-8")) == expected["html_sha256"],
        "contract": (
            len(analysis["trace"]["events"]) == size
            and len(packet["ir"]["operations"]) == size
            and analysis["report"]["analysis_complete"] is True
            and analysis["diagnosis"]["analysis_complete"] is True
        ),
    }


def _reference(source: bytes) -> dict[str, Any]:
    trace = AgentTrace.from_dict(json.loads(source))
    # The normal analyzer is the equivalent-output oracle for each frozen fixture.
    analysis = _analysis_payload(trace)
    return {
        "analysis_sha256": fingerprint(analysis),
        "ir_sha256": fingerprint(build_execution_ir(trace)),
        "timing_sha256": fingerprint(timing_sensitivity(trace, max_simulations=8)),
        "html_sha256": _sha(analysis_to_html(analysis).encode("utf-8")),
    }


def _order(index: int, repetition: int) -> tuple[str, ...]:
    offset = index % len(_MODES)
    order = _MODES[offset:] + _MODES[:offset]
    return order if repetition % 2 == 0 else order[::-1]


def _attempt(root, relative, source, size, expected, mode, *, memory=False, input_kind="synthetic"):
    row: dict[str, Any] = {"mode": mode, "status": "running", "metrics": {}}
    observed = (
        AgentTrace(
            "agentloop-self-profile",
            metadata={"synthetic": input_kind == "synthetic", "condition": mode},
        )
        if mode == "instrumented"
        else None
    )
    try:
        scope = bind_trace_context(observed) if observed else nullcontext()
        with scope:
            if memory:
                tracemalloc.start()
                try:
                    output = _pipeline(source, mode)
                    row["metrics"]["peak_traced_bytes"] = tracemalloc.get_traced_memory()[1]
                finally:
                    tracemalloc.stop()
            else:
                output, row["metrics"]["elapsed_ms"] = timed(lambda: _pipeline(source, mode))
        row["checks"] = _checks(output, expected, size)
        row["metrics"]["quality"] = float(all(row["checks"].values()))
        row["analysis_sha256"] = fingerprint(output[0]["analysis"])
        row["html_sha256"] = _sha(output[1].encode("utf-8"))
        row["status"] = "ok"
    except Exception as error:
        row.update(status="failed", error_type=type(error).__name__)
    except BaseException:
        row["status"] = "cancelled"
        raise
    finally:
        if observed is not None:
            observed.finish()
            row["profile"] = f"{relative}/profile.json"
            write_once(root, row["profile"], observed.to_dict())
        write_once(root, f"{relative}/attempt.json", row)
    return row


def _fixture_inputs(sizes, traces):
    if traces is None:
        for shape in _SHAPES:
            for size in sizes:
                source = (canonical(_trace_fixture(shape, size).to_dict()) + "\n").encode("utf-8")
                yield f"{shape}-{size}", shape, size, source
        return

    seen = set()
    for index, path in enumerate(traces, 1):
        with Path(path).open("rb") as stream:
            source = stream.read(_MAX_RECORDED_TRACE_BYTES + 1)
        if len(source) > _MAX_RECORDED_TRACE_BYTES:
            raise ValueError("recorded trace exceeds the 8 MiB fixture limit")
        digest = _sha(source)
        if digest in seen:
            raise ValueError("recorded traces must have distinct contents")
        seen.add(digest)
        size = len(AgentTrace.from_dict(json.loads(source)).events)
        if not 1 <= size <= 2048:
            raise ValueError("a recorded trace must have between 1 and 2048 events")
        yield f"recorded-{index:02d}", "recorded", size, source


def _validate_fixture_selection(sizes, traces, repetitions):
    if traces is None and (
        len(set(sizes)) != len(sizes)
        or not 2 <= len(sizes) <= 4
        or any(type(size) is not int or not 8 <= size <= 2048 for size in sizes)
    ):
        raise ValueError("use two to four distinct trace sizes from 8 to 2048")
    if traces is not None and not 2 <= len(traces) <= 8:
        raise ValueError("provide two to eight recorded traces")
    if type(repetitions) is not int or not 2 <= repetitions <= 20 or repetitions % 2:
        raise ValueError("use an even repetition count from 2 to 20 for counterbalancing")


def run_revision_comparison(
    out,
    *,
    source_revision: str,
    candidate_checkout: Path,
    candidate_revision: str,
    sizes=(32, 128),
    traces=None,
    repetitions=4,
    memory=False,
):
    """Measure pinned, trusted revisions with the same independent worker and fixtures."""
    _validate_fixture_selection(sizes, traces, repetitions)
    candidate = candidate_checkout.resolve()
    sources = {
        "baseline": _verify_revision_checkout(_ROOT, source_revision),
        "candidate": _verify_revision_checkout(candidate, candidate_revision),
    }
    worker = Path(__file__).with_name("self_profile_revision_worker.py").resolve()
    worker_sha = _sha(worker.read_bytes())
    modes = ("baseline", "noop", "candidate", "instrumented")
    root = Path(out).resolve()
    root.mkdir(parents=True, exist_ok=False)
    fixtures = {}
    for case_id, _, _, contents in _fixture_inputs(sizes, traces):
        relative = f"fixtures/{case_id}.json"
        write_bytes_once(root, relative, contents)
        fixtures[case_id] = (relative, _sha(contents))
    contract = AcceptanceContract(
        5,
        min_quality=1,
        min_tasks=len(fixtures),
        repetitions=repetitions,
        required_checks=("output_equivalent", "contract"),
    )
    write_once(
        root,
        "protocol.json",
        {
            "schema": "agentloop.self_profile_revision_comparison/v1",
            "baseline_revision": source_revision,
            "candidate_revision": candidate_revision,
            "package_sources_sha256": sources,
            "harness_sha256": _sha(Path(__file__).read_bytes()),
            "worker_sha256": worker_sha,
            "fixtures": fixtures,
            "contract": contract.frozen(),
            "platform": platform.platform(),
            "python": platform.python_version(),
            "memory": memory,
        },
    )
    references = {}
    for case_id, (relative, digest) in fixtures.items():
        source = root / relative
        if _sha(source.read_bytes()) != digest:
            raise ValueError("frozen revision fixture changed")
        references[case_id] = _revision_attempt(
            root, f"references/{case_id}.json", _ROOT, source, worker=worker
        )
    pairs = []
    memory_rows = []
    for index, (case_id, (relative, digest)) in enumerate(fixtures.items()):
        source = root / relative
        reference = references[case_id]
        if reference["status"] != "ok":
            continue
        order = modes[index % len(modes) :] + modes[: index % len(modes)]
        for repetition in range(repetitions):
            if _sha(source.read_bytes()) != digest or _sha(worker.read_bytes()) != worker_sha:
                raise ValueError("frozen fixture or revision worker changed")
            trial_order = order if repetition % 2 == 0 else order[::-1]
            trials = {}
            for mode in trial_order:
                sample = _revision_attempt(
                    root,
                    f"attempts/{case_id}/{repetition:02d}/{mode}.json",
                    candidate if mode == "candidate" else _ROOT,
                    source,
                    worker=worker,
                    instrumented=mode == "instrumented",
                )
                trials[mode] = _check_revision_trial(sample, reference)
            pairs.append(
                {"case": case_id, "repetition": repetition, "order": trial_order, "trials": trials}
            )
        if memory:
            for mode, checkout in (("baseline", _ROOT), ("candidate", candidate)):
                sample = _revision_attempt(
                    root,
                    f"memory/{case_id}/{mode}.json",
                    checkout,
                    source,
                    worker=worker,
                    memory=True,
                )
                memory_rows.append(
                    {
                        "case": case_id,
                        "mode": mode,
                        "result": _check_revision_trial(sample, reference),
                    }
                )
    if sources != {
        "baseline": _verify_revision_checkout(_ROOT, source_revision),
        "candidate": _verify_revision_checkout(candidate, candidate_revision),
    }:
        raise ValueError("a runtime revision changed during the comparison")
    decisions = {
        mode: evaluate_acceptance(
            contract,
            [
                {
                    "case": pair["case"],
                    "repetition": pair["repetition"],
                    "baseline": pair["trials"]["baseline"],
                    "candidate": pair["trials"][mode],
                }
                for pair in pairs
            ],
            primary="elapsed_ms",
        )
        for mode in ("noop", "candidate")
    }
    observer_overhead = []
    for pair in pairs:
        trials = pair["trials"]
        if all(
            trials[mode].get("metrics", {}).get("quality") == 1
            for mode in ("baseline", "instrumented")
        ):
            observer_overhead.append(
                trials["instrumented"]["metrics"]["elapsed_ms"]
                - trials["baseline"]["metrics"]["elapsed_ms"]
            )
    verified = (
        source_revision != candidate_revision
        and len(pairs) == len(fixtures) * repetitions
        and all(
            row["metrics"].get("quality") == 1 for pair in pairs for row in pair["trials"].values()
        )
        and all(row["result"]["metrics"].get("quality") == 1 for row in memory_rows)
        and decisions["noop"]["verdict"] != "accepted"
        and decisions["candidate"]["verdict"] == "accepted"
    )
    summary = {
        "schema": "agentloop.self_profile_revision_comparison/v1",
        "baseline_revision": source_revision,
        "candidate_revision": candidate_revision,
        "verified": verified,
        "decisions": decisions,
        "pairs": pairs,
        "memory": memory_rows,
        "instrumentation_overhead_ms": summarize_values(observer_overhead),
    }
    write_once(root, "summary.json", summary)
    return summary


def run(out, *, source_revision, sizes=(32, 128), traces=None, repetitions=4, memory=False):
    _validate_fixture_selection(sizes, traces, repetitions)
    package_sources = _verify_source(source_revision)
    proposal = _proposal()
    root = Path(out).resolve()
    root.mkdir(parents=True, exist_ok=False)
    write_bytes_once(root, "proposal.diff", proposal)
    input_kind = "synthetic" if traces is None else "recorded"
    fixtures = []
    for case_id, shape, size, source in _fixture_inputs(sizes, traces):
        relative = f"fixtures/{case_id}.json"
        write_bytes_once(root, relative, source)
        fixtures.append(
            {
                "case": case_id,
                "shape": shape,
                "spans": size,
                "trace": relative,
                "sha256": _sha(source),
            }
        )
    contract = AcceptanceContract(
        min_improvement_pct=5,
        min_quality=1,
        required_checks=("analysis", "ir", "timing_sensitivity", "html", "contract"),
        repetitions=repetitions,
        min_tasks=len(fixtures),
    )
    write_once(
        root,
        "protocol.json",
        {
            "schema": _SCHEMA,
            "source_revision": source_revision,
            "package_sources_sha256": package_sources,
            "harness_sha256": _sha(Path(__file__).read_bytes()),
            "agentloop_version": __version__,
            "python": platform.python_version(),
            "platform": platform.platform(),
            "input_kind": input_kind,
            "fixtures": fixtures,
            "memory": memory,
            "planned_attempts": [
                {"case": fixture["case"], "repetition": rep, "order": _order(index, rep)}
                for index, fixture in enumerate(fixtures)
                for rep in range(repetitions)
            ],
            "contract": contract.frozen(),
            "proposal": "Pass the already computed trace report to build_diagnosis in analysis payload construction.",
            "proposal_sha256": _sha(proposal),
            "cost_usd": None,
        },
    )
    attempts = []
    memory_attempts = []
    for index, fixture in enumerate(fixtures):
        case_id, size = fixture["case"], fixture["spans"]
        source = (root / fixture["trace"]).read_bytes()
        if _sha(source) != fixture["sha256"]:
            raise ValueError("a frozen trace fixture changed")
        expected = _reference(source)
        write_once(root, f"references/{case_id}.json", expected)
        for repetition in range(repetitions):
            order = _order(index, repetition)
            measurements = {
                mode: _attempt(
                    root,
                    f"attempts/{case_id}/{repetition:02d}/{mode}",
                    source,
                    size,
                    expected,
                    mode,
                    input_kind=input_kind,
                )
                for mode in order
            }
            attempts.append(
                {
                    "case": case_id,
                    "repetition": repetition,
                    "order": order,
                    "measurements": measurements,
                }
            )
        if memory:
            measurements = {
                mode: _attempt(
                    root,
                    f"memory/{case_id}/{mode}",
                    source,
                    size,
                    expected,
                    mode,
                    memory=True,
                    input_kind=input_kind,
                )
                for mode in ("baseline", "reuse_report")
            }
            memory_attempts.append({"case": case_id, "measurements": measurements})
    decisions = {
        mode: evaluate_acceptance(
            contract,
            [
                {
                    "case": row["case"],
                    "repetition": row["repetition"],
                    "baseline": row["measurements"]["baseline"],
                    "candidate": row["measurements"][mode],
                }
                for row in attempts
            ],
            primary="elapsed_ms",
        )
        for mode in ("reuse_report", "noop")
    }
    overhead = []
    for row in attempts:
        baseline = row["measurements"]["baseline"]
        instrumented = row["measurements"]["instrumented"]
        overhead.append(
            instrumented["metrics"]["elapsed_ms"] - baseline["metrics"]["elapsed_ms"]
            if all(arm.get("metrics", {}).get("quality") == 1 for arm in (baseline, instrumented))
            else None
        )
    control_qualified = all(
        row["measurements"]["noop"]["metrics"].get("quality") == 1 for row in attempts
    )
    verified = (
        decisions["reuse_report"]["verdict"] == "accepted"
        and decisions["noop"]["verdict"] != "accepted"
        and control_qualified
    )
    summary = {
        "schema": _SCHEMA,
        "source_revision": source_revision,
        "input_kind": input_kind,
        "attempts": attempts,
        "profile_overhead_ms": summarize_values(overhead),
        "memory_attempts": memory_attempts,
        "decisions": decisions,
        "control_qualified": control_qualified,
        "verified": verified,
        "limits": (
            "One host and the selected trace corpus. Recorded inputs are replays. "
            "Memory is sampled in separate runs as Python allocations. The proposal is review evidence only."
        ),
    }
    write_once(root, "summary.json", summary)
    return summary


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--source-revision", required=True)
    parser.add_argument("--candidate-checkout", type=Path)
    parser.add_argument("--candidate-revision")
    inputs = parser.add_mutually_exclusive_group()
    inputs.add_argument("--sizes", type=int, nargs="+", default=[32, 128])
    inputs.add_argument(
        "--trace", type=Path, action="append", help="Repeat for 2–8 recorded traces."
    )
    parser.add_argument("--repetitions", type=int, default=4)
    parser.add_argument("--memory", action="store_true")
    args = parser.parse_args()
    if bool(args.candidate_checkout) != bool(args.candidate_revision):
        parser.error("provide both --candidate-checkout and --candidate-revision")
    try:
        inputs = {
            "source_revision": args.source_revision,
            "sizes": args.sizes,
            "traces": args.trace,
            "repetitions": args.repetitions,
            "memory": args.memory,
        }
        if args.candidate_checkout:
            summary = run_revision_comparison(
                args.out,
                candidate_checkout=args.candidate_checkout,
                candidate_revision=args.candidate_revision,
                **inputs,
            )
        else:
            summary = run(args.out, **inputs)
    except (ValueError, OSError, subprocess.SubprocessError) as error:
        parser.error(str(error))
    print(
        json.dumps(
            {
                "verified": summary["verified"],
                "decisions": {
                    mode: result["verdict"] for mode, result in summary["decisions"].items()
                },
            }
        )
    )
    return 0 if summary["verified"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
