import json
import subprocess
from dataclasses import replace
from threading import Event

import pytest

from agentloop import nvidia_telemetry, resource_profile
from agentloop.events import AgentEvent
from agentloop.resource_profile import (
    ClockAnchor,
    ProcessSampler,
    ProfileLimits,
    ProfileScope,
    ResourceProfileError,
    ResourceSample,
    SpanLink,
    SpanRef,
    SpanWindow,
    Worker,
    attach_profile_summary,
    build_resource_profile,
    otlp_resource_links,
)
from agentloop.tracer import AgentTrace

SCOPE = ProfileScope("project", "tenant-1")
COORDINATOR = Worker(SCOPE, "front", "process-1", "boot-1")
WORKER = Worker(SCOPE, "backend", "process-2", "boot-2")


def sample(worker, sequence, time, *, rss=1024):
    return ResourceSample(worker, sequence, time, "process", worker.instance, {"rss": rss}, {})


def test_queue_intervals_and_partial_order_for_cross_process_fanout():
    producer = SpanWindow(SpanRef("run", "enqueue"), COORDINATOR, 10, 20)
    one = SpanWindow(SpanRef("worker-run", "one"), WORKER, 30, 45)
    two = SpanWindow(SpanRef("worker-run", "two"), WORKER, 33, 80)
    links = [SpanLink(SCOPE, producer.ref, span.ref, "queue") for span in (one, two)]
    anchors = [
        ClockAnchor(COORDINATOR, 20, 1_000, 5, 1_000),
        ClockAnchor(WORKER, 30, 1_020, 10, 1_000),
    ]
    profile = build_resource_profile(
        SCOPE, samples=[], spans=[producer, one, two], links=links, anchors=anchors
    )
    assert [link["wait_ns"] for link in profile["links"]] == [[5, 35], [8, 38]]
    assert profile["linked_critical_path"] == {
        "status": "observed_links",
        "basis": "linked spans and bounded handoff gaps",
        "lower_ns": 65,
        "upper_ns": 95,
    }
    skewed = [anchors[0], replace(anchors[1], epoch_ns=1_001)]
    uncertain = build_resource_profile(
        SCOPE, samples=[], spans=[producer, one], links=links, anchors=skewed
    )
    assert uncertain["links"][0]["status"] == "uncertain_order"
    assert uncertain["links"][0]["wait_ns"] == [0, 16]
    assert uncertain["links"][1]["status"] == "missing_span"
    assert uncertain["linked_critical_path"]["upper_ns"] is None
    absent = build_resource_profile(SCOPE, samples=[], spans=[producer, one], links=links)
    assert absent["links"][0]["status"] == "clock_unknown"
    reversed_clock = build_resource_profile(
        SCOPE, samples=[], spans=[producer, one], links=links,
        anchors=[anchors[0], replace(anchors[1], epoch_ns=900)],
    )  # fmt: skip
    assert reversed_clock["links"][0]["status"] == "clock_conflict"
    assert reversed_clock["links"][0]["wait_ns"] is None


def test_preserves_scope_restart_and_delivery_uncertainty_without_attribution():
    other = Worker(ProfileScope("project", "private-tenant"), "private-host", "private", "boot")
    restarted = replace(COORDINATOR, instance="process-restart", clock="boot-2")
    old = sample(COORDINATOR, 0, 0)
    repeated = sample(COORDINATOR, 2, 90)
    new = sample(restarted, 0, 90)
    first = SpanWindow(SpanRef("first", "first-root"), COORDINATOR, 40, 100)
    second = SpanWindow(SpanRef("second", "second-root"), COORDINATOR, 40, 100)
    measurement = ResourceSample(
        COORDINATOR, 0, 80, "span", "serve", {"request_latency": 4.5}, {}, first.ref
    )
    wrong_link = replace(measurement, worker=restarted, sequence=1)
    private = SpanWindow(SpanRef("private-trace", "private-span"), other, 0, 100)
    foreign_measurement = replace(measurement, span=private.ref, sequence=3)
    profile = build_resource_profile(
        SCOPE,
        samples=[repeated, repeated, old, replace(repeated, values={"rss": 2048}), new,
                 measurement, wrong_link, sample(other, 0, 100), foreign_measurement],
        spans=[first, second, private],
        links=[SpanLink(SCOPE, first.ref, private.ref, "related")],
        anchors=[ClockAnchor(COORDINATOR, 0, 100, 0, 100)],
        as_of_epoch_ns=200,
        limits=ProfileLimits(retention_ns=50),
    )  # fmt: skip
    coverage = profile["coverage"]
    assert coverage["duplicate_delivery"] == coverage["conflicting_delivery"] == 1
    assert coverage["scope_rejected"] == 4
    assert coverage["stale_samples"] == 1
    assert coverage["out_of_order_delivery"] == coverage["sequence_gaps"] == 1
    assert coverage["aggregate"] == coverage["attributed"] == coverage["unresolved_span"] == 1
    assert "private" not in json.dumps(profile)
    assert profile["provider_gpu"] == "unknown"
    assert profile["samples"][0]["span"] is None
    assert all(row["sequence"] != 2 for row in profile["samples"])


def test_payload_cardinality_limits_and_explicit_unknowns():
    samples = [
        ResourceSample(COORDINATOR, 0, 10, "process", "proc", {"io_read": None},
                       {"io_read": "permission_denied"}),
        sample(WORKER, 1, 10),
        sample(WORKER, 2, 30),
    ]  # fmt: skip
    profile = build_resource_profile(
        SCOPE, samples=samples, spans=[], limits=ProfileLimits(max_samples=2, max_workers=1)
    )
    assert profile["coverage"]["worker_limit"] == profile["coverage"]["sample_limit"] == 1
    assert profile["samples"][0]["unavailable"] == {"io_read": "permission_denied"}
    assert ResourceSample.from_dict(samples[0].to_dict()) == samples[0]
    with pytest.raises(ResourceProfileError, match="profile exceeds"):
        build_resource_profile(
            SCOPE, samples=samples, spans=[], limits=ProfileLimits(max_payload_bytes=1)
        )
    with pytest.raises(ResourceProfileError, match="directly observed"):
        ResourceSample(COORDINATOR, 0, 10, "device", "gpu", {"gpu_memory": 100}, {},
                       SpanRef("run", "span"))  # fmt: skip
    with pytest.raises(ResourceProfileError, match="explicit reasons"):
        ResourceSample(COORDINATOR, 0, 10, "pool", "pool", {"concurrency": None}, {})


def test_process_sampler_honors_cancel_interval_cap_and_unavailable_metrics(monkeypatch):
    counter = 0
    clock = 30
    sampler = ProcessSampler(
        COORDINATOR, limits=ProfileLimits(max_samples=2, min_sample_interval_ns=10)
    )

    def snapshot():
        nonlocal counter
        counter += 1
        return {
            "monotonic_ns": clock, "cpu_user_s": 2.0, "cpu_system_s": 1.0, "rss_bytes": None,
            "peak_rss_bytes": 1024, "io": None,
            "unavailable": {"rss": "permission_denied", "io": "platform"},
        }  # fmt: skip

    monkeypatch.setattr(resource_profile, "sample_process", snapshot)
    monkeypatch.setattr(resource_profile.time, "monotonic_ns", lambda: clock)
    cancelled = Event()
    cancelled.set()
    assert sampler.sample(cancel=cancelled) is None
    observation = sampler.sample()
    assert observation.values["cpu_user"] == 2_000
    assert observation.values["rss"] is None
    assert observation.unavailable["io_read"] == "platform"
    assert sampler.sample() is None
    clock += 11
    assert sampler.sample().sequence == 1
    clock += 11
    assert sampler.sample() is None
    assert counter == 2


def test_nvidia_device_measurements_are_optional_and_never_bound_to_spans(monkeypatch):
    monkeypatch.setattr(nvidia_telemetry.shutil, "which", lambda _: "nvidia-smi")

    def query(args, **kwargs):
        assert args[1] == "--id=0" and kwargs["timeout"] == 2
        return subprocess.CompletedProcess(args, 0, stdout="GPU-fixture, 16, N/A\n")

    monkeypatch.setattr(nvidia_telemetry.subprocess, "run", query)
    observation = nvidia_telemetry.sample_nvidia_device(WORKER, 0)
    assert observation.level == "device" and observation.span is None
    assert observation.values == {"gpu_memory": 16 * 1_048_576, "gpu_utilization": None}
    assert observation.unavailable == {"gpu_utilization": "driver_metric_unavailable"}

    def no_access(*args, **kwargs):
        raise PermissionError

    monkeypatch.setattr(nvidia_telemetry.subprocess, "run", no_access)
    unavailable = nvidia_telemetry.sample_nvidia_device(WORKER, 1)
    assert unavailable.unavailable == {
        "gpu_memory": "permission_denied", "gpu_utilization": "permission_denied",
    }  # fmt: skip
    monkeypatch.setattr(nvidia_telemetry.shutil, "which", lambda _: None)
    assert nvidia_telemetry.sample_nvidia_device(WORKER, 2).values["gpu_memory"] is None


def test_otlp_resource_links_and_summary_round_trip_without_new_native_fields():
    trace = AgentTrace("example", run_id="first")
    at = "2025-10-10T12:00:00Z"
    trace_id, span_id = "a" * 32, "b" * 16
    trace.add_event(AgentEvent("root", trace.run_id, "tool_call", "work", at, at, 1))
    trace.events[0].metadata["otel_links"] = [{"traceId": trace_id, "spanId": span_id}]
    links = otlp_resource_links(SCOPE, trace)
    assert links[0].kind == "related" and links[0].source == SpanRef(trace_id, span_id)
    native = SpanWindow(links[0].target, COORDINATOR, 10, 20)
    remote = SpanWindow(links[0].source, WORKER, 10, 30)
    missing = SpanLink(SCOPE, SpanRef("unseen", "span"), native.ref, "related")
    profile = build_resource_profile(
        SCOPE, spans=[native, remote], links=(*links, missing), samples=[]
    )
    assert [row["status"] for row in profile["links"]] == ["related", "missing_span"]
    assert "resource_profile" not in trace.report()
    with pytest.raises(ResourceProfileError, match="scopes differ"):
        attach_profile_summary(trace, profile)
    trace.metadata[resource_profile.SCOPE_KEY] = {"project": "project", "tenant": "tenant-1"}
    attach_profile_summary(trace, profile)
    restored = AgentTrace.from_dict(trace.to_dict()).report()["resource_profile"]
    assert restored["profile_sha256"] == profile["profile_sha256"]
    assert restored["coverage"]["links_missing_span"] == 1
    profile["coverage"]["scope_rejected"] = 9
    with pytest.raises(ResourceProfileError, match="profile hash differs"):
        attach_profile_summary(trace, profile)
