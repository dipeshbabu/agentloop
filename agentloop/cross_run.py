"""Task-conditioned execution evidence across runs (issue #443).

Content fingerprints (:mod:`agentloop.content_fingerprints`) show equality
inside one trace: a check that handed its draft back unchanged, a retrieval
that found nothing new. One trace can't say whether that holds for a workload.
This module compares many runs without comparing their content:

1. :func:`execution_signature` reduces one trace to a sanitized summary. The
   summary holds declared roles, structure, measurements, and, per role, what
   the trace's own fingerprints showed: ``no_change``, ``changed``,
   ``unknown`` or ``absent``. It never holds text, digests, fingerprint
   scopes, span ids or the run's output. Task features are short labels the
   host declares.
2. :func:`analyze_cohorts` groups signatures into cohorts by workload, model,
   framework and agent version. Within a cohort it counts tasks, not runs, and
   reports per role how often the role changed anything, with a Wilson
   interval. It abstains on sparse, incompatible, poorly covered or drifting
   cohorts, and conditions on task features the host names.
3. :func:`attach_measurements` adds paired intervention results that the host
   measured, and :func:`evaluate_findings` scores findings against
   independent labels while refusing labels measured on the discovery tasks.

The four kinds of evidence stay apart:

* ``observed_equality``: digests in one trace were equal. A fact about the
  values, not about whether the step mattered.
* ``semantic_similarity`` and ``judged_contribution``: a judge's opinion,
  from :mod:`agentloop.semantic_waste` investigations the host ran and
  consented to.
* ``measured_effect``: a paired intervention the host ran and scored.

No finding authorizes anything. ``authorizes`` is always empty and
``next_step`` is always ``paired_intervention``: a finding is a hypothesis
about one workload, never permission to cache, schedule, skip a stage or
change runtime control. The analysis fits nothing and activates nothing;
:func:`calibration_observations` only formats measured findings as rows for
:func:`agentloop.conditioned_calibration.fit`, which the host may run and
must approve.
"""

from __future__ import annotations

import hashlib
import json
import math
import re
import statistics
from collections import Counter, defaultdict
from collections.abc import Iterable, Mapping, Sequence
from typing import Any

from agentloop.content_capture import ROLES as CAPTURE_ROLES
from agentloop.content_capture import coverage
from agentloop.content_fingerprints import read_content

SIGNATURE_SCHEMA = "agentloop.execution_signature/v1"
ANALYSIS_SCHEMA = "agentloop.cross_run/v1"
COHORT_FIELDS = ("workload", "model", "framework", "version")
DEFAULT_STRATA = COHORT_FIELDS
ROLES = tuple(sorted(CAPTURE_ROLES))
OUTCOMES = ("no_change", "changed", "unknown", "absent")
EVIDENCE_KINDS = (
    "observed_equality",
    "semantic_similarity",
    "judged_contribution",
    "measured_effect",
)
#: Statuses that withhold a finding for a reason other than the evidence itself.
ABSTENTIONS = (
    "incompatible",
    "no_evidence",
    "insufficient_coverage",
    "sparse",
    "drifted",
    "heterogeneous",
    "disagreement",
)
DEFAULTS: dict[str, Any] = {
    "min_tasks": 12,
    "max_change_rate": 0.25,
    "max_unknown_share": 0.2,
    "max_drift": 0.25,
    "max_disagreement_share": 0.1,
}
_Z = 1.959963984540054  # two-sided 95%
_LABEL = re.compile(r"[A-Za-z0-9_.:/@+-]{1,64}\Z")
_JUDGED = {
    "low_contribution": ("judged_contribution", "judged_low_contribution"),
    "semantic_redundancy": ("semantic_similarity", "judged_semantic_redundancy"),
}
_OBSERVED = {
    "check": "stage_rarely_changes_output",
    "rewrite": "stage_rarely_changes_output",
    "rephrase": "stage_rarely_changes_output",
    "retrieve": "retrieval_rarely_adds_results",
}
_VALIDATION = (
    "Run a paired intervention without the step on tasks the finding was not derived from, "
    "score it with an independent task scorer, and keep the change only if no task gets worse."
)


class CrossRunError(ValueError):
    """A signature, setting or measurement is malformed."""


# Signatures -----------------------------------------------------------------------------


def _label(value: Any, what: str) -> str:
    if not isinstance(value, str) or not _LABEL.fullmatch(value):
        raise CrossRunError(f"{what} must be 1-64 characters of letters, digits and _.:/@+-")
    return value


def _feature(value: Any, what: str) -> Any:
    if isinstance(value, bool) or value is None:
        return value
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        if not math.isfinite(value):
            raise CrossRunError(f"{what} must be finite")
        return value
    return _label(value, what)


def task_key(task_id: str) -> str:
    """A pseudonym for a task id. It hides the id from casual readers, not from guessing."""
    if not isinstance(task_id, str) or not task_id:
        raise CrossRunError("task_id must be a nonempty string")
    return hashlib.sha256(("agentloop.task:" + task_id).encode("utf-8")).hexdigest()[:16]


def _declarations(roles: Mapping[str, Any]) -> dict[str, dict[str, Any]]:
    if not isinstance(roles, Mapping) or not roles:
        raise CrossRunError("roles must map at least one span name to a role")
    result = {}
    for name, value in roles.items():
        if not isinstance(name, str) or not 0 < len(name) <= 128 or not name.isprintable():
            raise CrossRunError("span names in roles must be printable, 1-128 characters")
        declared = {"role": value} if isinstance(value, str) else value
        if not isinstance(declared, Mapping) or not set(declared) <= {"role", "required"}:
            raise CrossRunError(f"roles[{name!r}] must be a role or {{'role', 'required'}}")
        role = declared.get("role")
        if role not in ROLES:
            raise CrossRunError(f"roles[{name!r}] must be one of {', '.join(ROLES)}")
        required = declared.get("required", False)
        if type(required) is not bool:
            raise CrossRunError(f"roles[{name!r}]['required'] must be a boolean")
        result[name] = {"role": role, "required": required}
    return result


def _digest(value: Any) -> str:
    text = json.dumps(value, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(text.encode("utf-8")).hexdigest()[:16]


def _calls(trace: Any, names: set[str]) -> list[Any]:
    return [e for e in trace.events if e.name in names and e.event_type != "retry"]


def _equality(role: str, calls: list[Any]) -> tuple[str, bool]:
    """One trace's outcome for a role, and whether any record marked it required."""
    records = [
        (call, read_content(call.metadata) if call.status == "ok" else None) for call in calls
    ]
    required = any(record is not None and record["required"] for _, record in records)
    if not calls:
        return "absent", required
    if role != "retrieve":
        if any(
            record is None or "output" not in record or "input" not in record
            for _, record in records
        ):
            known = [r for _, r in records if r is not None and "input" in r and "output" in r]
            if any(r["output"]["digest"] != r["input"]["digest"] for r in known):
                return "changed", required
            return "unknown", required
        if any(r is not None and r["output"]["digest"] != r["input"]["digest"] for _, r in records):
            return "changed", required
        return "no_change", required
    # Retrieval: later calls under the same parent, compared with what earlier ones returned.
    groups: dict[Any, list[tuple[Any, Any]]] = defaultdict(list)
    for call, record in records:
        groups[call.parent_id].append((call, record))
    outcomes = []
    for members in groups.values():
        members.sort(key=lambda item: (item[0].started_at, item[0].event_id))
        if len(members) < 2:
            continue
        scope: str | None = None
        seen: set[str] = set()
        for index, (_, record) in enumerate(members):
            items = None if record is None else record.get("output", {}).get("items")
            if record is None or items is None or (scope is not None and record["scope"] != scope):
                outcomes.append("unknown")
                break
            scope = record["scope"]
            if index:
                outcomes.append("no_change" if set(items) <= seen else "changed")
            seen.update(items)
            seen.add(record["output"]["digest"])
    if not outcomes:
        return "absent", required
    if "changed" in outcomes:
        return "changed", required
    return ("unknown" if "unknown" in outcomes else "no_change"), required


def _depth(trace: Any) -> int:
    parents = {e.event_id: e.parent_id for e in trace.events}
    deepest = 0
    for event in trace.events:
        depth, node, guard = 0, event.parent_id, 0
        while node is not None and guard < 256:
            depth, node, guard = depth + 1, parents.get(node), guard + 1
        deepest = max(deepest, depth)
    return deepest


def _judgments(trace: Any, roles: dict[str, dict[str, Any]]) -> dict[str, dict[str, str]]:
    from agentloop.semantic_waste import read_semantic_waste

    evidence = read_semantic_waste(trace)
    if not evidence or evidence["status"] in {"invalid", "unsupported"}:
        return {}
    names = {e.event_id: e.name for e in trace.events}
    seen: dict[tuple[str, str], set[str]] = defaultdict(set)
    for case in evidence["cases"]:
        family = case["definition"]["family"]
        if family not in _JUDGED:
            continue
        targets = {names.get(span) for span in case["definition"]["target_spans"]}
        found = {roles[name]["role"] for name in targets if name in roles}
        if len(found) != 1:
            continue
        status = case["status"]
        seen[(found.pop(), family)].add(
            status if status in {"supported", "not_supported", "disagreement"} else "unknown"
        )
    result: dict[str, dict[str, str]] = defaultdict(dict)
    for (role, family), statuses in seen.items():
        if "disagreement" in statuses or {"supported", "not_supported"} <= statuses:
            value = "disagreement"
        elif statuses == {"supported"}:
            value = "supported"
        elif statuses == {"not_supported"}:
            value = "not_supported"
        else:
            value = "unknown"
        result[role][family] = value
    return dict(result)


def execution_signature(
    trace: Any,
    *,
    roles: Mapping[str, Any],
    task_id: str,
    workload: str,
    model: str | None = None,
    framework: str | None = None,
    version: str | None = None,
    features: Mapping[str, Any] | None = None,
    judgments: bool = False,
) -> dict[str, Any]:
    """Reduce one trace to a sanitized, comparable summary.

    ``roles`` maps span names to a content-capture role (``check``,
    ``rewrite``, ``rephrase``, ``retrieve``), or to ``{"role": ...,
    "required": True}`` for a step that must run, such as a mandated check.
    A step whose content record says ``required`` counts as required too.
    ``features`` are task labels the host declares, such as a task type or a
    size bucket: booleans, numbers or short labels, never prose.
    ``judgments=True`` includes the outcomes of the trace's semantic
    investigations, which the host ran with approved summaries.

    ``model`` defaults to the most common model among the trace's model calls,
    ``framework`` and ``version`` to ``trace.metadata["framework"]`` and
    ``["agent_version"]``, else ``"unknown"``.
    """
    declared = _declarations(roles)
    if type(judgments) is not bool:
        raise CrossRunError("judgments must be a boolean")
    cleaned: dict[str, Any] = {}
    for key, value in (features or {}).items():
        cleaned[_label(key, "a feature name")] = _feature(value, f"feature {key!r}")
    if len(cleaned) > 16:
        raise CrossRunError("declare at most 16 task features")
    metadata = getattr(trace, "metadata", None) or {}
    models = Counter(e.model for e in trace.events if e.event_type == "model_call" and e.model)
    cohort = {
        "workload": _label(workload, "workload"),
        "model": _label(model or (models.most_common(1)[0][0] if models else "unknown"), "model"),
        "framework": _label(framework or str(metadata.get("framework") or "unknown"), "framework"),
        "version": _label(version or str(metadata.get("agent_version") or "unknown"), "version"),
    }
    by_role: dict[str, set[str]] = defaultdict(set)
    for name, item in declared.items():
        by_role[item["role"]].add(name)
    elapsed = trace.elapsed_ms if isinstance(trace.elapsed_ms, int | float) else None
    role_rows = {}
    for role, names in sorted(by_role.items()):
        calls = _calls(trace, names)
        outcome, recorded_required = _equality(role, calls)
        duration = sum(
            float(c.duration_ms or 0)
            for c in calls
            if c.parent_id not in {x.event_id for x in calls}
        )
        role_rows[role] = {
            "span_names": sorted(names),
            "outcome": outcome,
            "required": recorded_required or any(declared[n]["required"] for n in names),
            "calls": len(calls),
            "failed": sum(1 for c in calls if c.status != "ok"),
            "duration_ms": round(duration, 3),
            "time_share": round(duration / elapsed, 6) if elapsed else None,
        }
    ordered = sorted(
        (e for e in trace.events if e.name in declared and e.event_type != "retry"),
        key=lambda e: (e.started_at, e.event_id),
    )
    sequence: list[str] = []
    for event in ordered:
        role = declared[event.name]["role"]
        if not sequence or sequence[-1] != role:
            sequence.append(role)
    model_calls = [e for e in trace.events if e.event_type == "model_call"]
    captured = coverage(trace)
    signature: dict[str, Any] = {
        "schema": SIGNATURE_SCHEMA,
        "cohort": cohort,
        "task": task_key(task_id),
        "features": cleaned,
        "declarations": _digest(declared),
        "observed_at": str(getattr(trace, "started_at", "") or ""),
        "status": "ok"
        if all(e.status == "ok" for e in trace.events if e.event_type != "retry")
        else "failed",
        "roles": role_rows,
        "structure": {
            "spans": sum(1 for e in trace.events if e.event_type != "retry"),
            "model_calls": len(model_calls),
            "tool_calls": sum(1 for e in trace.events if e.event_type == "tool_call"),
            "retries": sum(1 for e in trace.events if e.event_type == "retry"),
            "depth": _depth(trace),
            "role_sequence": sequence[:32],
        },
        "measurements": {
            "elapsed_ms": round(float(elapsed), 3) if elapsed is not None else None,
            "input_tokens": sum(int(e.input_tokens or 0) for e in model_calls),
            "output_tokens": sum(int(e.output_tokens or 0) for e in model_calls),
        },
        "capture": None
        if captured is None
        else {
            "captured": int(captured.get("captured", 0)),
            "skipped": sum(int(v) for v in (captured.get("skipped") or {}).values()),
        },
    }
    if judgments:
        signature["judgments"] = _judgments(trace, declared)
    return signature


def _check(signature: Any, index: int) -> None:
    if not isinstance(signature, Mapping) or signature.get("schema") != SIGNATURE_SCHEMA:
        raise CrossRunError(f"signature {index} is not an {SIGNATURE_SCHEMA} record")
    cohort = signature.get("cohort")
    if not isinstance(cohort, Mapping) or set(cohort) != set(COHORT_FIELDS):
        raise CrossRunError(f"signature {index} has a malformed cohort")
    for field in COHORT_FIELDS:
        _label(cohort[field], f"signature {index} cohort {field}")
    if not isinstance(signature.get("task"), str) or not isinstance(
        signature.get("roles"), Mapping
    ):
        raise CrossRunError(f"signature {index} needs a task key and roles")
    for role, row in signature["roles"].items():
        if role not in ROLES or not isinstance(row, Mapping) or row.get("outcome") not in OUTCOMES:
            raise CrossRunError(f"signature {index} has a malformed role {role!r}")
    if not isinstance(signature.get("features", {}), Mapping):
        raise CrossRunError(f"signature {index} has malformed features")


# Analysis -------------------------------------------------------------------------------


def wilson_interval(failures: int, total: int) -> list[float] | None:
    """The 95% Wilson score interval for ``failures`` out of ``total``."""
    if total <= 0:
        return None
    p = failures / total
    denominator = 1 + _Z**2 / total
    centre = (p + _Z**2 / (2 * total)) / denominator
    margin = _Z * math.sqrt(p * (1 - p) / total + _Z**2 / (4 * total**2)) / denominator
    return [round(max(0.0, centre - margin), 6), round(min(1.0, centre + margin), 6)]


def _task_outcomes(rows: list[Mapping[str, Any]], role: str) -> dict[str, dict[str, Any]]:
    """Combine repetitions of a task: any change wins, then any unknown."""
    tasks: dict[str, dict[str, Any]] = {}
    for row in rows:
        item = row["roles"].get(role)
        outcome = item["outcome"] if item else "absent"
        entry = tasks.setdefault(
            row["task"],
            {"outcomes": set(), "observed_at": row.get("observed_at") or "", "shares": [],
             "durations": [], "required": False, "features": row.get("features", {}),
             "judged": defaultdict(set)},
        )  # fmt: skip
        entry["outcomes"].add(outcome)
        entry["observed_at"] = min(entry["observed_at"], row.get("observed_at") or "")
        if item:
            entry["required"] = entry["required"] or bool(item.get("required"))
            if item.get("time_share") is not None:
                entry["shares"].append(float(item["time_share"]))
            entry["durations"].append(float(item.get("duration_ms") or 0))
        for family, status in (row.get("judgments", {}).get(role) or {}).items():
            entry["judged"][family].add(status)
    for entry in tasks.values():
        found = entry["outcomes"]
        entry["outcome"] = (
            "changed" if "changed" in found
            else "unknown" if "unknown" in found
            else "absent" if found == {"absent"}
            else "no_change"
        )  # fmt: skip
    return tasks


def _counts(tasks: Mapping[str, Mapping[str, Any]]) -> dict[str, int]:
    counts = dict.fromkeys(OUTCOMES, 0)
    for entry in tasks.values():
        counts[entry["outcome"]] += 1
    return counts


def _judged(status_sets: Iterable[set[str]]) -> dict[str, int]:
    counts = {"supported": 0, "not_supported": 0, "disagreement": 0, "unknown": 0}
    for statuses in status_sets:
        if "disagreement" in statuses or {"supported", "not_supported"} <= statuses:
            counts["disagreement"] += 1
        elif statuses == {"supported"}:
            counts["supported"] += 1
        elif statuses == {"not_supported"}:
            counts["not_supported"] += 1
        else:
            counts["unknown"] += 1
    return counts


def _evaluate(counts: Mapping[str, int], settings: Mapping[str, Any]) -> dict[str, Any]:
    known = counts["no_change"] + counts["changed"]
    seen = known + counts["unknown"]
    result: dict[str, Any] = {
        "tasks": known,
        "changed": counts["changed"],
        "unknown": counts["unknown"],
        "change_rate": round(counts["changed"] / known, 6) if known else None,
        "change_interval": wilson_interval(counts["changed"], known),
    }
    if known == 0:
        result["status"] = "no_evidence"
    elif counts["unknown"] / seen > settings["max_unknown_share"]:
        result["status"] = "insufficient_coverage"
    elif known < settings["min_tasks"]:
        result["status"] = "sparse"
    elif result["change_interval"][1] > settings["max_change_rate"]:
        result["status"] = "changes_output"
    else:
        result["status"] = "supported"
    return result


def _drift(tasks: Mapping[str, Mapping[str, Any]], max_drift: float) -> dict[str, Any] | None:
    known = sorted(
        (entry["observed_at"], key, entry["outcome"])
        for key, entry in tasks.items()
        if entry["outcome"] in {"no_change", "changed"}
    )
    if len(known) < 8 or not all(item[0] for item in known):
        return None
    # The most recent quarter of tasks (at least 4) against the rest. Halves would dilute
    # a recent change until the pooled rate itself fails.
    recent = max(4, len(known) // 4)
    earlier, later = known[:-recent], known[-recent:]
    early = sum(1 for item in earlier if item[2] == "changed") / len(earlier)
    late = sum(1 for item in later if item[2] == "changed") / len(later)
    return {
        "earlier_tasks": len(earlier),
        "recent_tasks": len(later),
        "earlier_change_rate": round(early, 6),
        "recent_change_rate": round(late, 6),
        "drifted": late - early > max_drift,
    }


def _estimate(tasks: Mapping[str, Mapping[str, Any]]) -> dict[str, Any]:
    shares = [statistics.fmean(e["shares"]) for e in tasks.values() if e["shares"]]
    durations = [statistics.fmean(e["durations"]) for e in tasks.values() if e["durations"]]
    return {
        "basis": "estimate",
        "mean_time_share": round(statistics.fmean(shares), 6) if shares else None,
        "median_duration_ms": round(statistics.median(durations), 3) if durations else None,
        "note": "The role's recorded share of each run. Removing it may save less: other "
        "steps can slow down, and concurrency hides time.",
    }


def _finding(kind: str, evidence: str, cohort, condition, role, names, result, tasks):
    return {
        "finding": kind,
        "evidence_kind": evidence,
        "cohort": dict(cohort),
        "condition": dict(condition),
        "role": role,
        "span_names": sorted(names),
        "tasks": result["tasks"],
        "changed": result.get("changed"),
        "change_rate": result.get("change_rate"),
        "change_interval": result.get("change_interval"),
        "task_keys": sorted(tasks),
        "estimate": _estimate(tasks),
        "measured_effect": None,
        "outcome": "unmeasured",
        "authorizes": [],
        "next_step": "paired_intervention",
        "validation": _VALIDATION,
    }


def _role_analysis(cohort, role, names, rows, settings, condition_on):
    tasks = _task_outcomes(rows, role)
    counts = _counts(tasks)
    required = any(entry["required"] for entry in tasks.values())
    pooled = _evaluate(counts, settings)
    row: dict[str, Any] = {"role": role, "span_names": sorted(names), "counts": counts, **pooled}
    findings: list[dict[str, Any]] = []
    if required:
        row["status"] = "required"
        row["reason"] = "declared or recorded as required; never a finding"
        return row, findings
    drift = _drift(tasks, settings["max_drift"])
    row["drift"] = drift
    if pooled["status"] == "supported" and drift and drift["drifted"]:
        row["status"] = "drifted"
    conditions = []
    for feature in condition_on:
        values: dict[Any, dict[str, Any]] = defaultdict(dict)
        for key, entry in tasks.items():
            values[entry["features"].get(feature)][key] = entry
        for value, members in sorted(values.items(), key=lambda item: str(item[0])):
            sub = _evaluate(_counts(members), settings)
            conditions.append({"feature": feature, "value": value, **sub, "_tasks": members})
    tested = [c for c in conditions if c["status"] in {"supported", "changes_output"}]
    if row["status"] == "supported" and any(c["status"] == "changes_output" for c in tested):
        row["status"] = "heterogeneous"
    row["unchecked_conditions"] = [
        {"feature": c["feature"], "value": c["value"], "status": c["status"]}
        for c in conditions
        if c["status"] not in {"supported", "changes_output"}
    ]
    row["conditions"] = [{k: v for k, v in c.items() if k != "_tasks"} for c in conditions]
    kind = _OBSERVED[role]
    if row["status"] == "supported":
        findings.append(_finding(kind, "observed_equality", cohort, {}, role, names, pooled, tasks))
    elif row["status"] in {"heterogeneous", "changes_output"}:
        for c in conditions:
            if c["status"] == "supported":
                findings.append(_finding(kind, "observed_equality", cohort,
                                         {c["feature"]: c["value"]}, role, names, c, c["_tasks"]))  # fmt: skip
    # Judged evidence is kept and decided separately from observed equality.
    judged_rows = {}
    for family, (evidence, judged_kind) in _JUDGED.items():
        sets = [entry["judged"][family] for entry in tasks.values() if family in entry["judged"]]
        if not sets:
            continue
        judged = _judged(sets)
        decided = judged["supported"] + judged["not_supported"]
        result = _evaluate(
            {"no_change": judged["supported"], "changed": judged["not_supported"],
             "unknown": judged["unknown"], "absent": 0}, settings,
        )  # fmt: skip
        status = result["status"]
        if judged["disagreement"] / len(sets) > settings["max_disagreement_share"]:
            status = "disagreement"
        judged_rows[family] = {
            "evidence_kind": evidence,
            **judged,
            "tasks": decided,
            "not_supported_interval": result["change_interval"],
            "status": status,
        }
        if status == "supported":
            judged_tasks = {k: e for k, e in tasks.items() if family in e["judged"]}
            item = _finding(judged_kind, evidence, cohort, {}, role, names, result, judged_tasks)
            item["changed"] = None
            item["change_rate"] = None
            item["change_interval"] = None
            item["judged"] = {
                "supported": judged["supported"],
                "not_supported_interval": result["change_interval"],
            }
            findings.append(item)
    if judged_rows:
        row["judged"] = judged_rows
    return row, findings


def analyze_cohorts(
    signatures: Sequence[Mapping[str, Any]],
    *,
    strata: Sequence[str] = DEFAULT_STRATA,
    condition_on: Sequence[str] = (),
    min_tasks: int = DEFAULTS["min_tasks"],
    max_change_rate: float = DEFAULTS["max_change_rate"],
    max_unknown_share: float = DEFAULTS["max_unknown_share"],
    max_drift: float = DEFAULTS["max_drift"],
    max_disagreement_share: float = DEFAULTS["max_disagreement_share"],
) -> dict[str, Any]:
    """Group signatures into cohorts and report per-role evidence and findings.

    A role yields an ``observed_equality`` finding when, across at least
    ``min_tasks`` tasks, the upper end of the 95% Wilson interval of its
    change rate is at most ``max_change_rate``. Repetitions of a task count
    once, and a change in any repetition counts as a change. A role abstains
    when it is required, sparse, poorly covered (more than
    ``max_unknown_share`` of tasks unknown), drifting (the most recent quarter of
    tasks changed more often than the rest by more than ``max_drift``), or
    heterogeneous (it holds pooled but fails in a ``condition_on`` subgroup
    that has enough tasks). A subgroup that passes on its own yields a
    finding for that condition only.
    """
    if not isinstance(signatures, list | tuple):
        raise CrossRunError("signatures must be a sequence")
    for index, signature in enumerate(signatures):
        _check(signature, index)
    strata = tuple(strata)
    if not strata or not set(strata) <= set(COHORT_FIELDS) or len(set(strata)) != len(strata):
        raise CrossRunError(f"strata must be distinct fields from {', '.join(COHORT_FIELDS)}")
    if "workload" not in strata:
        raise CrossRunError("strata must include workload")
    condition_on = tuple(_label(f, "a condition feature") for f in condition_on)
    if type(min_tasks) is not int or min_tasks < 2:
        raise CrossRunError("min_tasks must be an integer of at least 2")
    settings: dict[str, Any] = {"min_tasks": min_tasks}
    for name, value in (("max_change_rate", max_change_rate), ("max_unknown_share", max_unknown_share),
                        ("max_drift", max_drift), ("max_disagreement_share", max_disagreement_share)):  # fmt: skip
        if isinstance(value, bool) or not isinstance(value, int | float) or not 0 <= value <= 1:
            raise CrossRunError(f"{name} must be a number from 0 to 1")
        settings[name] = float(value)
    groups: dict[tuple[str, ...], list[Mapping[str, Any]]] = defaultdict(list)
    for signature in signatures:
        groups[tuple(signature["cohort"][f] for f in strata)].append(signature)
    cohorts, findings = [], []
    for key, rows in sorted(groups.items()):
        cohort = dict(zip(strata, key, strict=True))
        pooled_over = {
            f: sorted({r["cohort"][f] for r in rows})
            for f in COHORT_FIELDS
            if f not in strata and len({r["cohort"][f] for r in rows}) > 1
        }
        entry: dict[str, Any] = {
            "cohort": cohort,
            "runs": len(rows),
            "tasks": len({r["task"] for r in rows}),
            "failed_runs": sum(1 for r in rows if r.get("status") != "ok"),
            "pooled_over": pooled_over,
        }
        declarations = {r.get("declarations") for r in rows}
        if len(declarations) != 1:
            entry.update(status="incompatible", reason="runs declare different roles", roles=[])
            cohorts.append(entry)
            continue
        ok = [r for r in rows if r.get("status") == "ok"]
        names: dict[str, set[str]] = defaultdict(set)
        for r in ok:
            for role, item in r["roles"].items():
                names[role].update(item.get("span_names", []))
        role_rows = []
        for role in sorted(names):
            row, found = _role_analysis(cohort, role, names[role], ok, settings, condition_on)
            role_rows.append(row)
            findings.extend(found)
        entry.update(status="analyzed", roles=role_rows)
        cohorts.append(entry)
    return {
        "schema": ANALYSIS_SCHEMA,
        "settings": {**settings, "strata": list(strata), "condition_on": list(condition_on)},
        "signatures": len(signatures),
        "cohorts": cohorts,
        "findings": findings,
        "abstentions": dict(Counter(
            row["status"] for c in cohorts for row in c.get("roles", [])
            if row["status"] in ABSTENTIONS
        ) + Counter(c["status"] for c in cohorts if c["status"] == "incompatible")),
        "authorizes": [],
    }  # fmt: skip


# Measurements, evaluation and calibration -----------------------------------------------


def _matches(finding: Mapping[str, Any], item: Mapping[str, Any]) -> bool:
    cohort = item.get("cohort", {})
    return (
        item.get("role") == finding["role"]
        and all(finding["cohort"].get(k) == v for k, v in cohort.items())
        and dict(item.get("condition", {})) == finding["condition"]
    )


def _overlap(finding: Mapping[str, Any], item: Mapping[str, Any]) -> bool:
    keys = item.get("task_keys")
    if not isinstance(keys, list) or not keys:
        raise CrossRunError(
            "each measurement and label needs task_keys, the tasks it was measured on"
        )
    return bool(set(keys) & set(finding["task_keys"]))


def attach_measurements(
    analysis: Mapping[str, Any], measurements: Sequence[Mapping[str, Any]]
) -> dict[str, Any]:
    """Return a copy with each finding's paired intervention result, if one matches.

    A measurement is ``{"cohort": {...}, "role": ..., "condition": {...},
    "task_keys": [...], "tasks": n, "tasks_worse": n, "tasks_better": n,
    "saving_pct": x, "saving_interval_pct": [low, high], "source": ...}``.
    Measured on any task the finding was derived from, it is ``leaked`` and
    ignored. Otherwise the outcome is ``harmful`` (a task got worse),
    ``confirmed`` (none did and the interval is above zero), ``no_gain`` (the
    interval is at or below zero) or ``inconclusive``. A confirmed finding
    still authorizes nothing.
    """
    result = json.loads(json.dumps(analysis))
    for finding in result["findings"]:
        for item in measurements:
            if not _matches(finding, item):
                continue
            if _overlap(finding, item):
                finding["outcome"] = "leaked"
                finding["measured_effect"] = {"source": item.get("source"), "leaked": True}
                break
            interval = item.get("saving_interval_pct")
            worse = item.get("tasks_worse")
            if type(worse) is not int or not (
                isinstance(interval, list) and len(interval) == 2
                and all(isinstance(v, int | float) and not isinstance(v, bool) for v in interval)
            ):  # fmt: skip
                raise CrossRunError("a measurement needs tasks_worse and saving_interval_pct")
            finding["measured_effect"] = {
                "evidence_kind": "measured_effect",
                "source": item.get("source"),
                "tasks": item.get("tasks"),
                "tasks_worse": worse,
                "tasks_better": item.get("tasks_better"),
                "saving_pct": item.get("saving_pct"),
                "saving_interval_pct": list(interval),
            }
            finding["outcome"] = (
                "harmful" if worse > 0
                else "confirmed" if interval[0] > 0
                else "no_gain" if interval[1] <= 0
                else "inconclusive"
            )  # fmt: skip
            break
    return result


def evaluate_findings(
    analysis: Mapping[str, Any], labels: Sequence[Mapping[str, Any]]
) -> dict[str, Any]:
    """Precision and recall of findings against independent step labels.

    A label is ``{"cohort": {...}, "role": ..., "label": "removable" |
    "needed" | "no_gain", "task_keys": [...]}``, from ablations measured on
    tasks the analysis didn't use. A label measured on a task a finding was
    derived from leaks the answer, so the evaluation stops with
    ``status: leaked``.
    """
    flagged_roles: dict[tuple, set[str]] = defaultdict(set)
    for finding in analysis["findings"]:
        for label in labels:
            if _matches({**finding, "condition": {}}, {**label, "condition": {}}) and _overlap(
                finding, label
            ):
                return {"status": "leaked", "reason": "a label was measured on discovery tasks"}
        key = (tuple(sorted(finding["cohort"].items())), finding["role"])
        flagged_roles[key].add(finding["evidence_kind"])
    abstained = {
        (tuple(sorted(c["cohort"].items())), row["role"]): row["status"]
        for c in analysis["cohorts"]
        for row in c.get("roles", [])
        if row["status"] in ABSTENTIONS
    }
    rows = []
    for label in labels:
        if label.get("label") not in {"removable", "needed", "no_gain"}:
            raise CrossRunError("label must be removable, needed or no_gain")
        match = [
            key for key in flagged_roles
            if key[1] == label["role"] and all(dict(key[0]).get(k) == v for k, v in label["cohort"].items())
        ]  # fmt: skip
        kinds = sorted(set().union(*(flagged_roles[k] for k in match))) if match else []
        abstain = [
            status for key, status in abstained.items()
            if key[1] == label["role"] and all(dict(key[0]).get(k) == v for k, v in label["cohort"].items())
        ]  # fmt: skip
        rows.append({"cohort": label["cohort"], "role": label["role"], "label": label["label"],
                     "flagged": bool(kinds), "evidence_kinds": kinds,
                     "abstained": abstain[0] if abstain else None})  # fmt: skip
    positives = [r for r in rows if r["label"] == "removable"]
    flagged = [r for r in rows if r["flagged"]]
    hits = [r for r in flagged if r["label"] == "removable"]
    return {
        "status": "evaluated",
        "labels": len(rows),
        "flagged": len(flagged),
        "true_positive": len(hits),
        "false_positive": len(flagged) - len(hits),
        "false_negative": len(positives) - len(hits),
        "precision": round(len(hits) / len(flagged), 6) if flagged else None,
        "recall": round(len(hits) / len(positives), 6) if positives else None,
        "abstained": sum(1 for r in rows if r["abstained"]),
        "steps": rows,
    }


def calibration_observations(analysis: Mapping[str, Any]) -> list[dict[str, Any]]:
    """Rows for :func:`agentloop.conditioned_calibration.fit`, from measured findings only.

    The predicted gain is the role's recorded time share as a percentage; the
    measured gain is the paired saving. Nothing is fitted here.
    """
    rows = []
    for finding in analysis["findings"]:
        effect = finding.get("measured_effect") or {}
        share = finding["estimate"]["mean_time_share"]
        if finding.get("outcome") in {None, "unmeasured", "leaked"} or share is None:
            continue
        condition = ",".join(f"{k}={v}" for k, v in sorted(finding["condition"].items()))
        rows.append({
            "pass": finding["finding"],
            "task_cluster": f"{finding['cohort'].get('workload')}:{finding['role']}"
            + (f":{condition}" if condition else ""),
            "model": finding["cohort"].get("model"),
            "framework": finding["cohort"].get("framework"),
            "predicted": round(share * 100, 6),
            "measured": effect.get("saving_pct"),
            "measured_basis": "observed" if isinstance(effect.get("saving_pct"), int | float) else "missing",
            "success": effect.get("tasks_worse") == 0,
        })  # fmt: skip
    return rows


def cross_run_markdown(analysis: Mapping[str, Any]) -> str:
    """A short Markdown summary of cohorts, abstentions and findings."""
    from agentloop.markdown import markdown_table_cell as cell

    lines = [
        "## Cross-run evidence",
        "",
        "Findings are hypotheses for one workload. None authorizes a change; each needs a paired "
        "intervention on tasks it wasn't derived from.",
        "",
        "| Cohort | Role | Status | Tasks | Changed | Change interval | Evidence |",
        "| --- | --- | --- | --- | --- | --- | --- |",
    ]
    kinds = defaultdict(set)
    for finding in analysis["findings"]:
        kinds[(tuple(sorted(finding["cohort"].items())), finding["role"])].add(
            finding["evidence_kind"]
        )
    for cohort in analysis["cohorts"]:
        name = "/".join(str(v) for v in cohort["cohort"].values())
        if cohort["status"] == "incompatible":
            lines.append(f"| {cell(name)} | | incompatible | | | | |")
            continue
        for row in cohort["roles"]:
            interval = row.get("change_interval")
            found = kinds.get((tuple(sorted(cohort["cohort"].items())), row["role"]), set())
            lines.append("| " + " | ".join(cell(str(v)) for v in (
                name, row["role"], row["status"], row["tasks"], row["changed"],
                f"{interval[0]:.2f}-{interval[1]:.2f}" if interval else "",
                ", ".join(sorted(found)) or "none",
            )) + " |")  # fmt: skip
    return "\n".join(lines) + "\n"


__all__ = [
    "ABSTENTIONS",
    "ANALYSIS_SCHEMA",
    "COHORT_FIELDS",
    "DEFAULTS",
    "DEFAULT_STRATA",
    "EVIDENCE_KINDS",
    "ROLES",
    "SIGNATURE_SCHEMA",
    "CrossRunError",
    "analyze_cohorts",
    "attach_measurements",
    "calibration_observations",
    "cross_run_markdown",
    "evaluate_findings",
    "execution_signature",
    "task_key",
    "wilson_interval",
]
