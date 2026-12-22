"""Host-scoped resource identities and observed effects for transformation guards."""

from __future__ import annotations

import os
import re
import stat
from collections import defaultdict
from collections.abc import Mapping, Sequence
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Literal

from agentloop.execution_ir import build_execution_ir
from agentloop.experiment_types import fingerprint
from agentloop.interoperability.validation import ImportValidationError, relative_reference
from agentloop.tracer import AgentTrace

SCHEMA = "agentloop.resource_effects/v1"
SCOPE_KEY = "agentloop.resource_scope"
_OPAQUE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}")
_KINDS = {"file", "database", "endpoint", "state"}
_MAX_RESOURCES = 256
_MAX_SPANS = 2_048
Mode = Literal["schedule", "reuse", "retry"]


class ResourceEffectError(ValueError):
    """The host supplied an invalid, stale or incorrectly scoped resource receipt."""


def _check(condition: bool, message: str) -> None:
    if not condition:
        raise ResourceEffectError(message)


def _identifier(value: Any, label: str) -> str:
    if not isinstance(value, str) or not _OPAQUE.fullmatch(value):
        raise ResourceEffectError(f"{label} needs a bounded opaque identifier")
    return value


@dataclass(frozen=True)
class ResourceScope:
    project: str
    tenant: str
    request: str
    authorization: str

    def __post_init__(self) -> None:
        for name, value in asdict(self).items():
            _identifier(value, name)


@dataclass(frozen=True)
class ResourceRef:
    kind: Literal["file", "database", "endpoint", "state"]
    identity: str | None
    version: str | None
    freshness: Literal["snapshot", "request"] | None
    scope: ResourceScope | None = None


@dataclass(frozen=True)
class EffectDeclaration:
    reads: tuple[str, ...] = ()
    writes: tuple[str, ...] = ()
    external: bool | None = None
    idempotent: bool | None = None


@dataclass(frozen=True)
class EffectObservation:
    reads: tuple[str, ...] = ()
    writes: tuple[str, ...] = ()
    external: bool | None = None
    complete: bool = False
    versions: Mapping[str, str] = field(default_factory=dict)
    repeated_effect: bool | None = None


@dataclass(frozen=True)
class ResourceGuard:
    """Receipt plus the host's current scope, versions and optional file root."""

    receipt: Mapping[str, Any]
    scope: ResourceScope
    current_versions: Mapping[str, str] = field(default_factory=dict)
    workspace: str | os.PathLike[str] | None = None


def _file_state(workspace: str | os.PathLike[str], reference: str) -> tuple[str, str]:
    """Sample names and metadata only, without opening or reading file contents."""
    try:
        base = Path(workspace).resolve(strict=True)
        location = base / relative_reference(reference)
        samples = []
        for _ in range(2):
            target = location.resolve(strict=True)
            if not target.is_relative_to(base):
                raise ResourceEffectError("file resolves outside the host workspace")
            info = target.stat(follow_symlinks=False)
            if not stat.S_ISREG(info.st_mode) or not info.st_ino:
                raise ResourceEffectError("file identity requires a regular file with an inode")
            samples.append(
                (target, info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns)
            )
    except (ImportValidationError, OSError, RuntimeError, ValueError) as exc:
        if isinstance(exc, ResourceEffectError):
            raise
        raise ResourceEffectError("file path or metadata is unavailable") from exc
    _check(samples[0] == samples[1], "file identity or version changed during observation")
    _, device, inode, size, written, changed = samples[0]
    return fingerprint([device, inode]), fingerprint([device, inode, size, written, changed])


def file_resource_version(workspace: str | os.PathLike[str], reference: str) -> str:
    """Return the host file version for an observed access to a scoped file."""
    return _file_state(workspace, reference)[1]


def _trace_binding(trace: AgentTrace, scope: ResourceScope) -> tuple[set[str], str]:
    _check(isinstance(trace, AgentTrace), "resource effects require a native trace")
    _check(trace.metadata.get(SCOPE_KEY) == asdict(scope), "trace and host resource scopes differ")
    _check(0 < len(trace.events) <= _MAX_SPANS, "trace span count is out of bounds")
    spans = {event.event_id for event in trace.events}
    _check(len(spans) == len(trace.events), "trace span IDs are ambiguous")
    return spans, fingerprint(trace.to_dict())


def _resource_rows(resources, aliases, scope, workspace):
    _check(len(resources) <= _MAX_RESOURCES, "too many resource references")
    _check(len(aliases) <= _MAX_RESOURCES, "too many alias declarations")
    rows: dict[str, dict[str, Any]] = {}
    pending: dict[str, str] = {}
    issues = []

    def root(name: str) -> str:
        while name in pending:
            name = pending[name]
        return name

    known: dict[tuple[str, str], str] = {}
    for name in sorted(_identifier(key, "resource reference") for key in resources):
        ref = resources[name]
        _check(isinstance(ref, ResourceRef) and ref.kind in _KINDS, "invalid resource kind")
        _check(ref.scope is None or ref.scope == scope, f"{name}: resource scope differs")
        _check(ref.freshness in (None, "request", "snapshot"), f"{name}: unsupported freshness")
        key = ref.identity
        if ref.version is not None:
            _identifier(ref.version, "resource version")
        file_path = None
        if ref.kind == "file":
            file_path = key
            key = None
            if workspace is not None and file_path is not None:
                try:
                    key, version = _file_state(workspace, file_path)
                    if version != ref.version:
                        issues.append(f"{name}: declared file version differs from the host file")
                except ResourceEffectError as exc:
                    issues.append(f"{name}: {exc}")
        elif key is not None:
            _identifier(key, "canonical resource identity")
        if key is not None:
            previous = known.setdefault((ref.kind, key), name)
            if previous != name:
                pending[name] = previous
        rows[name] = {
            "kind": ref.kind,
            "key": key,
            "path": file_path,
            "version": ref.version,
            "freshness": ref.freshness,
        }

    for pair in aliases:
        _check(
            isinstance(pair, (tuple, list)) and len(pair) == 2,
            "alias must contain two resource references",
        )
        left, right = (_identifier(name, "alias reference") for name in pair)
        _check(left in rows and right in rows, "alias references an unknown resource")
        _check(rows[left]["kind"] == rows[right]["kind"], "alias kinds conflict")
        first, second = sorted((root(left), root(right)))
        if first != second:
            pending[second] = first

    groups: dict[str, list[str]] = defaultdict(list)
    for name in rows:
        groups[root(name)].append(name)
    for names in groups.values():
        keys = {rows[name]["key"] for name in names} - {None}
        versions = {rows[name]["version"] for name in names} - {None}
        freshness = {rows[name]["freshness"] for name in names} - {None}
        kind = rows[names[0]]["kind"]
        if len(keys) > 1 or len(versions) > 1 or len(freshness) > 1:
            issues.append(f"{', '.join(names)}: conflicting resource alias declarations")
        for name in names:
            row = rows[name]
            identity = next(iter(keys)) if len(keys) == 1 else None
            # A missing or unstable file cannot borrow another path's observation.
            if kind == "file" and row["key"] is None:
                identity = None
            row["identity"] = (
                fingerprint([asdict(scope), kind, identity]) if identity is not None else None
            )
            del row["key"]
    return rows, issues


def _access(refs, rows, label):
    _check(
        isinstance(refs, (tuple, list)) and len(refs) <= _MAX_RESOURCES,
        f"{label}: too many resource accesses",
    )
    names = sorted({_identifier(name, "resource access") for name in refs})
    _check(set(names) <= rows.keys(), f"{label}: access refers to an unknown resource")
    return names


def build_resource_contract(
    trace: AgentTrace,
    scope: ResourceScope,
    *,
    resources: Mapping[str, ResourceRef],
    declarations: Mapping[str, EffectDeclaration],
    observations: Mapping[str, EffectObservation],
    aliases: Sequence[tuple[str, str]] = (),
    workspace: str | os.PathLike[str] | None = None,
) -> dict[str, Any]:
    """Bind declarations and independent host observations to one native execution."""
    spans, trace_sha256 = _trace_binding(trace, scope)
    _check(
        len(declarations) <= len(spans)
        and len(observations) <= len(spans)
        and declarations.keys() <= spans
        and observations.keys() <= spans,
        "effect evidence references an unknown span",
    )
    resources_by_name, issues = _resource_rows(resources, aliases, scope, workspace)
    native = {row["id"]: row for row in build_execution_ir(trace)["operations"]}
    operations = {}
    for span in sorted(spans):
        declaration = declarations.get(span)
        observation = observations.get(span)
        declared = observed = None
        if declaration is not None:
            _check(isinstance(declaration, EffectDeclaration), "invalid effect declaration")
            declared = asdict(declaration)
            declared["reads"] = _access(declaration.reads, resources_by_name, span)
            declared["writes"] = _access(declaration.writes, resources_by_name, span)
        if observation is not None:
            _check(isinstance(observation, EffectObservation), "invalid effect observation")
            _check(len(observation.versions) <= _MAX_RESOURCES, "too many observed versions")
            observed = {
                "reads": _access(observation.reads, resources_by_name, span),
                "writes": _access(observation.writes, resources_by_name, span),
                "external": observation.external,
                "complete": observation.complete,
                "repeated_effect": observation.repeated_effect,
                "versions": {
                    name: _identifier(version, "observed version")
                    for name, version in observation.versions.items()
                },
            }
            _check(
                observed["versions"].keys() <= set(observed["reads"]),
                f"{span}: observed versions must reference recorded reads",
            )
            native_effect = native[span]["effect"]["value"]
            if (
                (native_effect == "none" and observed["reads"])
                or (native_effect in ("none", "read") and observed["writes"])
                or (native_effect in ("none", "read", "write") and observed["external"] is True)
                or (native_effect == "external" and observed["external"] is False)
            ):
                issues.append(
                    f"{span}: observed effects conflict with the native trace declaration"
                )
        native_idempotence = native[span]["idempotent"]["value"]
        if (
            declared is not None
            and type(native_idempotence) is bool
            and declared["idempotent"] is not native_idempotence
        ):
            issues.append(f"{span}: host and native idempotence declarations conflict")
        operations[span] = {"declared": declared, "observed": observed}
    receipt = {
        "schema": SCHEMA,
        "scope": asdict(scope),
        "trace_sha256": trace_sha256,
        "resources": resources_by_name,
        "operations": operations,
        "issues": sorted(issues),
    }
    return {**receipt, "receipt_sha256": fingerprint(receipt)}


def _identities(names, resources, reasons, span) -> set[str]:
    result = set()
    for name in names:
        identity = resources[name]["identity"]
        if identity is None:
            reasons.add(f"{span}: {name} has unresolved identity or aliases")
        else:
            result.add(identity)
    return result


def _current_version(name, resource, guard):
    if resource["kind"] == "file":
        if guard.workspace is None or resource["path"] is None:
            return None
        try:
            key, version = _file_state(guard.workspace, resource["path"])
        except ResourceEffectError:
            return None
        identity = fingerprint([asdict(guard.scope), "file", key])
        return version if identity == resource["identity"] else None
    return guard.current_versions.get(name)


def resource_obligations(
    guard: ResourceGuard,
    trace: AgentTrace,
    span_ids: Sequence[str],
    mode: Mode,
) -> dict[str, Any]:
    """Check the exact effects a native proposal would reorder, omit or reuse."""
    spans, trace_sha256 = _trace_binding(trace, guard.scope)
    receipt = guard.receipt
    _check(receipt.get("schema") == SCHEMA, "unsupported resource receipt schema")
    _check(receipt.get("scope") == asdict(guard.scope), "receipt and current scopes differ")
    _check(receipt.get("trace_sha256") == trace_sha256, "receipt belongs to a different trace")
    _check(mode in ("schedule", "reuse", "retry"), "unsupported resource obligation")
    _check(
        0 < len(span_ids) <= len(spans),
        "resource obligations need bounded native affected spans",
    )
    affected = set(span_ids)
    _check(affected <= spans, "resource obligations refer to unknown native spans")
    resources, operations = receipt["resources"], receipt["operations"]
    _check(
        isinstance(resources, dict)
        and isinstance(operations, dict)
        and len(resources) <= _MAX_RESOURCES
        and operations.keys() == spans,
        "invalid resource receipt shape",
    )
    payload = {key: value for key, value in receipt.items() if key != "receipt_sha256"}
    _check(receipt.get("receipt_sha256") == fingerprint(payload), "resource receipt hash differs")
    reasons = set(receipt["issues"])
    readers: dict[str, set[str]] = defaultdict(set)
    writers: dict[str, set[str]] = defaultdict(set)
    current: dict[str, str | None] = {}
    for span, operation in operations.items():
        declared, observed = operation["declared"], operation["observed"]
        # An unobserved operation elsewhere in the run could write to a shared resource.
        if declared is None or observed is None or observed["complete"] is not True:
            reasons.add(f"{span}: complete host effect declaration and observation required")
            continue
        reads = _identities(observed["reads"], resources, reasons, span)
        writes = _identities(observed["writes"], resources, reasons, span)
        for identity in reads:
            readers[identity].add(span)
        for identity in writes:
            writers[identity].add(span)
        if reads != _identities(declared["reads"], resources, reasons, span):
            reasons.add(f"{span}: observed reads conflict with the declaration")
        if writes != _identities(declared["writes"], resources, reasons, span):
            reasons.add(f"{span}: observed writes conflict with the declaration")
        if (
            type(observed["external"]) is not bool
            or observed["external"] is not declared["external"]
        ):
            reasons.add(f"{span}: external effects are unknown or conflict with the declaration")
        elif observed["external"] and mode in ("schedule", "reuse"):
            reasons.add(f"{span}: external effects may interfere with the affected operations")
        if type(observed["repeated_effect"]) is not bool or (
            observed["repeated_effect"] and declared["idempotent"] is not True
        ):
            reasons.add(f"{span}: repeated effects are unknown or non-idempotent")
        read_names = set(observed["reads"])
        for name in read_names.union(observed["writes"]):
            resource = resources[name]
            file = resource["kind"] == "file"
            read = span in affected and name in read_names
            if not file and not read:
                continue
            if name not in current:
                current[name] = _current_version(name, resource, guard)
            if file and (current[name] is None or current[name] != resource["version"]):
                reasons.add(f"{span}: {name} has a changed or unavailable file identity or version")
            if not read:
                continue
            if (
                resource["freshness"] is None
                or resource["version"] is None
                or observed["versions"].get(name) != resource["version"]
                or current[name] != resource["version"]
            ):
                reasons.add(f"{span}: {name} has a missing, stale or conflicting read version")
        if span not in affected:
            continue
        if observed["external"] or declared["idempotent"] is not True:
            reasons.add(
                f"{span}: the affected operation needs known idempotence and no external effect"
            )
        if writes and mode == "reuse":
            reasons.add(f"{span}: skipping or reusing an affected operation would omit a write")

    if mode in ("reuse", "schedule"):
        for identity, writing in writers.items():
            reading = readers.get(identity, set())
            for span in (reading | writing) & affected:
                shared = (reading | writing) - {span} if span in writing else writing - {span}
                if shared:
                    reasons.add(
                        f"{span}: reordered or reused resource aliases another span's write"
                    )
    return {
        "schema": SCHEMA,
        "receipt_sha256": receipt["receipt_sha256"],
        "mode": mode,
        "affected_spans": sorted(affected),
        "eligible": not reasons,
        "reasons": sorted(reasons),
    }
