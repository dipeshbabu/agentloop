"""Inactive, grouped baselines for verified search outcomes in project snapshots."""

from collections import Counter, defaultdict
from collections.abc import Mapping
from dataclasses import dataclass
from math import isfinite, log, sqrt
from statistics import fmean
from sys import float_info
from typing import Any

from agentloop.conditioned_calibration import fit as fit_conditioned
from agentloop.conditioned_calibration import predict as predict_conditioned
from agentloop.experience_ledger import MAX_RECORDS, ExperienceError, import_snapshot
from agentloop.experiment_types import fingerprint
from agentloop.studies import summarize_values

MODEL_SCHEMA = "agentloop.outcome_model/v1"
SCORES_SCHEMA = "agentloop.outcome_model_scores/v1"
RESOURCE_MODEL_SCHEMA = "agentloop.outcome_model/v2"
EXTENDED_SCORES_SCHEMA = "agentloop.outcome_model_scores/v2"
_VERSION_KEYS = ("source", "model", "framework", "strategy")
_MAX_SAFE_MEASUREMENT = float_info.max / (4 * MAX_RECORDS)
_RESOURCE_FIELDS = {"trace_duration_ms": "runtime_ms", "observed_cost_usd": "observed_cost_usd"}

_Group = tuple[str, str]
_Receipt = tuple[str, str]
_Context = tuple[str, str, tuple[str | None, ...]]
_Cohort = tuple[_Context, str, tuple[str, ...]]
_Attempts = dict[_Cohort, dict[_Group, list[dict[str, Any]]]]


@dataclass(frozen=True)
class _Decision:
    experience_id: str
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
        elif abs(gain) > _MAX_SAFE_MEASUREMENT:
            exclusions["gain_outside_numeric_range"] += 1
        else:
            decisions.append(
                _Decision(
                    record["experience_id"],
                    next(iter(groups)),
                    (context, metric, actions),
                    positive,
                    gain,
                )
            )
    return decisions, dict(sorted(exclusions.items()))


def _attempt_groups(snapshot: dict[str, Any]) -> tuple[_Attempts, dict[str, int]]:
    cohorts: _Attempts = defaultdict(lambda: defaultdict(list))
    exclusions: Counter[str] = Counter()
    for record in snapshot["records"]:
        selection = record["selection"]
        phase = selection["phase"]
        split = "held_out" if phase == "held_out" else "tuning"
        if (
            record["source"]["kind"] != "optimization_search"
            or not record["source"]["slot"].startswith("attempt-")
            or selection["basis"] != "seeded_search"
            or phase not in {"baseline", "single", "combination", "held_out"}
            or record["scope"]["split"] != split
            or record["outcome"]["status"] not in {"observed", "failed", "cancelled"}
        ):
            continue
        context = _context(record)
        if context[1] == "unspecified" or None in context[2]:
            exclusions["unknown_context"] += 1
            continue
        cohort = (context, phase, tuple(selection["selected"]))
        cohorts[cohort][_group(record)].append(record)
    return cohorts, dict(sorted(exclusions.items()))


def _resource_values(
    groups: dict[_Group, list[dict[str, Any]]], field: str
) -> tuple[dict[_Group, list[float]], int]:
    known: dict[_Group, list[float]] = {}
    outside_range = 0
    for group, records in groups.items():
        for record in records:
            if field == "runtime_ms" and record["outcome"]["status"] != "observed":
                continue
            value = record["measurements"][field]
            if value is None:
                continue
            if value > _MAX_SAFE_MEASUREMENT:
                outside_range += 1
            else:
                known.setdefault(group, []).append(value)
    return known, outside_range


def _fit_resources(
    snapshot: dict[str, Any], min_groups: int
) -> tuple[dict[str, Any], dict[str, int]]:
    cohorts = {}
    attempts, exclusions = _attempt_groups(snapshot)
    for cohort, groups in sorted(attempts.items()):
        (application, evidence, versions), phase, actions = cohort
        outcomes = Counter(row["outcome"]["status"] for rows in groups.values() for row in rows)
        count = sum(outcomes.values())
        metrics = {}
        for name, field in _RESOURCE_FIELDS.items():
            known, outside_range = _resource_values(groups, field)
            known_count = sum(map(len, known.values()))
            metrics[name] = {
                "known_attempts": known_count,
                "missing_attempts": count - known_count - outside_range,
                "out_of_range_attempts": outside_range,
                "known_groups": len(known),
                "distribution": summarize_values([fmean(values) for values in known.values()])
                if len(known) >= min_groups
                else None,
            }
        cohorts[fingerprint(cohort)] = {
            "application_id": application,
            "evidence_kind": evidence,
            "versions": dict(zip(_VERSION_KEYS, versions, strict=True)),
            "phase": phase,
            "action_ids": list(actions),
            "attempt_count": count,
            "by_outcome": dict(sorted(outcomes.items())),
            "metrics": metrics,
        }
    return cohorts, exclusions


def _score_resources(
    snapshot: dict[str, Any], cohorts: dict[str, Any]
) -> tuple[dict[str, Any], dict[str, int]]:
    output = {}
    cases, exclusions = _attempt_groups(snapshot)
    for name, field in _RESOURCE_FIELDS.items():
        error: dict[_Group, list[float]] = defaultdict(list)
        coverage: dict[_Group, list[float]] = defaultdict(list)
        sample_count = unknown = abstained = out_of_range = 0
        for cohort, groups in cases.items():
            known, outside_range = _resource_values(groups, field)
            count = sum(map(len, known.values()))
            unknown += sum(map(len, groups.values())) - count - outside_range
            out_of_range += outside_range
            trained = cohorts.get(fingerprint(cohort))
            distribution = trained["metrics"][name]["distribution"] if trained else None
            if distribution is None:
                abstained += count
                continue
            sample_count += count
            p05, median, p95 = (distribution[key] for key in ("p05", "median", "p95"))
            for group, values in known.items():
                error[group].extend(abs(median - value) for value in values)
                coverage[group].extend(float(p05 <= value <= p95) for value in values)
        output[name] = {
            "scored_attempts": sample_count,
            "missing_attempts": unknown,
            "abstained_attempts": abstained,
            "out_of_range_attempts": out_of_range,
            "scored_groups": len(error),
            "mae": fmean(fmean(values) for values in error.values()) if error else None,
            "interval_coverage": fmean(fmean(values) for values in coverage.values())
            if coverage
            else None,
        }
    return output, exclusions


def _compare_gain_forecasts(
    training: dict[str, Any],
    held_out: dict[str, Any],
    decisions: list[_Decision],
    model: dict[str, Any],
    forecasts: Mapping[str, float | None],
    min_groups: int,
) -> dict[str, Any]:
    valid_ids = {
        row["experience_id"]
        for snapshot in (training, held_out)
        for row in snapshot["records"]
        if row["source"]["slot"] == "decision"
    }
    if not isinstance(forecasts, Mapping) or len(forecasts) > len(valid_ids):
        raise ExperienceError("gain forecasts must map known decision IDs to percentages")
    estimates = dict(forecasts)
    for decision_id, value in estimates.items():
        if decision_id not in valid_ids or (
            value is not None
            and (
                type(value) not in (int, float)
                or abs(value) > _MAX_SAFE_MEASUREMENT
                or not isfinite(value)
            )
        ):
            raise ExperienceError("a gain forecast has an unknown decision or invalid percentage")

    ratios: dict[tuple[str, _Group], list[float]] = defaultdict(list)
    for row in _decisions(training)[0]:
        estimate = estimates.get(row.experience_id)
        if estimate is not None and estimate > 0:
            ratio = row.gain / estimate
            if abs(ratio) <= _MAX_SAFE_MEASUREMENT:
                ratios[(fingerprint(row.cohort), row.group)].append(ratio)
    conditioned = fit_conditioned(
        [
            {
                "pass": cohort,
                "task_cluster": fingerprint(group),
                "predicted": 1.0,
                "measured": fmean(values),
            }
            for (cohort, group), values in sorted(ratios.items())
        ],
        strata=(("pass",),),
        min_rows=min_groups,
    )
    values_by_metric: dict[str, dict[_Group, list[float]]] = defaultdict(lambda: defaultdict(list))
    exclusions: Counter[str] = Counter()
    matched = 0
    for row in decisions:
        raw = estimates.get(row.experience_id)
        if raw is None or raw <= 0:
            exclusions["missing_or_nonpositive_forecast"] += 1
            continue
        key = fingerprint(row.cohort)
        cohort = model["cohorts"].get(key)
        if cohort is None or cohort["support"] != "supported":
            exclusions["unsupported_outcome_cohort"] += 1
            continue
        calibrated = predict_conditioned(conditioned, {"pass": key}, raw, allow_unreviewed=True)
        if calibrated["status"] != "calibrated":
            exclusions["unsupported_conditioned_cohort"] += 1
            continue
        low, high = calibrated["interval"]
        if any(abs(v) > _MAX_SAFE_MEASUREMENT for v in (low, high, calibrated["prediction"])):
            exclusions["conditioned_forecast_outside_numeric_range"] += 1
            continue
        matched += 1
        errors = {
            "heuristic_mae_pct": abs(raw - row.gain),
            "conditioned_mae_pct": abs(calibrated["prediction"] - row.gain),
            "outcome_model_mae_pct": abs(cohort["measured_gain_pct"]["median"] - row.gain),
            "conditioned_interval_coverage": float(low <= row.gain <= high),
        }
        for key, value in errors.items():
            values_by_metric[key][row.group].append(value)
    return {
        "forecasts_sha256": fingerprint(estimates),
        "training_group_count": len({group for _, group in ratios}),
        "matched_decision_count": matched,
        "matched_group_count": len(values_by_metric.get("heuristic_mae_pct", {})),
        "exclusions": dict(sorted(exclusions.items())),
        "scores": {
            key: fmean(fmean(group) for group in groups.values())
            for key, groups in values_by_metric.items()
        }
        or None,
    }


def _fit(
    snapshot: dict[str, Any], min_groups: int, *, include_attempt_resources: bool = False
) -> dict[str, Any]:
    if type(min_groups) is not int or not 2 <= min_groups <= MAX_RECORDS:
        raise ExperienceError(f"min_groups must be an integer between 2 and {MAX_RECORDS}")
    if type(include_attempt_resources) is not bool:
        raise ExperienceError("include_attempt_resources must be a boolean")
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
    if include_attempt_resources:
        model["schema"] = RESOURCE_MODEL_SCHEMA
        resource_cohorts, resource_exclusions = _fit_resources(snapshot, min_groups)
        model["attempt_resource_cohorts"] = resource_cohorts
        model["attempt_resource_exclusions"] = resource_exclusions
    return {**model, "artifact_sha256": fingerprint(model)}


def fit_outcome_model(
    training: dict[str, Any],
    *,
    project_id: str,
    min_groups: int = 3,
    include_attempt_resources: bool = False,
) -> dict[str, Any]:
    """Fit an inactive review artifact from a validated local snapshot."""
    return _fit(
        import_snapshot(training, project_id=project_id),
        min_groups,
        include_attempt_resources=include_attempt_resources,
    )


def evaluate_outcome_model(
    training: dict[str, Any],
    held_out: dict[str, Any],
    *,
    project_id: str,
    min_groups: int = 3,
    include_attempt_resources: bool = False,
    gain_forecasts: Mapping[str, float | None] | None = None,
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

    model = _fit(training, min_groups, include_attempt_resources=include_attempt_resources)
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

    report = {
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
    if include_attempt_resources:
        report["schema"] = EXTENDED_SCORES_SCHEMA
        resource_scores, resource_exclusions = _score_resources(
            held_out, model["attempt_resource_cohorts"]
        )
        report["attempt_resource_scores"] = resource_scores
        report["attempt_resource_exclusions"] = resource_exclusions
    if gain_forecasts is not None:
        report["schema"] = EXTENDED_SCORES_SCHEMA
        report["gain_forecast_comparison"] = _compare_gain_forecasts(
            training, held_out, decisions, model, gain_forecasts, min_groups
        )
    return report
