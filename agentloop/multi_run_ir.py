"""Declared control-flow obligations and observed coverage across native runs."""

from __future__ import annotations

import re
from collections import Counter, defaultdict, deque
from collections.abc import Mapping, Sequence
from dataclasses import asdict, dataclass, field
from typing import Any

from agentloop.execution_ir import build_execution_ir
from agentloop.experiment_types import fingerprint
from agentloop.tracer import AgentTrace

SCHEMA = "agentloop.multi_run_ir/v1"
_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}")
_HEX = re.compile(r"[0-9a-f]{64}")
_MAX_RUNS = 64
_MAX_SPANS = 16_384
_MAX_PER_TRACE = 2_048
_MAX_EDGES = 4_096
_MAX_PATH_ARCS = 32_768
_KINDS = {"sequence", "branch", "loop", "call", "return", "error", "cancel"}
_OUTCOMES = {"completed", "failed", "cancelled"}


class MultiRunIRError(ValueError):
    """A control-flow declaration or observation is incompatible."""


def _check(condition: bool, message: str) -> None:
    if not condition:
        raise MultiRunIRError(message)


def _opaque(value: Any, label: str) -> str:
    if not isinstance(value, str) or not _ID.fullmatch(value):
        raise MultiRunIRError(f"{label} must be an opaque identifier")
    return value


@dataclass(frozen=True)
class FlowScope:
    application: str
    source_revision: str
    model: str
    framework: str
    effect_scope: str

    def __post_init__(self) -> None:
        for key, value in asdict(self).items():
            _opaque(value, key)


@dataclass(frozen=True)
class FlowRun:
    trace: AgentTrace
    scope: FlowScope
    alignment: Mapping[str, str] = field(default_factory=dict)
    edge_path: tuple[str, ...] | None = None
    outcome: str = "unknown"


def _ids(values: Any, label: str, limit: int) -> list[str]:
    if not isinstance(values, (tuple, list)) or len(values) > limit:
        raise MultiRunIRError(f"{label} exceeds its supported size")
    return [_opaque(value, label) for value in values]


def _unique_ids(values: Any, label: str, limit: int) -> list[str]:
    ids = _ids(values, label, limit)
    _check(len(ids) == len(set(ids)), f"{label} contains duplicate IDs")
    return ids


def _acyclic(operations: list[str], edges: list[dict]) -> None:
    outgoing: dict[str, list[str]] = defaultdict(list)
    incoming = dict.fromkeys(operations, 0)
    for edge in edges:
        if edge["kind"] not in {"loop", "call"}:
            outgoing[edge["source"]].append(edge["target"])
            incoming[edge["target"]] += 1
    ready = deque(name for name, count in incoming.items() if count == 0)
    visited = 0
    while ready:
        name = ready.popleft()
        visited += 1
        for target in outgoing[name]:
            incoming[target] -= 1
            if incoming[target] == 0:
                ready.append(target)
    _check(
        visited == len(operations), "a control-flow cycle needs a declared loop or call boundary"
    )


def _path(row, edges, entry, observable, loops):
    _check(
        isinstance(row, dict) and row.keys() == {"id", "edges", "outcome"},
        "invalid declared path fields",
    )
    identity = _opaque(row["id"], "path ID")
    arcs = _ids(row["edges"], "path edges", _MAX_EDGES)
    outcome = row["outcome"]
    _check(
        bool(arcs) and isinstance(outcome, str) and outcome in _OUTCOMES,
        "declared path needs edges and a terminal outcome",
    )
    operation = entry
    observed = [entry] if entry in observable else []
    iteration_counts: Counter[str] = Counter()
    call_stack: list[str] = []
    for index, name in enumerate(arcs):
        edge = edges.get(name)
        if edge is None or edge["source"] != operation:
            raise MultiRunIRError("declared path has a missing or disjoint edge")
        kind, tag = edge["kind"], edge["tag"]
        if kind == "loop":
            iteration_counts[tag] += 1
        elif kind == "call":
            call_stack.append(tag)
        elif kind == "return":
            _check(
                bool(call_stack) and call_stack.pop() == tag,
                "a declared return does not match its active call",
            )
        elif kind in {"cancel", "error"}:
            _check(index == len(arcs) - 1, "failure and cancellation edges terminate a path")
        operation = edge["target"]
        if operation in observable:
            observed.append(operation)
    terminal = {"error": "failed", "cancel": "cancelled"}.get(edges[arcs[-1]]["kind"], "completed")
    _check(
        outcome == terminal and (outcome != "completed" or not call_stack),
        "path outcome or remaining call regions conflict with its edges",
    )
    for loop, bound in loops.items():
        count = iteration_counts[loop]
        _check(
            bound["minimum"] <= count and (bound["maximum"] is None or count <= bound["maximum"]),
            "declared path exceeds its loop iteration bounds",
        )
    return {
        "id": identity,
        "edges": arcs,
        "outcome": outcome,
        "observable_operations": observed,
        "loop_iterations": {loop: iteration_counts[loop] for loop in sorted(loops)},
    }


def _declaration(value: Mapping[str, Any]) -> dict[str, Any]:
    _check(
        isinstance(value, Mapping)
        and value.keys()
        == {"entry", "operations", "observable", "edges", "loops", "paths", "closed"},
        "control-flow declaration has unsupported or missing fields",
    )
    operations = sorted(_unique_ids(value["operations"], "operations", _MAX_PER_TRACE))
    known = set(operations)
    observable = set(_unique_ids(value["observable"], "observable operations", _MAX_PER_TRACE))
    entry = _opaque(value["entry"], "entry operation")
    _check(
        entry in known and observable <= known,
        "the entry and observable operations must be declared",
    )
    _check(type(value["closed"]) is bool, "the scope coverage declaration must be boolean")
    loops = value["loops"]
    _check(isinstance(loops, dict) and len(loops) <= 128, "invalid loop declarations")
    for name, bound in loops.items():
        _opaque(name, "loop ID")
        _check(
            isinstance(bound, dict) and bound.keys() == {"minimum", "maximum"},
            "loop bounds need a minimum and optional maximum",
        )
        low, high = bound["minimum"], bound["maximum"]
        _check(
            type(low) is int and low >= 0 and (high is None or (type(high) is int and high >= low)),
            "loop iteration bounds must be ordered nonnegative integers",
        )
    edges: dict[str, dict] = {}
    _check(
        isinstance(value["edges"], list) and 1 <= len(value["edges"]) <= _MAX_EDGES,
        "declared edges exceed the supported size",
    )
    for raw in value["edges"]:
        _check(
            isinstance(raw, dict) and raw.keys() == {"id", "source", "target", "kind", "tag"},
            "invalid declared control-flow edge",
        )
        identity, source, target = (_opaque(raw[key], key) for key in ("id", "source", "target"))
        kind = raw["kind"]
        _check(
            isinstance(kind, str)
            and kind in _KINDS
            and source in known
            and target in known
            and identity not in edges,
            "an edge has an unknown kind, endpoint, or duplicate identity",
        )
        tag = raw["tag"]
        if kind in {"branch", "loop", "call", "return"} or tag is not None:
            tag = _opaque(tag, "edge predicate or region")
        if kind == "loop":
            _check(tag in loops, "a loop edge needs a declared iteration region")
        edges[identity] = dict(raw)
    _acyclic(operations, list(edges.values()))

    raw_paths = value["paths"]
    _check(
        isinstance(raw_paths, list) and 1 <= len(raw_paths) <= 256, "provide 1 to 256 bounded paths"
    )
    paths = [_path(row, edges, entry, observable, loops) for row in raw_paths]
    _check(
        sum(len(row["edges"]) for row in paths) <= _MAX_PATH_ARCS,
        "declared paths exceed the total edge count limit",
    )
    _check(
        not value["closed"] or {arc for row in paths for arc in row["edges"]} == edges.keys(),
        "a closed declaration needs a path for every declared edge",
    )
    _check(
        len({row["id"] for row in paths}) == len(paths)
        and len({(tuple(row["edges"]), row["outcome"]) for row in paths}) == len(paths),
        "declared paths must have unique IDs and observed edge sequences",
    )
    return {
        "entry": entry,
        "operations": operations,
        "observable": sorted(observable),
        "edges": [edges[identity] for identity in sorted(edges)],
        "loops": {name: dict(loops[name]) for name in sorted(loops)},
        "paths": sorted(paths, key=lambda row: row["id"]),
        "closed": value["closed"],
    }


def _observe(
    run: FlowRun, paths: dict, signatures: dict, observed: Counter, supported: Counter
) -> dict:
    native = build_execution_ir(run.trace)
    known = {row["id"] for row in native["operations"]}
    _check(
        isinstance(run.alignment, Mapping) and run.alignment.keys() <= known,
        "alignment references a span that is absent from the trace",
    )
    _check(
        isinstance(run.outcome, str) and run.outcome in _OUTCOMES | {"unknown"},
        "invalid observed terminal outcome",
    )
    alignment = {}
    issues = set()
    for row in native["operations"]:
        source = row.get("source") or {}
        sha = source.get("content_sha256")
        source_hash = fingerprint(source) if isinstance(sha, str) and _HEX.fullmatch(sha) else None
        identity = run.alignment.get(row["id"])
        if row["id"] in run.alignment:
            identity, basis = _opaque(identity, "operation alignment"), "declared"
        else:
            identity = (
                "source-" + fingerprint([source_hash, row["kind"], row["name"]])
                if source_hash
                else None
            )
            basis = "inferred" if source_hash else "unknown"
            issues.add("operation_alignment_incomplete")
        if basis == "declared":
            signatures[identity].add(
                fingerprint(
                    {
                        "kind": row["kind"],
                        "source": source_hash,
                        "effects": {
                            key: row.get(key)
                            for key in (
                                "effect",
                                "reads",
                                "writes",
                                "authorization_scope",
                                "freshness_scope",
                            )
                        },
                    }
                )
            )
        alignment[row["id"]] = {
            "operation": identity,
            "basis": basis,
            "source_sha256": source_hash,
            "effect": {"value": row["effect"]["value"], "basis": row["effect"]["basis"]},
        }
    if native["unsupported"]:
        issues.add("unsupported_native_ir")
    dependencies = sorted(
        {
            (
                alignment[edge["source"]]["operation"] or "",
                alignment[edge["target"]]["operation"] or "",
                edge["kind"],
                edge["basis"],
            )
            for edge in native["edges"]
        }
    )
    path_id = None
    edges = (
        _ids(run.edge_path, "observed edge path", _MAX_EDGES) if run.edge_path is not None else None
    )
    if edges is None or run.outcome == "unknown":
        issues.add("path_or_outcome_unavailable")
    elif paths:
        match = paths.get((tuple(edges), run.outcome))
        if match is None:
            issues.add("path_outside_declaration")
        else:
            path_id = match["id"]
            observed[path_id] += 1
            if Counter(item["operation"] for item in alignment.values()) != Counter(
                match["observable_operations"]
            ):
                issues.add("observed_operations_conflict_with_path")
            if not issues:
                supported[path_id] += 1
    return {
        "run_id": _opaque(run.trace.run_id, "run ID"),
        "trace_sha256": fingerprint(run.trace.to_dict()),
        "outcome": {
            "value": run.outcome if run.outcome != "unknown" else None,
            "basis": "observed" if run.outcome != "unknown" else "unknown",
        },
        "path_id": path_id,
        "edges": {"value": edges, "basis": "observed" if edges is not None else "unknown"},
        "alignment": alignment,
        "dependencies": dependencies,
        "issues": sorted(issues),
    }


def build_multi_run_ir(
    runs: Sequence[FlowRun], *, declaration: Mapping[str, Any] | None = None
) -> dict[str, Any]:
    """Align a bounded compatible cohort without filling unobserved paths."""
    _check(
        isinstance(runs, Sequence)
        and 1 <= len(runs) <= _MAX_RUNS
        and all(isinstance(run, FlowRun) and isinstance(run.trace, AgentTrace) for run in runs),
        "provide a bounded cohort of native flow runs",
    )
    scope = runs[0].scope
    _check(
        isinstance(scope, FlowScope) and all(run.scope == scope for run in runs),
        "flow runs mix application, revision, model, framework, or effect scope",
    )
    counts = [len(run.trace.events) for run in runs]
    _check(
        max(counts) <= _MAX_PER_TRACE and sum(counts) <= _MAX_SPANS,
        "flow cohort exceeds the native span limit",
    )
    _unique_ids([run.trace.run_id for run in runs], "run IDs", _MAX_RUNS)
    declared = _declaration(declaration) if declaration is not None else None
    paths = (
        {(tuple(row["edges"]), row["outcome"]): row for row in declared["paths"]}
        if declared
        else {}
    )
    signatures: dict[str, set[str]] = defaultdict(set)
    observed: Counter[str] = Counter()
    supported: Counter[str] = Counter()
    records = [
        _observe(run, paths, signatures, observed, supported)
        for run in sorted(runs, key=lambda item: item.trace.run_id)
    ]
    dependency_shapes: dict[str, set[str]] = defaultdict(set)
    observed_paths: Counter[tuple[tuple[str, ...], str]] = Counter()
    for record in records:
        if record["edges"]["value"] is not None and record["outcome"]["value"] is not None:
            observed_paths[(tuple(record["edges"]["value"]), record["outcome"]["value"])] += 1
        if record["path_id"] is not None and not record["issues"]:
            dependency_shapes[record["path_id"]].add(
                fingerprint([edge for edge in record["dependencies"] if edge[-1] != "inferred"])
            )
    body = {
        "schema": SCHEMA,
        "scope": asdict(scope),
        "declaration": declared,
        "runs": records,
        "ambiguous_operations": sorted(
            name for name, values in signatures.items() if len(values) > 1
        ),
        "contradictory_paths": sorted(
            name for name, values in dependency_shapes.items() if len(values) > 1
        ),
        "observed_paths": [
            {"edges": list(edges), "outcome": outcome, "runs": count}
            for (edges, outcome), count in sorted(observed_paths.items())
        ],
        "coverage": {
            row["id"]: {
                "observed_runs": observed[row["id"]],
                "supported_runs": supported[row["id"]],
            }
            for row in declared["paths"]
        }
        if declared
        else {},
    }
    return {**body, "sha256": fingerprint(body)}


def flow_obligations(
    document: Mapping[str, Any], trace: AgentTrace, span_id: str
) -> dict[str, Any]:
    """Bind path obligations to the source trace span of a proposed change."""
    if not isinstance(document, Mapping) or document.get("schema") != SCHEMA:
        raise MultiRunIRError("unsupported multi-run IR schema")
    _check(
        document.keys()
        == {
            "schema",
            "sha256",
            "scope",
            "declaration",
            "runs",
            "ambiguous_operations",
            "contradictory_paths",
            "observed_paths",
            "coverage",
        },
        "multi-run IR has missing or unsupported fields",
    )
    _check(
        isinstance(trace, AgentTrace)
        and isinstance(document.get("runs"), list)
        and len(document["runs"]) <= _MAX_RUNS
        and isinstance(document.get("coverage"), dict),
        "multi-run evidence requires a bounded artifact and a native target trace",
    )
    digest = fingerprint({key: value for key, value in document.items() if key != "sha256"})
    _check(document.get("sha256") == digest, "multi-run IR changed after capture")
    record = next((run for run in document["runs"] if run["run_id"] == trace.run_id), None)
    _check(
        record is not None and record["trace_sha256"] == fingerprint(trace.to_dict()),
        "the target trace does not match the multi-run evidence",
    )
    item = record["alignment"].get(span_id) if record else None
    _check(item is not None, "the target span is absent from the multi-run evidence")
    identity = item["operation"] if item else None
    declaration = document["declaration"]
    affected = (
        [path for path in declaration["paths"] if identity in path["observable_operations"]]
        if declaration
        else []
    )
    paths = [path["id"] for path in affected]
    reasons = []
    if not declaration or not declaration["closed"]:
        reasons.append("the affected control-flow scope needs a closed host declaration")
    if not item or item["basis"] != "declared" or identity in document["ambiguous_operations"]:
        reasons.append("the target operation needs unambiguous declared alignment")
    if record and record["issues"]:
        reasons.append("the target run has incomplete or conflicting control-flow evidence")
    if record and record["outcome"]["value"] != "completed":
        reasons.append("the target trace needs a completed execution")
    if not paths:
        reasons.append("no declared path contains the target operation")
    if any(not document["coverage"][path]["supported_runs"] for path in paths):
        reasons.append("an affected path has no supported observation")
    if any(run["path_id"] in paths and run["issues"] for run in document["runs"]):
        reasons.append("an affected path also has conflicting or incomplete observations")
    if declaration and any(
        count and declaration["loops"][loop]["maximum"] is None
        for path in affected
        for loop, count in path["loop_iterations"].items()
    ):
        reasons.append("an affected path includes an unbounded loop region")
    if set(paths).intersection(document["contradictory_paths"]):
        reasons.append("observed dependencies disagree on an affected path")
    if any(
        "path_outside_declaration" in run["issues"]
        or "observed_operations_conflict_with_path" in run["issues"]
        for run in document["runs"]
    ):
        reasons.append("observations conflict with the declared flow")
    return {
        "ir_sha256": digest,
        "operation": identity,
        "paths": paths,
        "eligible": not reasons,
        "reasons": reasons,
        "obligation": "Preserve the declared path effects and terminal outcomes.",
    }
