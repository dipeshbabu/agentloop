"""Inactive, grouped baselines for verified search outcomes in project snapshots."""

from collections import Counter, defaultdict
from dataclasses import dataclass
from math import log, sqrt
from statistics import fmean
from sys import float_info
from typing import Any

from agentloop.experience_ledger import MAX_RECORDS, ExperienceError, import_snapshot
from agentloop.experiment_types import fingerprint
from agentloop.studies import summarize_values

MODEL_SCHEMA = "agentloop.outcome_model/v1"
SCORES_SCHEMA = "agentloop.outcome_model_scores/v1"
_VERSION_KEYS = ("source", "model", "framework", "strategy")
_MAX_SAFE_GAIN = float_info.max / (4 * MAX_RECORDS)

_Group = tuple[str, str]
_Receipt = tuple[str, str]
_Context = tuple[str, str, tuple[str | None, ...]]
_Cohort = tuple[_Context, str, tuple[str, ...]]


@dataclass(frozen=True)
class _Decision:
    group: _Group
    cohort: _Cohort
    accepted: bool
    gain: float


def _group(record: dict[str, Any]) -> _Group:
    scope = record["scope"]
    return scope["application_id"], scope["task_group_id"]


def _receipt(record: dict[str, Any]) -> _Receipt:
    source = record["source"]
    return source["kind"], source["receipt_id"]


def _context(record: dict[str, Any]) -> _Context:
    scope = record["scope"]
    versions = record["versions"]
    return (
        scope["application_id"],
        scope["evidence_kind"],
        tuple(versions[k] for k in _VERSION_KEYS),
    )


def _decisions(snapshot: dict[str, Any]) -> tuple[list[_Decision], dict[str, int]]:
    decisions = []
    exclusions: Counter[str] = Counter()
    comparisons: dict[tuple[_Receipt, str, _Context], dict[_Group, set[tuple[str, ...]]]] = (
        defaultdict(lambda: defaultdict(set))
    )
    for record in snapshot["records"]:
        if (
            record["source"]["kind"] == "optimization_search"
            and record["selection"]["phase"] == "held_out"
            and record["scope"]["split"] == "held_out"
        ):
            linkage = (_receipt(record), record["source"]["sha256"], _context(record))
            observed = comparisons[linkage][_group(record)]
            if record["outcome"]["status"] == "observed":
                observed.add(tuple(record["selection"]["selected"]))

    for record in snapshot["records"]:
        source = record["source"]
        selection = record["selection"]
        if source["kind"] != "optimization_search" or selection["phase"] != "decision":
            exclusions["outside_native_search_decisions"] += 1
            continue
        receipt = _receipt(record)
        outcome = record["outcome"]
        status = outcome["status"]
        positive = status == "accepted"
        gain = record["measurements"]["gain_pct"]
        metric = outcome["gain_metric"]
        context = _context(record)
        _, evidence, versions = context
        actions = tuple(selection["selected"])
        groups = comparisons.get((receipt, source["sha256"], context), {})
        if (
            status not in ("accepted", "rejected")
            or outcome["gates_passed"] != positive
            or (positive and outcome["quality_passed"] is not True)
            or source["slot"] != "decision"
            or selection["basis"] != "seeded_search"
            or record["scope"]["split"] != "held_out"
            or not actions
            or gain is None
            or metric is None
            or outcome["interval_pct"] is None
        ):
            exclusions[f"unverified_{status}"] += 1
        elif evidence == "unspecified" or None in versions:
            exclusions["unknown_context"] += 1
        elif len(groups) > 1:
            exclusions["multiple_held_out_task_groups"] += 1
        elif not groups or not {(), actions} <= next(iter(groups.values())):
            exclusions["missing_linked_held_out_comparisons"] += 1
        elif abs(gain) > _MAX_SAFE_GAIN:
            exclusions["gain_outside_numeric_range"] += 1
        else:
            decisions.append(
                _Decision(next(iter(groups)), (context, metric, actions), positive, gain)
            )
    return decisions, dict(sorted(exclusions.items()))


def _fit(snapshot: dict[str, Any], min_groups: int) -> dict[str, Any]:
    if type(min_groups) is not int or not 2 <= min_groups <= MAX_RECORDS:
        raise ExperienceError(f"min_groups must be an integer between 2 and {MAX_RECORDS}")
    decisions, exclusions = _decisions(snapshot)
    cohorts: dict[_Cohort, dict[_Group, list[_Decision]]] = defaultdict(lambda: defaultdict(list))
    for decision in decisions:
        cohorts[decision.cohort][decision.group].append(decision)

    summaries = {}
    for cohort, groups in sorted(cohorts.items()):
        (application, evidence, versions), metric, actions = cohort
        count = len(groups)
        summary: dict[str, Any] = {
            "application_id": application,
            "evidence_kind": evidence,
            "versions": dict(zip(_VERSION_KEYS, versions, strict=True)),
            "gain_metric": metric,
            "action_ids": list(actions),
            "group_count": count,
            "decision_count": sum(len(rows) for rows in groups.values()),
            "support": "supported" if count >= min_groups else "sparse_cohort",
            "success": None,
            "measured_gain_pct": None,
        }
        if count >= min_groups:
            rates = [fmean(row.accepted for row in rows) for rows in groups.values()]
            mean = fmean(rates)
            radius = sqrt(log(40) / (2 * count))
            summary["success"] = {
                "mean_group_rate": mean,
                "smoothed_probability": (mean * count + 1) / (count + 2),
                "group_mean_bound_95": [max(0, mean - radius), min(1, mean + radius)],
            }
            summary["measured_gain_pct"] = summarize_values(
                [fmean(row.gain for row in rows) for rows in groups.values()]
            )
        summaries[fingerprint(cohort)] = summary

    model = {
        "schema": MODEL_SCHEMA,
        "state": "inactive",
        "project_id": snapshot["project_id"],
        "training_snapshot_sha256": snapshot["snapshot_sha256"],
        "minimum_groups": min_groups,
        "grouping": "application_and_task_group",
        "training_decision_count": len(decisions),
        "training_exclusions": exclusions,
        "cohorts": summaries,
        "experiment_resources": {"observed_cost_usd": None, "execution_duration_s": None},
    }
    return {**model, "artifact_sha256": fingerprint(model)}


def fit_outcome_model(
    training: dict[str, Any], *, project_id: str, min_groups: int = 3
) -> dict[str, Any]:
    """Fit an inactive review artifact from a validated local snapshot."""
    return _fit(import_snapshot(training, project_id=project_id), min_groups)


def evaluate_outcome_model(
    training: dict[str, Any],
    held_out: dict[str, Any],
    *,
    project_id: str,
    min_groups: int = 3,
) -> dict[str, Any]:
    """Reproduce the fit and score it on disjoint held-out groups and receipts."""
    training = import_snapshot(training, project_id=project_id)
    held_out = import_snapshot(held_out, project_id=project_id)
    train_records = training["records"]
    test_records = held_out["records"]
    if {_receipt(row) for row in train_records} & {_receipt(row) for row in test_records}:
        raise ExperienceError("training and held-out snapshots share a source receipt")
    if {_group(row) for row in train_records} & {_group(row) for row in test_records}:
        raise ExperienceError("training and held-out snapshots share an application/task group")

    model = _fit(training, min_groups)
    decisions, exclusions = _decisions(held_out)
    values: dict[str, dict[_Group, list[float]]] = defaultdict(lambda: defaultdict(list))
    abstentions: Counter[str] = Counter()
    scored = 0
    for decision in decisions:
        cohort = model["cohorts"].get(fingerprint(decision.cohort))
        if cohort is None:
            abstentions["unseen_or_incompatible_cohort"] += 1
            continue
        if cohort["support"] != "supported":
            abstentions["sparse_cohort"] += 1
            continue
        scored += 1
        probability = cohort["success"]["smoothed_probability"]
        gain = cohort["measured_gain_pct"]
        errors = {
            "brier": (probability - decision.accepted) ** 2,
            "reference_brier_at_half": 0.25,
            "mean_predicted_success": probability,
            "observed_success_rate": float(decision.accepted),
            "gain_mae_pct": abs(decision.gain - gain["median"]),
            "reference_gain_mae_at_zero_pct": abs(decision.gain),
            "gain_band_coverage": float(gain["p05"] <= decision.gain <= gain["p95"]),
        }
        for key, value in errors.items():
            values[key][decision.group].append(value)

    return {
        "schema": SCORES_SCHEMA,
        "artifact_sha256": model["artifact_sha256"],
        "held_out_snapshot_sha256": held_out["snapshot_sha256"],
        "eligible_decision_count": len(decisions),
        "eligible_group_count": len({decision.group for decision in decisions}),
        "scored_decision_count": scored,
        "scored_group_count": len(values.get("brier", {})),
        "held_out_exclusions": exclusions,
        "abstentions": dict(sorted(abstentions.items())),
        "scores": {
            key: fmean(fmean(group) for group in groups.values()) for key, groups in values.items()
        }
        or None,
    }
