"""Developer pilot records and optimization-method comparisons (part of issue #406).

Two small, validated formats for developer pilots and optimization evidence:

``pilot record``
    One consenting developer's first use of AgentLoop on their own agent, as
    described in docs/ADOPTION_GAPS.md: when they started, when they got a
    valid trace and a useful finding, what failed, what help they needed, and
    whether the change they tried was accepted or rejected. ``summarize_pilot``
    reports medians and rates with their denominators. Records carry an opaque
    participant id and a consent reference, never names or contact details.

``method result``
    One optimization method on one workload of a frozen benchmark: the
    method (no optimization, the current heuristic ranking, a manual change, or
    an AgentLoop pass), the split, whether the workload is a negative control,
    and independently scored quality and measured cost. ``compare_methods``
    compares every method with the ``no_optimization`` baseline on the same
    held-out workloads.

Neither module ships any data. No participant observations exist until a
maintainer records them with consent.

Version 2 of the pilot record (issue #444) says who the participant was and
whose application it was, so evidence from independent developers is never
pooled with maintainer-run or AI-run pilots. It adds the frozen quality
checks, the verified outcome, savings with their basis (measured, estimated or
unknown), setup failures by step, where help came from, and continued use.
``pilot_cohort_report`` reports each kind of participant separately, with
denominators, and states plainly when no independent developer has taken
part. Version 1 records stay valid for historical summaries. Independent
participation requires a permissioned version 2 record.
"""

from __future__ import annotations

import math
import re
import statistics
from collections.abc import Mapping, Sequence
from datetime import datetime, timezone
from typing import Any, Literal, overload

PILOT_SCHEMA = "agentloop.pilot_record/v1"
PILOT_SCHEMA_V2 = "agentloop.pilot_record/v2"
COHORT_SCHEMA = "agentloop.pilot_cohort/v1"
#: Who ran the pilot. Only ``independent_developer`` is independent adoption evidence.
PARTICIPANT_KINDS = ("independent_developer", "maintainer", "ai_coding_agent")
APPLICATION_OWNERS = ("participant", "maintainer", "public_dataset")
INSTALLATIONS = ("fresh_package", "existing_environment", "source_checkout")
WORKFLOWS = ("guided", "session", "findings_only")
VERIFIED_OUTCOMES = ("verified_improvement", "rejected_by_checks", "no_candidate", "not_reached")
SAVINGS_BASES = ("measured", "estimated", "unknown")
ASSISTANCE_SOURCES = ("documentation", "maintainer", "ai_assistant", "other")
METHOD_SCHEMA = "agentloop.method_result/v1"
OUTCOMES = ("accepted", "rejected", "abandoned", "in_progress")
METHOD_KINDS = ("no_optimization", "heuristic_ranking", "manual", "agentloop_pass")
_ID = re.compile(r"^[A-Za-z0-9_.:-]{1,64}$")
_FORBIDDEN = {"name", "email", "phone", "address", "company", "github", "username"}
_CONTACT = re.compile(r"[^\s@]+@[^\s@]+\.[A-Za-z]{2,}|https?://", re.IGNORECASE)


class RecordError(ValueError):
    """A record is malformed or contains fields it must not."""


@overload
def _time(value: Any, label: str, *, optional: Literal[False] = False) -> datetime: ...
@overload
def _time(value: Any, label: str, *, optional: bool) -> datetime | None: ...
def _time(value: Any, label: str, *, optional: bool = False) -> datetime | None:
    if value is None and optional:
        return None
    if not isinstance(value, str):
        raise RecordError(f"{label} must be an ISO timestamp")
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        raise RecordError(f"{label} must be an ISO timestamp") from None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)


def _identifier(value: Any, label: str) -> str:
    if not isinstance(value, str) or not _ID.fullmatch(value):
        raise RecordError(f"{label} must be a short identifier (letters, digits, _.:-)")
    return value


def _check_public_fields(value: Any, depth: int = 0) -> None:
    if depth > 8:
        raise RecordError("pilot records exceed the supported nesting depth")
    if isinstance(value, str):
        if _CONTACT.search(value):
            raise RecordError("pilot records must not contain email addresses or links")
    elif isinstance(value, Mapping):
        for key, item in value.items():
            if not isinstance(key, str):
                raise RecordError("pilot record field names must be strings")
            if key.lower() in _FORBIDDEN:
                raise RecordError("pilot records must not contain personal fields")
            _check_public_fields(key, depth + 1)
            _check_public_fields(item, depth + 1)
    elif isinstance(value, list):
        for item in value:
            _check_public_fields(item, depth + 1)
    elif value is not None and not isinstance(value, bool) and not _finite_number(value):
        raise RecordError("pilot record values must contain finite JSON data")


def _finite_number(value: Any) -> bool:
    if isinstance(value, bool) or not isinstance(value, int | float):
        return False
    try:
        return math.isfinite(value)
    except OverflowError:
        return False


def _choice(record: Mapping[str, Any], key: str, allowed: Sequence[str]) -> Any:
    value = record.get(key)
    if value not in allowed:
        raise RecordError(f"{key} must be one of {', '.join(allowed)}")
    return value


def _validate_v2(record: Mapping[str, Any], outcome: Any) -> None:
    """The fields a version 2 record adds, and how they must agree."""
    if record.get("participant_kind") is None:
        raise RecordError("participant_kind is required in version 2")
    if record.get("retention_permission") is not True:
        raise RecordError("retention_permission must be true: keep only records you may retain")
    owner = _choice(record, "application_owner", APPLICATION_OWNERS)
    _choice(record, "installation", INSTALLATIONS)
    _choice(record, "workflow", WORKFLOWS)
    verified = _choice(record, "verified_outcome", VERIFIED_OUTCOMES)
    _choice(record, "continued_use", ("yes", "no", "unknown"))
    checks = record.get("quality_checks")
    names = ("owner_defined", "frozen_before_candidate", "held_out_separate")
    if not isinstance(checks, Mapping) or any(type(checks.get(n)) is not bool for n in names):
        raise RecordError(f"quality_checks needs true or false for {', '.join(names)}")
    savings = record.get("savings")
    if not isinstance(savings, Mapping) or savings.get("basis") not in SAVINGS_BASES:
        raise RecordError(f"savings needs a basis: {', '.join(SAVINGS_BASES)}")
    for key in ("runtime_pct", "cost_pct"):
        value = savings.get(key)
        if value is not None and not _finite_number(value):
            raise RecordError(f"savings.{key} must be a finite number or null")
        if savings["basis"] == "unknown" and value is not None:
            raise RecordError("unknown savings can't have a value")
    if savings["basis"] == "measured" and verified not in {
        "verified_improvement",
        "rejected_by_checks",
    }:
        raise RecordError("measured savings need a candidate that was measured")
    failures = record.get("setup_failures", [])
    if not isinstance(failures, list):
        raise RecordError("setup_failures must be a list")
    for item in failures:
        if not isinstance(item, Mapping) or not isinstance(item.get("detail"), str):
            raise RecordError("each setup failure needs a step and a detail")
        _identifier(item.get("step"), "setup failure step")
    for item in record.get("assistance", []):
        if not isinstance(item, Mapping) or not isinstance(item.get("detail"), str):
            raise RecordError("in version 2, assistance items are {step, source, detail}")
        _identifier(item.get("step"), "assistance step")
        _choice(item, "source", ASSISTANCE_SOURCES)
    if outcome == "abandoned":
        _identifier(record.get("abandoned_at"), "abandoned_at (the step where it stopped)")
    if outcome == "accepted":
        if verified != "verified_improvement":
            raise RecordError("an accepted outcome needs verified_outcome verified_improvement")
        if not all(checks[n] for n in names):
            raise RecordError("an accepted change needs owner-defined, frozen, held-out checks")
    if outcome == "rejected" and verified not in {"rejected_by_checks", "no_candidate"}:
        raise RecordError(
            "a rejected outcome needs verified_outcome rejected_by_checks or no_candidate"
        )
    if outcome in {"abandoned", "in_progress"} and verified == "verified_improvement":
        raise RecordError("only an accepted outcome can be a verified improvement")
    if owner == "participant" and record["participant_kind"] != "independent_developer":
        raise RecordError("application_owner participant is for independent developers' own apps")
    _check_public_fields(record)


def validate_pilot_record(record: Mapping[str, Any]) -> dict[str, Any]:
    """Check one pilot record and return it with derived minutes."""
    if not isinstance(record, Mapping):
        raise RecordError("a pilot record must be a mapping")
    personal = sorted(_FORBIDDEN & {str(key).lower() for key in record})
    if personal:
        raise RecordError(f"pilot records must not contain personal fields: {personal}")
    if record.get("schema") not in (PILOT_SCHEMA, PILOT_SCHEMA_V2):
        raise RecordError(f"schema must be {PILOT_SCHEMA} or {PILOT_SCHEMA_V2}")
    _identifier(record.get("participant"), "participant")
    consent = record.get("consent_ref")
    if not isinstance(consent, str) or not consent.strip():
        raise RecordError("consent_ref is required: record where consent is documented")
    _identifier(record.get("application_category"), "application_category")
    if not isinstance(record.get("agentloop_version"), str):
        raise RecordError("agentloop_version is required")
    started = _time(record.get("started_at"), "started_at")
    milestones: dict[str, datetime | None] = {}
    for key in ("first_valid_trace_at", "first_useful_finding_at", "outcome_at"):
        moment = _time(record.get(key), key, optional=True)
        if moment is not None and moment < started:
            raise RecordError(f"{key} is before started_at")
        milestones[key] = moment
    first_trace = milestones["first_valid_trace_at"]
    first_finding = milestones["first_useful_finding_at"]
    if first_trace is not None and first_finding is not None and first_finding < first_trace:
        raise RecordError("first_useful_finding_at is before first_valid_trace_at")
    outcome = record.get("outcome")
    if outcome not in OUTCOMES:
        raise RecordError(f"outcome must be one of {', '.join(OUTCOMES)}")
    if outcome in {"accepted", "rejected"} and milestones["outcome_at"] is None:
        raise RecordError("an accepted or rejected outcome needs outcome_at")
    for key in ("failed_steps", "assistance"):
        value = record.get(key, [])
        if not isinstance(value, list) or not all(
            isinstance(item, str) or (key == "assistance" and isinstance(item, Mapping))
            for item in value
        ):
            raise RecordError(f"{key} must be a list of short descriptions")
    effort = record.get("effort_minutes")
    if effort is not None and (not _finite_number(effort) or effort < 0):
        raise RecordError("effort_minutes must be a finite non-negative number")

    kind = record.get("participant_kind")
    if kind is not None and kind not in PARTICIPANT_KINDS:
        raise RecordError(f"participant_kind must be one of {', '.join(PARTICIPANT_KINDS)}")
    if record["schema"] == PILOT_SCHEMA_V2:
        _validate_v2(record, outcome)
        completed_at = milestones["outcome_at"]
        if outcome == "in_progress" and completed_at is not None:
            raise RecordError("an in-progress pilot cannot have outcome_at")
        if completed_at is not None and any(
            moment is not None and completed_at < moment for moment in (first_trace, first_finding)
        ):
            raise RecordError("outcome_at is before a recorded pilot milestone")

    def minutes(key: str) -> float | None:
        moment = milestones[key]
        return None if moment is None else round((moment - started).total_seconds() / 60, 2)

    return {
        **dict(record),
        "minutes_to_first_valid_trace": minutes("first_valid_trace_at"),
        "minutes_to_first_useful_finding": minutes("first_useful_finding_at"),
        "minutes_to_outcome": minutes("outcome_at"),
    }


def summarize_pilot(records: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    """Medians and rates over validated records, each with its denominator."""
    checked = [validate_pilot_record(record) for record in records]
    participants = [r["participant"] for r in checked]
    if len(participants) != len(set(participants)):
        raise RecordError("each participant may appear once per summary")

    def median_of(key):
        values = [r[key] for r in checked if r[key] is not None]
        return {
            "median": round(statistics.median(values), 2) if values else None,
            "reached": len(values),
            "of": len(checked),
        }

    outcomes = {outcome: sum(1 for r in checked if r["outcome"] == outcome) for outcome in OUTCOMES}
    decided = outcomes["accepted"] + outcomes["rejected"]
    return {
        "schema": PILOT_SCHEMA,
        "participants": len(checked),
        "first_valid_trace": median_of("minutes_to_first_valid_trace"),
        "first_useful_finding": median_of("minutes_to_first_useful_finding"),
        "outcome": median_of("minutes_to_outcome"),
        "outcomes": outcomes,
        "acceptance_rate": {
            "value": round(outcomes["accepted"] / decided, 4) if decided else None,
            "accepted": outcomes["accepted"],
            "of_decided": decided,
        },
        "needed_assistance": sum(1 for r in checked if r.get("assistance")),
        "with_failed_steps": sum(1 for r in checked if r.get("failed_steps")),
        "limits": "Small consenting pilot; not a population estimate.",
    }


def validate_method_result(row: Mapping[str, Any]) -> dict[str, Any]:
    if not isinstance(row, Mapping) or row.get("schema") != METHOD_SCHEMA:
        raise RecordError(f"each method result needs schema {METHOD_SCHEMA}")
    _identifier(row.get("workload"), "workload")
    _identifier(row.get("method"), "method")
    if row.get("method_kind") not in METHOD_KINDS:
        raise RecordError(f"method_kind must be one of {', '.join(METHOD_KINDS)}")
    if row.get("split") not in {"development", "held_out"}:
        raise RecordError("split must be 'development' or 'held_out'")
    if not isinstance(row.get("negative_control"), bool):
        raise RecordError("negative_control must be true or false")
    if row.get("quality_source") not in {"independent", "self_reported"}:
        raise RecordError("quality_source must be 'independent' or 'self_reported'")
    for key in ("quality", "runtime_ms", "cost_usd"):
        value = row.get(key)
        if value is not None and (
            isinstance(value, bool) or not isinstance(value, int | float) or value < 0
        ):
            raise RecordError(f"{key} must be a non-negative number or null")
    if row.get("quality") is None:
        raise RecordError("quality is required")
    return dict(row)


def compare_methods(rows: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    """Compare each method with ``no_optimization`` on held-out workloads.

    Only held-out rows count. A method's gain on a workload is the baseline's
    runtime minus its own; a quality drop below the baseline is a regression.
    Negative-control workloads, where nothing should improve, are reported
    separately: a method that "improves" them points to measurement noise or
    leakage. Rows whose quality was self-reported are counted but not scored.
    """
    checked = [validate_method_result(row) for row in rows]
    keys = [(r["workload"], r["method"]) for r in checked if r["split"] == "held_out"]
    if len(keys) != len(set(keys)):
        raise RecordError("each method may have one held-out result per workload")
    held = [r for r in checked if r["split"] == "held_out" and r["quality_source"] == "independent"]
    baseline = {r["workload"]: r for r in held if r["method_kind"] == "no_optimization"}
    methods = sorted({r["method"] for r in held if r["method_kind"] != "no_optimization"})
    report = []
    for method in methods:
        mine = [r for r in held if r["method"] == method]
        compared = [(r, baseline[r["workload"]]) for r in mine if r["workload"] in baseline]
        regular = [(r, b) for r, b in compared if not r["negative_control"]]
        controls = [(r, b) for r, b in compared if r["negative_control"]]
        gains = [
            b["runtime_ms"] - r["runtime_ms"]
            for r, b in regular
            if r["runtime_ms"] is not None and b["runtime_ms"] is not None
        ]
        report.append(
            {
                "method": method,
                "method_kind": mine[0]["method_kind"],
                "workloads": len(regular),
                "without_baseline": len(mine) - len(compared),
                "quality_regressions": sum(1 for r, b in regular if r["quality"] < b["quality"]),
                "median_runtime_gain_ms": round(statistics.median(gains), 3) if gains else None,
                "runtime_known": len(gains),
                "cost_known": sum(
                    1 for r, b in regular if r["cost_usd"] is not None and b["cost_usd"] is not None
                ),
                "negative_controls": len(controls),
                "negative_controls_improved": sum(
                    1
                    for r, b in controls
                    if r["runtime_ms"] is not None
                    and b["runtime_ms"] is not None
                    and r["runtime_ms"] < b["runtime_ms"]
                ),
            }
        )
    return {
        "schema": METHOD_SCHEMA,
        "held_out_workloads": len(baseline),
        "self_reported_rows_excluded": sum(
            1 for r in checked if r["split"] == "held_out" and r["quality_source"] != "independent"
        ),
        "development_rows_excluded": sum(1 for r in checked if r["split"] == "development"),
        "methods": report,
    }


def _kind(record: Mapping[str, Any]) -> str:
    if (
        record["schema"] == PILOT_SCHEMA
        and record.get("participant_kind") == "independent_developer"
    ):
        return "unspecified"
    return str(record.get("participant_kind") or "unspecified")


def pilot_cohort_report(records: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    """Each kind of participant reported separately, with denominators.

    Only ``independent_developer`` records count as independent adoption.
    Maintainer-run, AI-run and unspecified pilots get their own summaries and
    are never pooled with them. ``goal`` says whether an externally owned
    application has completed the workflow: an independent developer's own
    application, with a fresh install and a guided or session run using frozen
    owner-defined held-out checks, ending in a checked outcome. With no
    independent developer, ``gap`` says so.
    """
    checked = [validate_pilot_record(record) for record in records]
    summarize_pilot(checked)  # refuses duplicate participants
    kinds = sorted({_kind(r) for r in checked})
    categories = {k: summarize_pilot([r for r in checked if _kind(r) == k]) for k in kinds}
    v2 = [r for r in checked if _kind(r) == "independent_developer"]

    def count(key: str, values: Sequence[str]) -> dict[str, int]:
        return {value: sum(1 for r in v2 if r.get(key) == value) for value in values}

    external = [r for r in v2 if r["application_owner"] == "participant"]
    completed = [
        r for r in external
        if r["outcome"] in {"accepted", "rejected"}
        and r["installation"] == "fresh_package"
        and r["workflow"] in {"guided", "session"}
        and r["first_valid_trace_at"] is not None
        and r["verified_outcome"] in {"verified_improvement", "rejected_by_checks"}
        and all(r["quality_checks"][name] for name in
                ("owner_defined", "frozen_before_candidate", "held_out_separate"))
    ]  # fmt: skip
    friction: dict[str, int] = {}
    for r in v2:
        steps = {item["step"] for item in r.get("setup_failures", [])}
        steps |= {item["step"] for item in r.get("assistance", [])}
        if r["outcome"] == "abandoned":
            steps.add(r["abandoned_at"])
        for step in steps:
            friction[step] = friction.get(step, 0) + 1
    report: dict[str, Any] = {
        "schema": COHORT_SCHEMA,
        "records": len(checked),
        "by_kind": {k: sum(1 for r in checked if _kind(r) == k) for k in kinds},
        "categories": categories,
        "independent": {
            "participants": len(v2),
            "version_2_records": len(v2),
            "externally_owned": len(external),
            "completed_workflow": len(completed),
            "verified_outcomes": count("verified_outcome", VERIFIED_OUTCOMES),
            "savings_basis": {b: sum(1 for r in v2 if r["savings"]["basis"] == b) for b in SAVINGS_BASES},
            "measured_runtime_pct": [r["savings"]["runtime_pct"] for r in v2
                                     if r["savings"]["basis"] == "measured"
                                     and r["savings"].get("runtime_pct") is not None],
            "continued_use": count("continued_use", ("yes", "no", "unknown")),
            "assistance_sources": {s: sum(1 for r in v2 for item in r.get("assistance", [])
                                          if item["source"] == s) for s in ASSISTANCE_SOURCES},
            "friction_by_step": dict(sorted(friction.items(), key=lambda kv: (-kv[1], kv[0]))),
        },
        "goal": {
            "externally_owned_application_completed": bool(completed),
            "status": "met" if completed else "open",
        },
        "limits": "A small consenting cohort, not a population estimate. Kinds are never pooled.",
    }  # fmt: skip
    if not v2:
        report["gap"] = (
            "No independent developer has taken part. The records here are maintainer-run, "
            "AI-run or unspecified, so independent adoption is unmeasured."
        )
    return report


def main(argv: Sequence[str] | None = None) -> int:
    """``python -m agentloop.pilot_records report RECORD.json ...`` prints the cohort report."""
    import argparse
    import json
    from pathlib import Path

    from agentloop.interoperability.validation import ImportLimits, parse_json_bytes

    parser = argparse.ArgumentParser(prog="python -m agentloop.pilot_records")
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("report", help="report pilot records by kind of participant").add_argument(
        "records", nargs="*"
    )
    sub.add_parser("check", help="validate pilot records").add_argument("records", nargs="+")
    args = parser.parse_args(argv)
    try:
        limits = ImportLimits()
        records = []
        for path in args.records:
            with Path(path).open("rb") as stream:
                records.append(parse_json_bytes(stream.read(limits.max_json_bytes + 1), limits))
        if args.command == "check":
            for path, record in zip(args.records, records, strict=True):
                validate_pilot_record(record)
                print(f"ok {path}")
            return 0
        print(json.dumps(pilot_cohort_report(records), indent=2, allow_nan=False))
    except (OSError, ValueError) as error:
        print(f"error: {error}")
        return 1
    return 0


__all__ = [
    "APPLICATION_OWNERS",
    "ASSISTANCE_SOURCES",
    "COHORT_SCHEMA",
    "INSTALLATIONS",
    "METHOD_KINDS",
    "METHOD_SCHEMA",
    "OUTCOMES",
    "PARTICIPANT_KINDS",
    "PILOT_SCHEMA",
    "PILOT_SCHEMA_V2",
    "SAVINGS_BASES",
    "VERIFIED_OUTCOMES",
    "WORKFLOWS",
    "RecordError",
    "compare_methods",
    "pilot_cohort_report",
    "summarize_pilot",
    "validate_method_result",
    "validate_pilot_record",
]


if __name__ == "__main__":
    raise SystemExit(main())
