"""Correlate bounded, project-scoped measurements without inventing attribution."""

from __future__ import annotations

import math
import re
import time
from collections import Counter, defaultdict
from collections.abc import Mapping, Sequence
from dataclasses import asdict, dataclass
from graphlib import CycleError, TopologicalSorter
from threading import Event, Lock
from types import MappingProxyType
from typing import Any, Literal

from agentloop.experiment_types import canonical, fingerprint
from agentloop.otel import to_span_id, to_trace_id
from agentloop.system_telemetry import sample_process
from agentloop.tracer import AgentTrace

SCHEMA = "agentloop.resource_profile/v1"
SAMPLE_SCHEMA = "agentloop.resource_sample/v1"
PROFILE_KEY = "agentloop.resource_profile"
SCOPE_KEY = "agentloop.profile_scope"
_IDENTIFIER = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}")
_TRACE_ID = re.compile(r"[0-9a-f]{32}")
_SPAN_ID = re.compile(r"[0-9a-f]{16}")
_MAX_CLOCK_NS = 2**63 - 1
_METRICS = {
    "cpu_user": ("process", "ms", "cumulative"),
    "cpu_system": ("process", "ms", "cumulative"),
    "rss": ("process", "bytes", "instantaneous"),
    "peak_rss": ("process", "bytes", "process_lifetime_peak"),
    "io_read": ("process", "bytes", "cumulative"),
    "io_write": ("process", "bytes", "cumulative"),
    "gpu_memory": ("device", "bytes", "device_snapshot"),
    "gpu_utilization": ("device", "percent", "device_driver_window"),
    "queue_wait": ("span", "ms", "elapsed"),
    "request_latency": ("span", "ms", "elapsed"),
    "time_to_first_token": ("span", "ms", "elapsed"),
    "concurrency": ("pool", "count", "instantaneous"),
}
Level = Literal["process", "device", "span", "pool"]


class ResourceProfileError(ValueError):
    """The resource profile inputs cannot be safely correlated."""


def _check(condition: bool, message: str) -> None:
    if not condition:
        raise ResourceProfileError(message)


def _identifier(value: Any) -> bool:
    return isinstance(value, str) and bool(_IDENTIFIER.fullmatch(value))


def _ns(value: Any) -> bool:
    return type(value) is int and 0 <= value <= _MAX_CLOCK_NS


@dataclass(frozen=True)
class ProfileScope:
    project: str
    tenant: str

    def __post_init__(self) -> None:
        _check(_identifier(self.project) and _identifier(self.tenant), "invalid profile scope")


@dataclass(frozen=True)
class Worker:
    scope: ProfileScope
    host: str
    instance: str
    clock: str

    def __post_init__(self) -> None:
        _check(
            isinstance(self.scope, ProfileScope)
            and all(_identifier(label) for label in (self.host, self.instance, self.clock)),
            "worker needs bounded host, process instance and clock identities",
        )


@dataclass(frozen=True, order=True)
class SpanRef:
    trace: str
    span: str

    def __post_init__(self) -> None:
        _check(_identifier(self.trace) and _identifier(self.span), "invalid trace/span reference")


@dataclass(frozen=True)
class SpanWindow:
    ref: SpanRef
    worker: Worker
    start_ns: int
    end_ns: int

    def __post_init__(self) -> None:
        _check(_ns(self.start_ns) and _ns(self.end_ns) and self.start_ns <= self.end_ns,
               "span window needs an ordered monotonic interval")  # fmt: skip


@dataclass(frozen=True)
class SpanLink:
    scope: ProfileScope
    source: SpanRef
    target: SpanRef
    kind: Literal["related", "handoff", "queue"]

    def __post_init__(self) -> None:
        _check(self.kind in ("related", "handoff", "queue"), "unknown span link kind")
        _check(self.source != self.target, "span link cannot refer to itself")


@dataclass(frozen=True)
class ClockAnchor:
    worker: Worker
    monotonic_ns: int
    epoch_ns: int
    uncertainty_ns: int
    valid_ns: int
    drift_ppm: int = 0

    def __post_init__(self) -> None:
        _check(
            all(_ns(value) for value in (
                self.monotonic_ns, self.epoch_ns, self.uncertainty_ns, self.valid_ns
            ))
            and type(self.drift_ppm) is int
            and 0 <= self.drift_ppm <= 100_000,
            "invalid clock alignment or uncertainty",
        )  # fmt: skip

    def interval(self, timestamp: int) -> tuple[int, int] | None:
        offset = timestamp - self.monotonic_ns
        if abs(offset) > self.valid_ns:
            return None
        center = self.epoch_ns + offset
        padding = self.uncertainty_ns + (abs(offset) * self.drift_ppm + 999_999) // 1_000_000
        return center - padding, center + padding


@dataclass(frozen=True)
class ResourceSample:
    worker: Worker
    sequence: int
    monotonic_ns: int
    level: Level
    resource: str
    values: Mapping[str, int | float | None]
    unavailable: Mapping[str, str]
    span: SpanRef | None = None

    def __post_init__(self) -> None:
        _check(
            isinstance(self.worker, Worker)
            and _ns(self.sequence)
            and _ns(self.monotonic_ns)
            and _identifier(self.resource),
            "sample requires a bounded identity, sequence and monotonic timestamp",
        )
        _check(
            self.level in ("process", "device", "span", "pool")
            and (isinstance(self.span, SpanRef) if self.level == "span" else self.span is None),
            "only directly observed span measurements can name a span",
        )
        _check(
            isinstance(self.values, Mapping)
            and isinstance(self.unavailable, Mapping)
            and 0 < len(self.values) <= len(_METRICS)
            and len(self.unavailable) <= len(self.values)
            and self.unavailable.keys()
            == {key for key, value in self.values.items() if value is None},
            "unavailable values need explicit reasons",
        )
        for key, value in self.values.items():
            spec = _METRICS.get(key)
            _check(spec is not None and spec[0] == self.level, "metric belongs to another level")
            if value is None:
                _check(_identifier(self.unavailable[key]), "invalid unavailable reason")
            else:
                _check(
                    type(value) in (int, float)
                    and 0 <= value <= _MAX_CLOCK_NS
                    and math.isfinite(value),
                    "metric value needs a finite nonnegative observation",
                )
                if key == "gpu_utilization":
                    _check(value <= 100, "utilization must be a percent from 0 to 100")
                if key in {"rss", "peak_rss", "io_read", "io_write", "gpu_memory", "concurrency"}:
                    _check(type(value) is int, "byte and concurrency counts must be integers")
        object.__setattr__(self, "values", MappingProxyType(dict(self.values)))
        object.__setattr__(self, "unavailable", MappingProxyType(dict(self.unavailable)))

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema": SAMPLE_SCHEMA,
            "worker": asdict(self.worker),
            "sequence": self.sequence,
            "monotonic_ns": self.monotonic_ns,
            "level": self.level,
            "resource": self.resource,
            "values": dict(self.values),
            "unavailable": dict(self.unavailable),
            "span": asdict(self.span) if self.span is not None else None,
        }

    @classmethod
    def from_dict(cls, payload: Mapping[str, Any]) -> ResourceSample:
        _check(
            isinstance(payload, Mapping)
            and payload.get("schema") == SAMPLE_SCHEMA
            and payload.keys() == {
                "schema", "worker", "sequence", "monotonic_ns", "level", "resource",
                "values", "unavailable", "span",
            },
            "invalid resource sample version or fields",
        )  # fmt: skip
        try:
            worker = payload["worker"]
            scope = ProfileScope(**worker["scope"])
            binding = Worker(**{**worker, "scope": scope})
            span = SpanRef(**payload["span"]) if payload["span"] is not None else None
            fields = {key: value for key, value in payload.items() if key != "schema"}
            return cls(**{**fields, "worker": binding, "span": span})
        except (AttributeError, KeyError, TypeError) as exc:
            raise ResourceProfileError("invalid worker or resource sample fields") from exc


@dataclass(frozen=True)
class ProfileLimits:
    max_samples: int = 2_048
    max_spans: int = 2_048
    max_links: int = 2_048
    max_workers: int = 64
    max_payload_bytes: int = 4_000_000
    retention_ns: int = 300_000_000_000
    min_sample_interval_ns: int = 20_000_000

    def __post_init__(self) -> None:
        _check(
            all(type(value) is int and 0 < value <= 8_192 for value in
                (self.max_samples, self.max_spans, self.max_links))
            and type(self.max_workers) is int and 0 < self.max_workers <= 256
            and type(self.max_payload_bytes) is int and 0 < self.max_payload_bytes <= 16_000_000
            and _ns(self.retention_ns) and _ns(self.min_sample_interval_ns),
            "resource profile limits are out of bounds",
        )  # fmt: skip


class ProcessSampler:
    """Opt-in, rate-limited observations of the current process."""

    def __init__(self, worker: Worker, *, limits: ProfileLimits = ProfileLimits()) -> None:
        self.worker = worker
        self.limits = limits
        self.sequence = 0
        self._last: int | None = None
        self._lock = Lock()

    def sample(self, *, cancel: Event | None = None) -> ResourceSample | None:
        with self._lock:
            return self._sample(cancel)

    def _sample(self, cancel: Event | None) -> ResourceSample | None:
        now = time.monotonic_ns()
        if self.sequence >= self.limits.max_samples or (cancel is not None and cancel.is_set()):
            return None
        if self._last is not None and now - self._last < self.limits.min_sample_interval_ns:
            return None
        raw = sample_process()
        stamp = raw["monotonic_ns"]
        self._last = stamp
        io, missing = raw["io"] or {}, raw["unavailable"]
        values = {
            "cpu_user": raw["cpu_user_s"] * 1_000,
            "cpu_system": raw["cpu_system_s"] * 1_000,
            "rss": raw["rss_bytes"],
            "peak_rss": raw["peak_rss_bytes"],
            "io_read": io.get("read_bytes"),
            "io_write": io.get("write_bytes"),
        }
        unavailable = {
            name: missing.get("io" if name.startswith("io_") else name,
                              missing.get("memory", "unavailable"))
            for name, value in values.items()
            if value is None
        }  # fmt: skip
        sample = ResourceSample(
            self.worker, self.sequence, stamp, "process", self.worker.instance, values, unavailable
        )
        self.sequence += 1
        return sample


def local_clock_anchor(
    worker: Worker, *, wall_uncertainty_ns: int, valid_ns: int, drift_ppm: int = 0
) -> ClockAnchor:
    """Bracket a local wall-clock read plus the host's external clock error bound."""
    _check(_ns(wall_uncertainty_ns), "clock error needs a known nanosecond bound")
    beginning = time.monotonic_ns()
    epoch = time.time_ns()
    end = time.monotonic_ns()
    return ClockAnchor(
        worker, (beginning + end) // 2, epoch,
        wall_uncertainty_ns + (end - beginning + 1) // 2, valid_ns, drift_ppm,
    )  # fmt: skip


def _anchor_interval(anchors, worker, timestamp):
    anchor = anchors.get(worker)
    return anchor.interval(timestamp) if anchor is not None else None


def _link_row(link, windows, anchors):
    source, target = windows.get(link.source), windows.get(link.target)
    result = {**asdict(link), "status": "related", "wait_ns": None, "handoff_gap_ns": None}
    if source is None or target is None:
        return {**result, "status": "missing_span"}
    if link.kind == "related":
        return result
    if source.worker == target.worker:
        elapsed = target.start_ns - source.end_ns
        lower, upper = elapsed, elapsed
    else:
        start = _anchor_interval(anchors, source.worker, source.end_ns)
        end = _anchor_interval(anchors, target.worker, target.start_ns)
        if start is None or end is None:
            return {**result, "status": "clock_unknown"}
        lower, upper = end[0] - start[1], end[1] - start[0]
    if upper < 0:
        return {**result, "status": "clock_conflict"}
    result["status"] = "ordered" if lower >= 0 else "uncertain_order"
    result["handoff_gap_ns"] = [max(0, lower), upper]
    if link.kind == "queue":
        result["wait_ns"] = result["handoff_gap_ns"]
    return result


def _critical_chain(windows, links, *, truncated):
    gaps: dict[SpanRef, dict[SpanRef, tuple[int, int]]] = defaultdict(dict)
    partial = truncated
    for link in links:
        if link["kind"] == "related":
            continue
        gap = link["handoff_gap_ns"]
        if gap is None:
            partial = True
            continue
        target = SpanRef(**link["target"])
        source = SpanRef(**link["source"])
        gaps[target][source] = (gap[0], gap[1])
    sorter = TopologicalSorter({node: gaps.get(node, {}) for node in windows})
    try:
        order = list(sorter.static_order())
    except CycleError:
        return {"status": "conflicting_links", "lower_ns": None, "upper_ns": None}
    if not order:
        return {"status": "no_spans", "lower_ns": None, "upper_ns": None}
    lower: dict[SpanRef, int] = {}
    upper: dict[SpanRef, int] = {}
    for node in order:
        span = windows[node]
        duration = span.end_ns - span.start_ns
        upstream = gaps.get(node, {})
        lower[node] = duration + max(
            (lower[ref] + gap[0] for ref, gap in upstream.items()), default=0
        )
        upper[node] = duration + max(
            (upper[ref] + gap[1] for ref, gap in upstream.items()), default=0
        )
    return {
        "status": "partial" if partial else "observed_links",
        "basis": "linked spans and bounded handoff gaps",
        "lower_ns": max(lower.values()),
        "upper_ns": None if partial else max(upper.values()),
    }


def _admit(worker, scope, workers, limits, counts) -> bool:
    if worker.scope != scope:
        counts["scope_rejected"] += 1
        return False
    if worker not in workers and len(workers) >= limits.max_workers:
        counts["worker_limit"] += 1
        return False
    workers.add(worker)
    return True


def _sample_rows(samples, scope, windows, anchors, as_of, limits, counts, workers, foreign):
    found: dict[tuple, ResourceSample] = {}
    rejected: set[tuple] = set()
    previous: dict[tuple, tuple[int, int]] = {}
    sequence: dict[tuple, set[int]] = defaultdict(set)
    for sample in samples[: limits.max_samples]:
        if sample.span in foreign:
            counts["scope_rejected"] += 1
            continue
        if not _admit(sample.worker, scope, workers, limits, counts):
            continue
        stream = (sample.worker, sample.level, sample.resource)
        key = (*stream, sample.sequence)
        if key in rejected:
            counts["conflicting_delivery"] += 1
            continue
        if key in found:
            if found[key] == sample:
                counts["duplicate_delivery"] += 1
            else:
                rejected.add(key)
                del found[key]
                counts["conflicting_delivery"] += 1
            continue
        latest = previous.get(stream)
        if latest is not None and (sample.sequence < latest[0] or sample.monotonic_ns < latest[1]):
            counts["out_of_order_delivery"] += 1
        previous[stream] = (
            max(sample.sequence, latest[0]) if latest is not None else sample.sequence,
            max(sample.monotonic_ns, latest[1]) if latest is not None else sample.monotonic_ns,
        )
        sequence[stream].add(sample.sequence)
        found[key] = sample
    counts["sample_limit"] += max(0, len(samples) - limits.max_samples)
    counts["sequence_gaps"] = sum(max(ids) - min(ids) + 1 - len(ids) for ids in sequence.values())
    rows = []
    for sample in found.values():
        epoch = _anchor_interval(anchors, sample.worker, sample.monotonic_ns)
        status = "aggregate" if sample.level != "span" else "attributed"
        span = windows.get(sample.span)
        if sample.span is not None and (
            span is None
            or span.worker != sample.worker
            or not span.start_ns <= sample.monotonic_ns <= span.end_ns
        ):
            status = "unresolved_span"
        if epoch is not None and as_of is not None and epoch[1] < as_of - limits.retention_ns:
            counts["stale_samples"] += 1
            continue
        if epoch is None:
            counts["clock_unknown"] += 1
        counts[status] += 1
        rows.append(
            {
                **sample.to_dict(),
                "epoch_interval_ns": list(epoch) if epoch is not None else None,
                "correlation": status,
            }
        )
    return rows


def build_resource_profile(
    scope: ProfileScope,
    *,
    samples: Sequence[ResourceSample],
    spans: Sequence[SpanWindow],
    links: Sequence[SpanLink] = (),
    anchors: Sequence[ClockAnchor] = (),
    as_of_epoch_ns: int | None = None,
    limits: ProfileLimits = ProfileLimits(),
) -> dict[str, Any]:
    """Assemble an offline timeline with explicit uncertainty and bounded coverage."""
    _check(as_of_epoch_ns is None or _ns(as_of_epoch_ns), "invalid profile cutoff")
    counts: Counter[str] = Counter()
    workers: set[Worker] = set()
    by_worker: dict[Worker, ClockAnchor] = {}
    for anchor in anchors[: limits.max_workers]:
        if not _admit(anchor.worker, scope, workers, limits, counts):
            continue
        known = by_worker.setdefault(anchor.worker, anchor)
        _check(known == anchor, "conflicting clock anchors for one worker")
    counts["anchor_limit"] = max(0, len(anchors) - limits.max_workers)
    windows: dict[SpanRef, SpanWindow] = {}
    foreign = set()
    for span in spans[: limits.max_spans]:
        if span.worker.scope != scope:
            foreign.add(span.ref)
        if not _admit(span.worker, scope, workers, limits, counts):
            continue
        known_span = windows.setdefault(span.ref, span)
        _check(known_span == span, "conflicting windows for one trace/span reference")
    counts["span_limit"] = max(0, len(spans) - limits.max_spans)
    profile_rows = _sample_rows(samples, scope, windows, by_worker, as_of_epoch_ns, limits, counts,
                                workers, foreign)  # fmt: skip
    timeline_links = []
    for link in dict.fromkeys(links[: limits.max_links]):
        if link.scope != scope or link.source in foreign or link.target in foreign:
            counts["scope_rejected"] += 1
            continue
        item = _link_row(link, windows, by_worker)
        counts["links_" + item["status"]] += 1
        timeline_links.append(item)
    counts["link_limit"] = max(0, len(links) - limits.max_links)
    body = {
        "schema": SCHEMA,
        "scope": asdict(scope),
        "as_of_epoch_ns": as_of_epoch_ns,
        "limits": asdict(limits),
        "metrics": {
            name: {"level": level, "unit": unit, "semantics": semantics}
            for name, (level, unit, semantics) in _METRICS.items()
        },
        "spans": [asdict(window) for window in windows.values()],
        "anchors": [asdict(anchor) for anchor in by_worker.values()],
        "samples": profile_rows,
        "links": timeline_links,
        "linked_critical_path": _critical_chain(
            windows,
            timeline_links,
            truncated=bool(counts["span_limit"] or counts["link_limit"] or counts["worker_limit"]),
        ),  # fmt: skip
        "coverage": dict(counts),
        "provider_gpu": "unknown",
    }
    _check(len(canonical(body).encode("utf-8")) <= limits.max_payload_bytes,
           "profile exceeds its payload limit; reduce the capture window")  # fmt: skip
    return {**body, "profile_sha256": fingerprint(body)}


def attach_profile_summary(trace: AgentTrace, profile: Mapping[str, Any]) -> None:
    """Attach the trace's scoped profile receipt, keeping the full timeline separate."""
    _check(profile.get("schema") == SCHEMA, "unsupported resource profile schema")
    scope = profile.get("scope")
    _check(
        isinstance(scope, Mapping) and trace.metadata.get(SCOPE_KEY) == scope,
        "trace and resource profile scopes differ",
    )
    _check(
        profile.get("profile_sha256")
        == fingerprint({key: value for key, value in profile.items() if key != "profile_sha256"}),
        "profile hash differs",
    )
    trace_names = {trace.run_id, to_trace_id(trace.run_id)}
    _check(
        any(row["ref"]["trace"] in trace_names for row in profile["spans"]),
        "resource profile does not include this trace",
    )
    trace.metadata[PROFILE_KEY] = {
        "schema": SCHEMA,
        "profile_sha256": profile["profile_sha256"],
        "coverage": dict(profile["coverage"]),
        "linked_critical_path": dict(profile["linked_critical_path"]),
    }


def otlp_resource_links(scope: ProfileScope, trace: AgentTrace) -> tuple[SpanLink, ...]:
    """Reuse imported OTel IDs and links as correlation hints, with no causal inference."""
    links = []
    count = 0
    _check(len(trace.events) <= 8_192, "OTLP trace exceeds the span limit")
    for event in trace.events:
        named_trace, named_span = (
            event.metadata.get("otel_trace_id"),
            event.metadata.get("otel_span_id"),
        )
        trace_id = (
            named_trace
            if isinstance(named_trace, str) and _TRACE_ID.fullmatch(named_trace)
            else to_trace_id(trace.run_id)
        )
        span_id = (
            named_span
            if isinstance(named_span, str) and _SPAN_ID.fullmatch(named_span)
            else to_span_id(event.event_id)
        )
        current = SpanRef(trace_id, span_id)
        raw = event.metadata.get("otel_links", [])
        if not isinstance(raw, list):
            continue
        count += len(raw)
        _check(count <= 8_192, "OTLP trace exceeds the resource-link limit")
        for link in raw:
            if not isinstance(link, dict):
                continue
            remote_trace, remote_span = link.get("traceId"), link.get("spanId")
            if (
                isinstance(remote_trace, str)
                and _TRACE_ID.fullmatch(remote_trace)
                and isinstance(remote_span, str)
                and _SPAN_ID.fullmatch(remote_span)
            ):
                remote = SpanRef(remote_trace, remote_span)
                if remote != current:
                    links.append(SpanLink(scope, remote, current, "related"))
    return tuple(links)
