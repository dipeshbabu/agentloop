"""Project-local structural features for a decision made before an intervention."""

from __future__ import annotations

import json
import math
from collections import Counter
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

from agentloop.cross_run import CrossRunError, _declarations
from agentloop.execution_ir import EFFECTS, build_execution_ir
from agentloop.operations import operation_kind
from agentloop.tokens import token_status
from agentloop.transformations import SCHEMA as RECEIPT_SCHEMA
from agentloop.transformations import _canonical, _sha, default_registry

if TYPE_CHECKING:
    from agentloop.optimization_session import Session

SCHEMA = "agentloop.workload_context/v1"
TASK_ROLES = frozenset({"coding", "retrieval", "tool_workflow", "extraction", "math", "other"})
MAX_ACTIONS = 64  # The existing search's intervention limit.
_MAX_COUNT_BUCKET = 1024
_MAX_MEASUREMENT_BUCKET = 1 << 20


class WorkloadContextError(ValueError):
    """The context, project binding or baseline source is invalid."""


class ProjectScope:
    """An in-memory handle the trusted host creates and shares within one project."""

    __slots__ = ()


@dataclass(frozen=True, slots=True)
class ContextVersions:
    """Host-supplied compatibility values, kept out of serialized features.

    Use explicit ``not_applicable`` for a known non-model workload. Missing
    fields prevent matching or offering a choice to a learned selector.
    """

    source: str | None = field(default=None, repr=False)
    model: str | None = field(default=None, repr=False)
    framework: str | None = field(default=None, repr=False)

    def __post_init__(self) -> None:
        for value in (self.source, self.model, self.framework):
            if value is not None and (
                not isinstance(value, str)
                or not 0 < len(value) <= 128
                or not value.isprintable()
                or not value.strip()
            ):
                raise WorkloadContextError("version references must be short printable text")

    @property
    def complete(self) -> bool:
        return all(value is not None for value in (self.source, self.model, self.framework))


@dataclass(frozen=True, slots=True, eq=False)
class WorkloadContext:
    """Immutable snapshot. Only the bound project can read or compare its features."""

    _scope: ProjectScope = field(repr=False)
    _versions: ContextVersions = field(repr=False)
    _features_json: str = field(repr=False)

    def _check_scope(self, scope: ProjectScope) -> None:
        if scope is not self._scope:
            raise WorkloadContextError("context is bound to a different project scope")

    def features(self, scope: ProjectScope) -> dict[str, Any]:
        """Return a fresh portable view without project identifiers or version values."""
        self._check_scope(scope)
        return json.loads(self._features_json)

    def compatible_with(self, other: WorkloadContext, *, scope: ProjectScope) -> bool:
        """Match same-project cohorts only when versions and task roles are known."""
        own = self.features(scope)
        peer = other.features(scope)
        return (
            self._versions.complete
            and self._versions == other._versions
            and own["task_role"] is not None
            and own["task_role"] == peer["task_role"]
        )

    def eligible_indices(
        self, scope: ProjectScope, *, versions: ContextVersions
    ) -> tuple[int, ...]:
        """Return indices in the host's original action list for candidate ordering.

        The host still owns authorization and applicability checks at execution.
        """
        features = self.features(scope)
        if not self._versions.complete or versions != self._versions:
            return ()
        return tuple(row["index"] for row in features["actions"] if row["status"] == "eligible")


def _bucket(value: int, *, cap: int = _MAX_COUNT_BUCKET) -> int:
    """Keep zero distinct and quantize positive quantities to a capped power of two."""
    return 0 if value <= 0 else 1 << min(value.bit_length() - 1, cap.bit_length() - 1)


def _elapsed_bucket(trace: Any) -> int | float | None:
    value = getattr(trace, "elapsed_ms", None)
    if (
        isinstance(value, bool)
        or not isinstance(value, (int, float))
        or value < 0
        or (isinstance(value, float) and not math.isfinite(value))
    ):
        return None
    if 0 < value < 1:
        return 0.5
    return _bucket(int(value), cap=_MAX_MEASUREMENT_BUCKET)


def _features(trace: Any, roles: Mapping[str, Any] | None) -> tuple[dict[str, Any], str | None]:
    try:
        declarations = _declarations(roles) if roles is not None else {}
    except (CrossRunError, TypeError):
        raise WorkloadContextError("invalid cross-run role declarations") from None
    ir = build_execution_ir(trace)
    operations = ir["operations"]
    kinds = Counter(op["kind"] for op in operations)
    edges = Counter(edge["kind"] for edge in ir["edges"])
    effects = Counter(
        op["effect"]["value"]
        if op["effect"]["basis"] == "declared" and op["effect"]["value"] in EFFECTS
        else "unknown"
        for op in operations
    )
    role_counts = Counter(
        declarations[op["name"]]["role"] for op in operations if op["name"] in declarations
    )
    required_roles = sorted({item["role"] for item in declarations.values() if item["required"]})
    missing_evidence = None
    if ir["unsupported"]:
        missing_evidence = "unsupported_baseline"
    elif not operations:
        missing_evidence = "empty_baseline"
    elif required_roles:
        succeeded = {op["name"] for op in operations if op["status"].get("value") == "ok"}
        if any(item["required"] and name not in succeeded for name, item in declarations.items()):
            missing_evidence = "missing_required_operation"
    model_events = [event for event in trace.events if operation_kind(event) == "model"]
    status = token_status(model_events)
    input_counts = [event.input_tokens for event in model_events]
    input_tokens = (
        _bucket(sum(input_counts), cap=_MAX_MEASUREMENT_BUCKET)
        if status == "exact" and all(type(value) is int and value >= 0 for value in input_counts)
        else None
    )
    result = {
        "structure": {
            "basis": "execution_ir",
            "operation_bucket": _bucket(len(operations)),
            "operation_kind_buckets": {name: _bucket(count) for name, count in kinds.items()},
            "edge_kind_buckets": {name: _bucket(count) for name, count in edges.items()},
            "effect_buckets": {name: _bucket(count) for name, count in effects.items()},
            "unsupported": bool(ir["unsupported"]),
        },
        "roles": None
        if roles is None
        else {
            "basis": "declared",
            "operation_buckets": {name: _bucket(count) for name, count in role_counts.items()},
            "required": required_roles,
        },
        "measurements": {
            "basis": "baseline_trace",
            "timed_operation_bucket": _bucket(
                sum(op["timing"]["basis"] == "observed" for op in operations)
            ),
            "elapsed_ms_bucket": _elapsed_bucket(trace),
            "token_status": status,
            "input_tokens_bucket": input_tokens,
        },
    }
    return result, missing_evidence


def _action(
    index: int, candidate: Mapping[str, Any], passes: Mapping[str, str], missing: str | None
) -> dict[str, Any]:
    status = "unsupported_receipt"
    pass_id = version = None
    spec = candidate.get("pass")
    if (
        candidate.get("schema") == RECEIPT_SCHEMA
        and isinstance(spec, Mapping)
        and candidate.get("dry_run") is True
    ):
        name = spec.get("id")
        if not isinstance(name, str) or name not in passes:
            status = "unknown_pass"
        else:
            pass_id, version = name, passes[name]
            status = "stale_pass_version"
            if spec.get("version") == version:
                status = _eligibility(candidate, missing)
    return {"index": index, "pass_id": pass_id, "pass_version": version, "status": status}


def _eligibility(candidate: Mapping[str, Any], missing: str | None) -> str:
    # Check the existing receipt's integrity in memory; none of these fields are exported.
    kept = {
        key: value
        for key, value in candidate.items()
        if key not in {"receipt_sha256", "_after", "_session_name", "_session_sha256"}
    }
    try:
        if _sha(_canonical(kept)) != candidate.get("receipt_sha256"):
            return "invalid_receipt"
    except (TypeError, ValueError):
        return "invalid_receipt"
    if candidate.get("status") == "abstained":
        return "pass_abstained"
    evidence = candidate.get("evidence")
    if (
        candidate.get("status") != "proposed"
        or not isinstance(evidence, Mapping)
        or not evidence
        or not candidate.get("changes")
    ):
        return "missing_candidate_evidence"
    if evidence.get("mode") == "shadow":
        return "shadow_only"
    return missing or "eligible"


def freeze_workload_context(
    trace: Any,
    *,
    scope: ProjectScope,
    versions: ContextVersions,
    source_phase: str,
    task_role: str | None = None,
    roles: Mapping[str, Any] | None = None,
    candidates: Sequence[Mapping[str, Any]] = (),
) -> WorkloadContext:
    """Freeze coarse features and dry-run eligibility from an existing baseline.

    Call before selecting or running an intervention. The host declares the
    baseline phase and the project scope, and supplies existing dry-run receipts.
    A receipt is a consistency check, not host authorization to run a change.
    """
    if not isinstance(scope, ProjectScope) or not isinstance(versions, ContextVersions):
        raise WorkloadContextError("a project scope and context versions are required")
    if source_phase != "baseline":
        raise WorkloadContextError("context features require a pre-decision baseline trace")
    if task_role is not None and (not isinstance(task_role, str) or task_role not in TASK_ROLES):
        raise WorkloadContextError("task role must be a supported coarse workload category")
    if (
        not isinstance(candidates, Sequence)
        or len(candidates) > MAX_ACTIONS
        or not all(isinstance(candidate, Mapping) for candidate in candidates)
    ):
        raise WorkloadContextError(f"supply at most {MAX_ACTIONS} existing candidate receipts")
    passes = {item["id"]: item["version"] for item in default_registry().contracts()}
    features, missing = _features(trace, roles)
    if missing is None:
        if not versions.complete:
            missing = "missing_cohort_versions"
        elif task_role is None:
            missing = "missing_task_role"
    actions = [
        _action(index, candidate, passes, missing) for index, candidate in enumerate(candidates)
    ]
    value = {
        "schema": SCHEMA,
        "source_phase": "baseline",
        "task_role": task_role,
        "version_coverage": {
            key: getattr(versions, key) is not None for key in ("source", "model", "framework")
        },
        **features,
        "actions": actions,
        "abstain_reason": None
        if any(row["status"] == "eligible" for row in actions)
        else "no_eligible_actions",
    }
    return WorkloadContext(scope, versions, json.dumps(value, sort_keys=True, allow_nan=False))


def freeze_session_context(
    session: Session,
    task_id: str,
    *,
    scope: ProjectScope,
    versions: ContextVersions,
    task_role: str | None = None,
    roles: Mapping[str, Any] | None = None,
) -> WorkloadContext:
    """Project one tuning baseline when a session has bound candidates and run none.

    Read this in the host's synchronous progress callback after binding. The
    session's existing integrity checks and the frozen source revision apply.
    """
    from agentloop.optimization_session import _declare_effects
    from agentloop.optimization_session import _sha as _session_sha
    from agentloop.tracer import AgentTrace

    status = session.verify()
    if status["state"] != "candidates_bound" or status["attempts"]:
        raise WorkloadContextError(
            "session context is available only before the first search attempt"
        )
    data = session.data()
    frozen = data["frozen"]
    if versions.source != frozen["source_revision"]:
        raise WorkloadContextError("source version differs from the frozen session")
    config = frozen["config"]
    if task_id not in config["tuning"]:
        raise WorkloadContextError("session context requires a tuning baseline")
    baseline = next((row for row in data["baseline"] if row["task"] == task_id), None)
    if baseline is None or baseline.get("status") != "ok" or not baseline.get("trace_file"):
        raise WorkloadContextError("no successful baseline trace is available for this task")
    path = (session.root / baseline["trace_file"]).resolve()
    folder = (session.root / "baseline").resolve()
    if path != folder / f"{task_id}.json" or folder != session.root.resolve() / "baseline":
        raise WorkloadContextError("baseline trace is outside its session boundary")
    expected_sha256 = baseline.get("trace_sha256")
    if not expected_sha256:
        raise WorkloadContextError(
            "baseline trace was captured without a checksum; start a new session"
        )
    try:
        payload = path.read_bytes()
    except OSError:
        raise WorkloadContextError("baseline trace is unavailable") from None
    if _session_sha(payload) != expected_sha256:
        raise WorkloadContextError("baseline trace changed after capture")
    trace = AgentTrace.from_dict(json.loads(payload))
    _declare_effects(trace, config.get("effects", {}))
    bound = {**session._candidates(), **session._candidates("shadow")}
    seen: set[str] = set()
    candidates = []
    for binding in data["bindings"]:
        if task_id not in binding["tasks"] or binding["status"] not in {"proposed", "shadow"}:
            continue
        name = binding.get("candidate")
        if name not in bound:
            raise WorkloadContextError("a bound candidate receipt is missing")
        if name not in seen:
            seen.add(name)
            candidates.append(bound[name])
    return freeze_workload_context(
        trace,
        scope=scope,
        versions=versions,
        source_phase="baseline",
        task_role=task_role,
        roles=roles,
        candidates=candidates,
    )
