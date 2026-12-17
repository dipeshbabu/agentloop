"""Measure CPU recording, local pipe transport, and resource analysis separately."""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import multiprocessing
import platform
import statistics
import time
from dataclasses import asdict
from pathlib import Path

from agentloop.events import AgentEvent, utc_now_iso
from agentloop.resource_profile import (
    ProcessSampler,
    ProfileLimits,
    ProfileScope,
    ResourceSample,
    SpanRef,
    SpanWindow,
    Worker,
    build_resource_profile,
    local_clock_anchor,
)
from agentloop.tracer import AgentTrace

STAGES = 8
ROUNDS = 1_200


def _digest(seed: bytes) -> bytes:
    pad = bytes(2048)
    for _ in range(ROUNDS):
        seed = hashlib.sha256(seed + pad).digest()
    return seed


def _run(worker, limits, *, traced):
    seed = b"agentloop-resource-profile-v1"
    windows = []
    sampler = ProcessSampler(worker, limits=limits) if traced else None
    samples = []
    started = time.perf_counter_ns()
    trace = AgentTrace("profile-benchmark") if traced else None
    for index in range(STAGES):
        if trace is None or sampler is None:
            seed = _digest(seed)
            continue
        before = time.monotonic_ns()
        started_at = utc_now_iso()
        seed = _digest(seed)
        snapshot = sampler.sample()
        if snapshot is not None:
            samples.append(snapshot)
        after = time.monotonic_ns()
        span = f"stage-{index}"
        trace.add_event(
            AgentEvent(span, trace.run_id, "tool_call", span, started_at, utc_now_iso(),
                       (after - before) / 1_000_000)
        )  # fmt: skip
        windows.append(SpanWindow(SpanRef(trace.run_id, span), worker, before, after))
    if trace is not None:
        trace.finish()
    return time.perf_counter_ns() - started, seed.hex(), samples, windows


def _echo(connection):
    with connection:
        while True:
            try:
                message = connection.recv_bytes(4_000_000)
            except EOFError:
                return
            connection.send_bytes(message)


def _trial(worker, limits, connection, index):
    if index % 2:
        plain, reference, _, _ = _run(worker, limits, traced=False)
        traced, output, samples, windows = _run(worker, limits, traced=True)
    else:
        traced, output, samples, windows = _run(worker, limits, traced=True)
        plain, reference, _, _ = _run(worker, limits, traced=False)
    if reference != output or len(samples) != STAGES:
        raise RuntimeError("paired workloads or recording coverage differ")
    anchor = local_clock_anchor(worker, wall_uncertainty_ns=0, valid_ns=60 * 1_000_000_000)
    transport_start = time.perf_counter_ns()
    packet = json.dumps({
        "samples": [row.to_dict() for row in samples],
        "spans": [asdict(row) for row in windows],
        "anchor": asdict(anchor),
    }, separators=(",", ":")).encode()  # fmt: skip
    connection.send_bytes(packet)
    if not connection.poll(5.0):
        raise RuntimeError("local transport did not acknowledge the capture")
    received = connection.recv_bytes(4_000_000)
    if received != packet:
        raise RuntimeError("local pipe changed the capture payload")
    samples = [ResourceSample.from_dict(row) for row in json.loads(received)["samples"]]
    transport = time.perf_counter_ns() - transport_start
    analysis_start = time.perf_counter_ns()
    profile = build_resource_profile(
        worker.scope, samples=samples, spans=windows, anchors=[anchor], limits=limits
    )
    analysis = time.perf_counter_ns() - analysis_start
    return {
        "trial": index,
        "order": "plain_first" if index % 2 else "traced_first",
        "output_sha256": output,
        "plain_ns": plain,
        "traced_ns": traced,
        "recording_delta_ns": traced - plain,
        "transport_roundtrip_ns": transport,
        "analysis_ns": analysis,
        "bytes": len(packet),
        "capture_sha256": hashlib.sha256(packet).hexdigest(),
        "profile_sha256": profile["profile_sha256"],
        "coverage": profile["coverage"],
    }


def _stats(values):
    ordered = sorted(values)
    return {
        "median_ms": statistics.median(ordered) / 1_000_000,
        "p95_ms": ordered[math.ceil(len(ordered) * 0.95) - 1] / 1_000_000,
    }


def run(pairs: int, *, nvidia_device: int | None = None) -> dict:
    if not 10 <= pairs <= 100:
        raise ValueError("run 10 to 100 counterbalanced pairs")
    worker = Worker(
        ProfileScope("resource-benchmark", "local-fixture"), "local", "benchmark", "local"
    )
    limits = ProfileLimits(max_samples=STAGES, min_sample_interval_ns=0)
    ctx = multiprocessing.get_context("spawn")
    host, endpoint = ctx.Pipe()
    relay = ctx.Process(target=_echo, args=(endpoint,))
    relay.start()
    endpoint.close()
    rows = []
    try:
        with host:
            _trial(worker, limits, host, 0)  # explicit warmup outside the recorded comparisons
            for index in range(1, pairs + 1):
                rows.append(_trial(worker, limits, host, index))
    finally:
        relay.join(5)
        if relay.is_alive():
            relay.terminate()
            relay.join(2)
    gpu = None
    if nvidia_device is not None:
        from agentloop.nvidia_telemetry import sample_nvidia_device

        reading = sample_nvidia_device(worker, 0, device_index=nvidia_device)
        gpu = reading.to_dict() if reading is not None else None
    return {
        "schema": "agentloop.resource_overhead_benchmark/v1",
        "platform": platform.platform(),
        "python": platform.python_version(),
        "cpu_workload": {"stages": STAGES, "sha256_rounds_per_stage": ROUNDS, "pairs": pairs},
        "gpu_device_snapshot": gpu,
        "metrics": {
            name: _stats([row[name] for row in rows])
            for name in (
                "plain_ns",
                "traced_ns",
                "recording_delta_ns",
                "transport_roundtrip_ns",
                "analysis_ns",
            )
        },  # fmt: skip
        "rows": rows,
    }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--pairs", type=int, default=24)
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--nvidia-device", type=int)
    options = parser.parse_args()
    result = run(options.pairs, nvidia_device=options.nvidia_device)
    options.out.parent.mkdir(parents=True, exist_ok=True)
    options.out.write_text(
        json.dumps(result, indent=2, sort_keys=True) + "\n", encoding="utf-8", newline="\n"
    )


if __name__ == "__main__":
    main()
