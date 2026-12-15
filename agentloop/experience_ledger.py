"""Offline, project-scoped learning snapshots linked to existing evidence."""

from __future__ import annotations

import hashlib
import json
import math
import re
from collections import defaultdict
from collections.abc import Iterable, Mapping
from copy import deepcopy
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

from agentloop.experiment_artifacts import journal_lock, local_path, write_bytes_once
from agentloop.experiment_types import canonical, fingerprint
from agentloop.interoperability.validation import (
    ImportLimits,
    ImportValidationError,
    parse_json_bytes,
)
from agentloop.interventions import InterventionRecord
from agentloop.optimization_search import SCHEMA as SEARCH_SCHEMA
from agentloop.optimization_search import _stable

RECORD_SCHEMA = "agentloop.optimization_experience/v1"
SNAPSHOT_SCHEMA = "agentloop.experience_snapshot/v1"
BILLING_SCHEMA = "agentloop.observed_attempt_billing/v1"
MAX_RECORDS = 10_000
MAX_BYTES = 32 * 1024 * 1024
_SNAPSHOT_LIMITS = ImportLimits(max_json_bytes=MAX_BYTES, max_nodes=256 * MAX_RECORDS + 16)
_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,79}")
_SHA = re.compile(r"[0-9a-f]{64}")
_SPLITS = {"tuning", "held_out", "unspecified"}
_EVIDENCE = {"synthetic", "developer_controlled", "independently_measured", "unspecified"}
_STATUSES = {
    "observed",
    "accepted",
    "rejected",
    "abstained",
    "no_op",
    "failed",
    "cancelled",
    "incomplete",
    "indeterminate",
    "skipped",
}
_PHASES = {"baseline", "single", "combination", "held_out", "decision", "replay"}
_MEASUREMENTS = (
    "runtime_ms",
    "observed_cost_usd",
    "reported_cost_usd",
    "estimated_cost_usd",
    "quality",
    "evaluation_s",
    "predicted_latency_savings_ms",
    "predicted_cost_savings_usd",
    "gain_pct",
)
_RECORD_KEYS = {
    "schema",
    "experience_id",
    "scope",
    "source",
    "versions",
    "selection",
    "outcome",
    "measurements",
}
_SPLIT_KEYS = ("project_id", "application_id", "task_group_id", "split", "evidence_kind")


class ExperienceError(ValueError):
    """The learning evidence is invalid, out of scope, or conflicts with another receipt."""


def _fields(value: Any, keys: Iterable[str], field: str) -> dict[str, Any]:
    if not isinstance(value, dict) or set(value) != set(keys):
        raise ExperienceError(f"{field} has unsupported or missing fields")
    return value


def _identifier(value: Any, field: str) -> str:
    if not isinstance(value, str) or _ID.fullmatch(value) is None:
        raise ExperienceError(f"{field} must be an opaque identifier")
    return value


def _digest(value: Any, field: str) -> str:
    if not isinstance(value, str) or _SHA.fullmatch(value) is None:
        raise ExperienceError(f"{field} must be a SHA-256 digest")
    return value


def _mapping(value: Any, field: str) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise ExperienceError(f"{field} must be an object")
    return value


def _choice(value: Any, choices: Iterable[str], field: str) -> str:
    if not isinstance(value, str) or value not in choices:
        raise ExperienceError(f"unsupported {field}")
    return value


def _number(
    value: Any, field: str, *, minimum: float | None = None, maximum: float | None = None
) -> float | None:
    if value is None:
        return None
    try:
        if (
            type(value) in (int, float)
            and math.isfinite(value)
            and (minimum is None or value >= minimum)
            and (maximum is None or value <= maximum)
        ):
            return float(value)
    except OverflowError:
        pass
    raise ExperienceError(f"{field} has an invalid value")


def _hash(value: Any) -> str:
    try:
        return fingerprint(value)
    except (ValueError, TypeError, RecursionError, OverflowError):
        raise ExperienceError("experience evidence must contain finite JSON") from None


@dataclass(frozen=True)
class ExperienceScope:
    project_id: str
    application_id: str
    task_group_id: str
    split: str = "unspecified"
    evidence_kind: str = "unspecified"

    def __post_init__(self) -> None:
        for key in ("project_id", "application_id", "task_group_id"):
            _identifier(getattr(self, key), key)
        _choice(self.split, _SPLITS, "split")
        _choice(self.evidence_kind, _EVIDENCE, "evidence kind")


def _check_splits(scopes: Iterable[ExperienceScope]) -> None:
    splits: dict[tuple[str, str], set[str]] = defaultdict(set)
    for scope in scopes:
        if scope.split != "unspecified":
            group = (scope.application_id, scope.task_group_id)
            splits[group].add(scope.split)
            if len(splits[group]) > 1:
                raise ExperienceError("one task group appears in multiple declared splits")


def source_digest(payload: Mapping[str, Any]) -> str:
    """Hash a complete native object, including fields its own identifier may omit."""
    return _hash(dict(payload))


def _record_id(scope: dict[str, Any], source: dict[str, Any]) -> str:
    return "exp_" + _hash(
        [scope["project_id"], source["kind"], source["receipt_id"], source["slot"]]
    )


def _validate_record(record: Any, project_id: str) -> None:
    _fields(record, _RECORD_KEYS, "experience record")
    if record["schema"] != RECORD_SCHEMA:
        raise ExperienceError("unsupported experience record schema")
    scope = _fields(record["scope"], _SPLIT_KEYS, "scope")
    ExperienceScope(**scope)
    if scope["project_id"] != project_id:
        raise ExperienceError("experience record is outside the requested project")
    source = _fields(record["source"], ("kind", "sha256", "receipt_id", "slot"), "source")
    if source["kind"] not in ("optimization_search", "intervention"):
        raise ExperienceError("unsupported experience source")
    _digest(source["sha256"], "source digest")
    _identifier(source["receipt_id"], "receipt id")
    _identifier(source["slot"], "receipt slot")
    if record["experience_id"] != _record_id(scope, source):
        raise ExperienceError("experience record identity does not match the receipt")
    versions = _fields(record["versions"], ("source", "framework", "model", "strategy"), "versions")
    for key, value in versions.items():
        if value is not None:
            _identifier(value, f"{key} version")
    selection = _fields(
        record["selection"], ("basis", "phase", "eligible", "selected", "propensity"), "selection"
    )
    _choice(selection["basis"], ("seeded_search", "legacy_replay", "untried"), "selection basis")
    _choice(selection["phase"], _PHASES, "phase")
    eligible, selected = selection["eligible"], selection["selected"]
    for actions in (eligible, selected):
        if not isinstance(actions, list) or len(actions) > 64:
            raise ExperienceError("too many or invalid action identifiers")
        for action in actions:
            _digest(action, "action")
        if actions != sorted(set(actions)):
            raise ExperienceError("action identifiers must be unique and sorted")
    if not set(selected) <= set(eligible):
        raise ExperienceError("selected action was outside the eligible set")
    if selection["propensity"] is not None:
        raise ExperienceError("native records do not establish selection propensity")
    metrics = _fields(record["measurements"], _MEASUREMENTS, "measurements")
    for key, value in metrics.items():
        normalized_quality = key == "quality" and source["kind"] == "intervention"
        signed = key in {"gain_pct", "quality"} or key.startswith("predicted_")
        _number(
            value,
            key,
            minimum=None if signed and not normalized_quality else 0,
            maximum=1 if normalized_quality else None,
        )
    outcome = _fields(
        record["outcome"],
        (
            "status",
            "gates_passed",
            "quality_passed",
            "effect_passed",
            "gain_metric",
            "interval_pct",
        ),
        "outcome",
    )
    _choice(outcome["status"], _STATUSES, "outcome status")
    for key in ("gates_passed", "quality_passed", "effect_passed"):
        if outcome[key] is not None and type(outcome[key]) is not bool:
            raise ExperienceError(f"{key} must be true, false, or unknown")
    if outcome["gain_metric"] is not None:
        _identifier(outcome["gain_metric"], "gain metric")
    if metrics["gain_pct"] is not None and outcome["gain_metric"] is None:
        raise ExperienceError("a measured gain needs an identified metric")
    interval = outcome["interval_pct"]
    if interval is not None:
        if not isinstance(interval, list) or len(interval) != 2:
            raise ExperienceError("effect interval must have two bounds")
        low, high = (_number(item, "effect interval") for item in interval)
        if low is None or high is None or low > high:
            raise ExperienceError("effect interval bounds are invalid")
    if outcome["status"] == "accepted" and (
        source["kind"] != "optimization_search"
        or source["slot"] != "decision"
        or selection["phase"] != "decision"
        or selection["basis"] != "seeded_search"
        or scope["split"] != "held_out"
        or not selected
        or outcome["gates_passed"] is not True
        or outcome["quality_passed"] is not True
        or outcome["effect_passed"] is not True
        or metrics["gain_pct"] is None
        or interval is None
        or interval[0] <= 0
    ):
        raise ExperienceError("acceptance needs a verified held-out decision and measured effect")
    if outcome["status"] == "skipped" and (
        selection["basis"] != "untried"
        or selected
        or any(value is not None for value in metrics.values())
        or any(value is not None for key, value in outcome.items() if key != "status")
    ):
        raise ExperienceError("an untried action must have no observed outcome or usage")


def _record(
    scope: ExperienceScope, source, versions, selection, status, *, metrics=None, gates=None
):
    scope_data = asdict(scope)
    row = {
        "schema": RECORD_SCHEMA,
        "experience_id": _record_id(scope_data, source),
        "scope": scope_data,
        "source": source,
        "versions": dict(versions),
        "selection": {"propensity": None, **deepcopy(selection)},
        "outcome": {
            "status": status,
            "gates_passed": None,
            "quality_passed": None,
            "effect_passed": None,
            "gain_metric": None,
            "interval_pct": None,
            **(gates or {}),
        },
        "measurements": {**dict.fromkeys(_MEASUREMENTS), **(metrics or {})},
    }
    _validate_record(row, scope.project_id)
    return row


def _action(project_id: str, name: str) -> str:
    return _hash(["experience_action", project_id, name])


def _bounded_list(value, field, limit=MAX_RECORDS):
    if not isinstance(value, list) or len(value) > limit:
        raise ExperienceError(f"invalid {field}")
    return value


def _observed_billing(attempt: dict[str, Any]) -> float | None:
    """Read only explicit host billing evidence from the original search receipt."""
    receipt = attempt.get("receipt")
    billing = receipt.get("agentloop.observed_billing") if isinstance(receipt, dict) else None
    if billing is None:
        return None
    _fields(billing, ("schema", "cost_usd"), "observed attempt billing")
    if billing["schema"] != BILLING_SCHEMA:
        raise ExperienceError("unsupported observed attempt billing schema")
    return _number(billing["cost_usd"], "observed attempt billing cost", minimum=0)


def from_search_report(
    report: dict[str, Any],
    *,
    expected_sha256: str,
    cases: Mapping[str, ExperienceScope],
    decision_scope: ExperienceScope,
    source_revision: str | None = None,
    framework_version: str | None = None,
    model_version: str | None = None,
) -> list[dict[str, Any]]:
    """Project native bounded-search evidence; the host supplies its digest and split assignments."""
    if (
        not isinstance(report, dict)
        or report.get("schema") != SEARCH_SCHEMA
        or source_digest(report) != _digest(expected_sha256, "expected digest")
    ):
        raise ExperienceError("search report schema or complete digest does not match")
    attempts = _bounded_list(report.get("attempts"), "search attempts")
    native_id = _digest(report.get("report_sha256"), "native search digest")
    # The native digest intentionally drops timing, so require the complete digest as well.
    try:
        stable_report = _stable(report)
        stable_report.pop("report_sha256", None)
        stable = json.dumps(stable_report, sort_keys=True).encode("utf-8")
    except (TypeError, KeyError, AttributeError):
        raise ExperienceError("native search report structure is invalid") from None
    if hashlib.sha256(stable).hexdigest() != native_id:
        raise ExperienceError("native search digest does not match")
    spec = report.get("specification")
    if not isinstance(spec, dict):
        raise ExperienceError("search specification is missing")
    phases = {}
    for phase, key in (("tuning", "tuning_cases"), ("held_out", "held_out_cases")):
        for case in _bounded_list(spec.get(key), key):
            if not isinstance(case, str) or not case or case in phases:
                raise ExperienceError("invalid or overlapping native task splits")
            phases[case] = phase
    if set(cases) != set(phases):
        raise ExperienceError("host scope assignments must cover exactly the native cases")
    project_id = decision_scope.project_id
    for case, scope in cases.items():
        if (scope.project_id, scope.application_id, scope.evidence_kind) != (
            project_id,
            decision_scope.application_id,
            decision_scope.evidence_kind,
        ) or scope.split != phases[case]:
            raise ExperienceError("case scope disagrees with project or native split")
    _check_splits([*cases.values(), decision_scope])
    names = {}
    for item in _bounded_list(spec.get("interventions"), "eligible actions", 64):
        name = item.get("name") if isinstance(item, dict) else None
        if not isinstance(name, str) or not name or name in names:
            raise ExperienceError("invalid or duplicate native action")
        names[name] = _action(project_id, name)
    eligible = sorted(names.values())
    versions = {
        "source": source_revision,
        "framework": framework_version,
        "model": model_version,
        "strategy": "seeded_greedy_search_v2",
    }
    receipt = {"kind": "optimization_search", "receipt_id": native_id, "sha256": expected_sha256}
    rows = []
    attempted = set()
    for index, item in enumerate(attempts):
        if (
            not isinstance(item, dict)
            or type(item.get("index")) is not int
            or item["index"] != index
        ):
            raise ExperienceError("search attempt order is invalid")
        case = item.get("case")
        phase = _choice(
            item.get("phase"), ("baseline", "single", "combination", "held_out"), "search phase"
        )
        if (
            not isinstance(case, str)
            or case not in cases
            or (phases[case] == "held_out") != (phase == "held_out")
        ):
            raise ExperienceError("search attempt violates the frozen split")
        actions = _search_actions(item.get("interventions"), names)
        if phase == "single" and len(actions) == 1:
            attempted.add((case, actions[0]))
        statuses = {
            "ok": "observed",
            "failed": "failed",
            "error": "failed",
            "invalid": "failed",
            "interrupted": "cancelled",
        }
        status = statuses[_choice(item.get("status"), statuses, "search attempt status")]
        measured = (
            _mapping(item.get("metrics"), "search attempt metrics") if status == "observed" else {}
        )
        checks = _mapping(item.get("checks", {}), "search attempt checks")
        rows.append(
            _record(
                cases[case],
                {**receipt, "slot": f"attempt-{index}"},
                versions,
                {
                    "basis": "seeded_search",
                    "phase": phase,
                    "eligible": eligible,
                    "selected": actions,
                },
                status,
                metrics={
                    "runtime_ms": measured.get("runtime_ms"),
                    "quality": measured.get("quality"),
                    "observed_cost_usd": _observed_billing(item),
                    "reported_cost_usd": item.get("cost_usd"),
                    "evaluation_s": item.get("evaluation_s"),
                },
                gates={
                    "quality_passed": checks.get("quality"),
                    "effect_passed": checks.get("effect"),
                },
            )
        )

    if (
        len(rows)
        + len(eligible) * sum(phase == "tuning" for phase in phases.values())
        - len(attempted)
        >= MAX_RECORDS
    ):
        raise ExperienceError("search projection exceeds the snapshot record limit")
    for case_index, case in enumerate(sorted(phases)):
        if phases[case] == "tuning":
            for action_index, action in enumerate(eligible):
                if (case, action) not in attempted:
                    slot = f"skip-{case_index}-{action_index}"
                    rows.append(
                        _record(
                            cases[case],
                            {**receipt, "slot": slot},
                            versions,
                            {
                                "basis": "untried",
                                "phase": "single",
                                "eligible": [action],
                                "selected": [],
                            },
                            "skipped",
                        )
                    )
    rows.append(_search_decision(report, names, eligible, decision_scope, receipt, versions))
    build_snapshot(project_id, rows)  # Verify assigned groups before returning projected records.
    return rows


def _search_actions(value, names):
    actions = _bounded_list(value, "selected actions", 64)
    if any(not isinstance(name, str) or name not in names for name in actions) or len(
        set(actions)
    ) != len(actions):
        raise ExperienceError("search selected an invalid action")
    return sorted(names[name] for name in actions)


def _search_decision(report, names, eligible, scope, receipt, versions):
    decision = report.get("decision")
    if not isinstance(decision, dict):
        raise ExperienceError("search decision is missing")
    actions = _search_actions(report.get("selected"), names)
    held = _mapping(report.get("held_out") or {}, "held-out evidence")
    acceptance = _mapping(held.get("acceptance") or {}, "acceptance")
    effect = _mapping(acceptance.get("effect") or {}, "effect")
    interval = _mapping(effect.get("interval") or {}, "effect interval")
    bounds = [interval.get("lower"), interval.get("upper")]
    limits = bounds if all(value is not None for value in bounds) else None
    fit = _mapping(effect.get("case_summary") or {}, "effect summary").get("mean")
    primary = _mapping(acceptance.get("primary") or {}, "primary metric").get("metric")
    statuses = {
        "rejected": "rejected",
        "indeterminate": "indeterminate",
        "no_improvement": "no_op",
        "no_candidates": "abstained",
        "incomplete": "incomplete",
        "recommend_for_review": "observed",
    }
    status = statuses[_choice(decision.get("status"), statuses, "search decision")]
    if report.get("stop_reason") in ("cancelled", "interrupted"):
        status = "cancelled"
    verified = (
        decision["status"] == "recommend_for_review"
        and decision.get("policy") == "acceptance_contract"
        and report.get("stop_reason") is None
        and acceptance.get("verdict") == "accepted"
        and effect.get("status") == "meets_threshold"
        and bool(actions)
        and limits is not None
        and fit is not None
        and _search_actions(decision.get("recommendation"), names) == actions
    )
    if verified and scope.split != "held_out":
        raise ExperienceError("verified decisions must use a held-out scope")
    return _record(
        scope,
        {**receipt, "slot": "decision"},
        versions,
        {"basis": "seeded_search", "phase": "decision", "eligible": eligible, "selected": actions},
        "accepted" if verified else status,
        metrics={"gain_pct": fit},
        gates={
            "gates_passed": True if verified else False if status == "rejected" else None,
            "quality_passed": True if verified else None,
            "effect_passed": True if verified else None,
            "gain_metric": primary,
            "interval_pct": limits,
        },
    )


def from_stored_intervention(
    store: Any, intervention_id: str, scope: ExperienceScope
) -> dict[str, Any]:
    """Migrate an existing replay from the store's project-scoped lookup."""
    _identifier(intervention_id, "intervention id")
    stored = store.get_intervention(intervention_id, project_id=scope.project_id)
    if stored is None:
        raise ExperienceError("intervention was not found in the requested project")
    payload = (
        stored if isinstance(stored, InterventionRecord) else InterventionRecord.from_dict(stored)
    ).to_dict()
    if payload["intervention_id"] != intervention_id:
        raise ExperienceError("stored intervention identity does not match")
    measured = payload["measured"]
    candidate = measured["candidate"]
    findings = payload["predicted"]["findings"]
    prediction = findings[0].get("savings", {}) if len(findings) == 1 else {}
    action = _action(scope.project_id, payload["intervention_type"])
    checks = [
        gate for gate in measured["gates"].get("results", []) if gate["name"] == "quality_score"
    ]
    return _record(
        scope,
        {
            "kind": "intervention",
            "sha256": source_digest(payload),
            "receipt_id": intervention_id,
            "slot": "replay",
        },
        {"source": None, "framework": None, "model": None, "strategy": None},
        {"basis": "legacy_replay", "phase": "replay", "eligible": [action], "selected": [action]},
        "observed" if payload["gates_passed"] else "rejected",
        metrics={
            "runtime_ms": candidate.get("runtime_ms"),
            "quality": candidate.get("quality_score"),
            "estimated_cost_usd": None
            if candidate.get("has_unknown_cost")
            else candidate.get("estimated_cost_usd"),
            "predicted_latency_savings_ms": prediction.get("estimated_latency_savings_ms"),
            "predicted_cost_savings_usd": prediction.get("estimated_cost_savings_usd"),
            "gain_pct": measured["deltas"].get("latency_improvement_pct"),
        },
        gates={
            "gates_passed": payload["gates_passed"],
            "gain_metric": "runtime_ms",
            "quality_passed": checks[0]["passed"]
            if checks and not checks[0].get("indeterminate")
            else None,
        },
    )


def build_snapshot(project_id: str, records: Iterable[dict[str, Any]]) -> dict[str, Any]:
    """Deduplicate records within one project and freeze a deterministic manifest."""
    _identifier(project_id, "project id")
    by_id: dict[str, dict[str, Any]] = {}
    provenance: dict[tuple[str, str], tuple[str, str, str]] = {}
    for index, record in enumerate(records):
        if index >= MAX_RECORDS:
            raise ExperienceError("snapshot exceeds the record limit")
        record = deepcopy(record)
        _validate_record(record, project_id)
        identity = record["experience_id"]
        if identity in by_id and by_id[identity] != record:
            raise ExperienceError("conflicting content for the same experience record")
        source, scope = record["source"], record["scope"]
        receipt = (source["kind"], source["receipt_id"])
        binding = (source["sha256"], scope["application_id"], scope["evidence_kind"])
        if provenance.setdefault(receipt, binding) != binding:
            raise ExperienceError("conflicting provenance for the same native receipt")
        by_id[identity] = record
    _check_splits(ExperienceScope(**record["scope"]) for record in by_id.values())
    manifest = {
        "schema": SNAPSHOT_SCHEMA,
        "project_id": project_id,
        "records": [by_id[identity] for identity in sorted(by_id)],
    }
    manifest["snapshot_sha256"] = _hash(manifest)
    encoded = canonical(manifest)
    if len(encoded.encode("utf-8")) + 1 > MAX_BYTES:
        raise ExperienceError("snapshot exceeds the byte limit")
    return json.loads(encoded)


def import_snapshot(payload: dict[str, Any], *, project_id: str) -> dict[str, Any]:
    """Verify the expected project, record contracts, canonical order and manifest digest."""
    _fields(payload, ("schema", "project_id", "records", "snapshot_sha256"), "snapshot")
    if payload["schema"] != SNAPSHOT_SCHEMA or payload["project_id"] != project_id:
        raise ExperienceError("unsupported snapshot schema or unexpected project")
    checked = build_snapshot(project_id, _bounded_list(payload["records"], "snapshot records"))
    if payload != checked:
        raise ExperienceError("snapshot digest or canonical record list does not match")
    return checked


def export_snapshot(directory: str | Path, payload: dict[str, Any], *, project_id: str) -> Path:
    """Atomically write immutable content below the caller's project directory."""
    snapshot = import_snapshot(payload, project_id=project_id)
    root = local_path(directory, project_id)
    name = f"{snapshot['snapshot_sha256']}.json"
    encoded = (canonical(snapshot) + "\n").encode("utf-8")
    with journal_lock(root):
        path = local_path(root, name)
        if path.exists() and path.stat().st_size != len(encoded):
            raise ExperienceError("existing snapshot has conflicting content")
        return write_bytes_once(root, name, encoded)


def read_snapshot(
    directory: str | Path, snapshot_sha256: str, *, project_id: str
) -> dict[str, Any]:
    """Read a bounded snapshot by a caller-pinned digest in the expected project."""
    root = local_path(directory, _identifier(project_id, "project id"))
    path = local_path(root, f"{_digest(snapshot_sha256, 'snapshot digest')}.json")
    try:
        with path.open("rb") as stream:
            encoded = stream.read(MAX_BYTES + 1)
        if len(encoded) > MAX_BYTES:
            raise ExperienceError("snapshot exceeds the byte limit")
        payload = parse_json_bytes(encoded, _SNAPSHOT_LIMITS)
    except ImportValidationError as error:
        raise ExperienceError(f"invalid experience snapshot JSON: {error}") from error
    except OSError:
        raise ExperienceError("cannot read experience snapshot") from None
    checked = import_snapshot(payload, project_id=project_id)
    if checked["snapshot_sha256"] != snapshot_sha256:
        raise ExperienceError("snapshot content does not match the requested digest")
    return checked
