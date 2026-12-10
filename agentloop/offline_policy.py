"""Offline evaluation of explicit policies on frozen, grouped workloads."""

from __future__ import annotations

import math
import re
from collections.abc import Mapping
from fractions import Fraction
from statistics import mean
from typing import Any

from agentloop.experiment_types import fingerprint

PROTOCOL_SCHEMA = "agentloop.offline_policy_protocol/v1"
POLICY_SCHEMA = "agentloop.offline_policy/v1"
FIXTURE_SCHEMA = "agentloop.offline_policy_fixture/v1"
LOG_SCHEMA = "agentloop.offline_policy_log/v1"
REPORT_SCHEMA = "agentloop.offline_policy_report/v1"
_SPLITS = ("fit", "validation", "evaluation")
_ID = re.compile(r"[A-Za-z0-9_.:-]{1,128}")
_SHA256 = re.compile(r"[0-9a-f]{64}")


class OfflinePolicyError(ValueError):
    """Invalid or incompatible input artifacts."""


def _object(value, fields, label):
    if not isinstance(value, Mapping) or set(value) != set(fields):
        raise OfflinePolicyError(f"{label} must contain exactly {', '.join(fields)}")


def _id(value, label):
    if not isinstance(value, str) or not _ID.fullmatch(value):
        raise OfflinePolicyError(f"{label} must be an opaque identifier")
    return value


def _number(value, label):
    try:
        if type(value) in (int, float) and math.isfinite(value):
            return float(value)
    except OverflowError:
        pass
    raise OfflinePolicyError(f"{label} must be a finite number")


def _ids(values, label, limit):
    if not isinstance(values, list) or not 1 <= len(values) <= limit:
        raise OfflinePolicyError(f"{label} needs 1 to {limit} identifiers")
    validated = [_id(value, label) for value in values]
    if len(set(validated)) != len(validated):
        raise OfflinePolicyError(f"{label} contains duplicate identifiers")
    return validated


def freeze_offline_protocol(
    *, project, splits, metric, scorer_sha256, minimum_ess=2, weight_clips=(5, 10)
):
    """Freeze the exact case membership, scorer identity, and overlap guard."""
    _object(splits, _SPLITS, "splits")
    if not isinstance(scorer_sha256, str) or not _SHA256.fullmatch(scorer_sha256):
        raise OfflinePolicyError("scorer_sha256 must identify the frozen scoring inputs")
    minimum_ess = _number(minimum_ess, "minimum_ess")
    if minimum_ess < 1:
        raise OfflinePolicyError("minimum_ess must be at least 1")
    if not isinstance(weight_clips, (list, tuple)) or len(weight_clips) > 16:
        raise OfflinePolicyError("weight_clips must contain at most 16 limits")
    clips = [_number(value, "weight clip") for value in weight_clips]
    if any(clip < 1 for clip in clips) or len(clips) != len(set(clips)):
        raise OfflinePolicyError("weight clips must be distinct and at least 1")
    shards: dict[str, dict[str, list[str]]] = {}
    seen_groups, seen_cases = set(), set()
    for split in _SPLITS:
        groups = splits[split]
        if not isinstance(groups, Mapping):
            raise OfflinePolicyError(f"{split} must map group ids to case ids")
        shards[split] = {}
        for group, cases in groups.items():
            _id(group, "group")
            members = _ids(cases, "group cases", 10_000)
            if group in seen_groups or seen_cases.intersection(members):
                raise OfflinePolicyError("a group or case appears in more than one assignment")
            seen_groups.add(group)
            seen_cases.update(members)
            if len(seen_cases) > 10_000:
                raise OfflinePolicyError("evaluation protocol exceeds 10,000 cases")
            shards[split][group] = sorted(members)
    if not shards["evaluation"]:
        raise OfflinePolicyError("a frozen evaluation split is required")
    declaration = {
        "schema": PROTOCOL_SCHEMA,
        "project": _id(project, "project"),
        "metric": _id(metric, "metric"),
        "scorer_sha256": scorer_sha256,
        "minimum_ess": minimum_ess,
        "weight_clips": sorted(clips),
        "splits": shards,
    }
    return {**declaration, "protocol_hash": fingerprint(declaration)}


def _protocol(protocol):
    if not isinstance(protocol, Mapping):
        raise OfflinePolicyError("protocol must be an object")
    keys = ("project", "splits", "metric", "scorer_sha256", "minimum_ess", "weight_clips")
    _object(protocol, (*keys, "schema", "protocol_hash"), "protocol")
    frozen = freeze_offline_protocol(**{key: protocol[key] for key in keys})
    if protocol != frozen:
        raise OfflinePolicyError("protocol is changed or incompatible")
    return {
        case: group for group, cases in frozen["splits"]["evaluation"].items() for case in cases
    }


def freeze_offline_policy(protocol, *, policy_id, decisions):
    cases = _protocol(protocol)
    if not isinstance(decisions, Mapping) or decisions.keys() != cases.keys():
        raise OfflinePolicyError("policy must choose an action for every frozen evaluation case")
    declaration = {
        "schema": POLICY_SCHEMA,
        "policy_id": _id(policy_id, "policy"),
        "protocol_hash": protocol["protocol_hash"],
        "decisions": {case: _id(action, "action") for case, action in decisions.items()},
    }
    return {**declaration, "policy_hash": fingerprint(declaration)}


def _rows(protocol, policy, evidence, schema, row_fields):
    cases = _protocol(protocol)
    _object(policy, ("schema", "policy_id", "protocol_hash", "decisions", "policy_hash"), "policy")
    if policy != freeze_offline_policy(
        protocol, policy_id=policy["policy_id"], decisions=policy["decisions"]
    ):
        raise OfflinePolicyError("policy is changed or incompatible")
    _object(evidence, ("schema", "protocol_hash", "rows"), "evidence")
    if evidence["schema"] != schema or evidence["protocol_hash"] != protocol["protocol_hash"]:
        raise OfflinePolicyError("evidence is incompatible with the frozen protocol")
    rows = evidence["rows"]
    if not isinstance(rows, list) or len(rows) != len(cases):
        raise OfflinePolicyError("evidence must retain every evaluation case")
    indexed = {}
    for row in rows:
        _object(row, ("case_id", "group_id", "eligible_actions", *row_fields), "row")
        case = _id(row["case_id"], "case")
        if case in indexed or cases.get(case) != _id(row["group_id"], "group"):
            raise OfflinePolicyError("case is duplicated or outside its frozen evaluation group")
        eligible = _ids(row["eligible_actions"], "eligible actions", 128)
        if policy["decisions"][case] not in eligible:
            raise OfflinePolicyError("policy selected an ineligible action")
        indexed[case] = row
    for case in sorted(indexed):
        yield indexed[case], policy["decisions"][case]


def _report(protocol, policy, evidence, method, **results):
    # Evidence has already passed the row schema. Its only nested mappings are
    # the rows and their scalar outcome or probability tables.
    plain_evidence = {
        **evidence,
        "rows": [
            {
                key: dict(value) if isinstance(value, Mapping) else value
                for key, value in row.items()
            }
            for row in evidence["rows"]
        ],
    }
    return {
        "schema": REPORT_SCHEMA,
        "protocol_hash": protocol["protocol_hash"],
        "policy_hash": policy["policy_hash"],
        "evidence_hash": fingerprint(plain_evidence),
        "metric": protocol["metric"],
        "method": method,
        "promotion_evidence": False,
        **results,
    }


def replay_fixture_policy(protocol: Mapping, policy: Mapping, evidence: Mapping) -> dict[str, Any]:
    """Use only fully observed, explicitly supplied fixture outcomes."""
    values = []
    missing = []
    for row, chosen in _rows(protocol, policy, evidence, FIXTURE_SCHEMA, ("outcomes",)):
        outcomes = row["outcomes"]
        _object(outcomes, row["eligible_actions"], "fixture outcomes")
        if any(value is None for value in outcomes.values()):
            missing.append(row["case_id"])
        for value in outcomes.values():
            if value is not None:
                _number(value, "fixture outcome")
        if outcomes[chosen] is not None:
            values.append(_number(outcomes[chosen], "fixture outcome"))
    return _report(
        protocol,
        policy,
        evidence,
        "fixture_replay",
        status="unsupported" if missing else "estimated",
        estimate=None if missing else mean(values),
        planned_cases=len(evidence["rows"]),
        incomplete_cases=missing,
    )


def _distribution(probabilities, eligible, selected):
    if probabilities is None:
        return None
    _object(probabilities, eligible, "logging propensities")
    values = {action: _number(value, "propensity") for action, value in probabilities.items()}
    if (
        any(not 0 <= value <= 1 for value in values.values())
        or not math.isclose(math.fsum(values.values()), 1.0, rel_tol=0.0, abs_tol=1e-12)
        or values[selected] == 0
    ):
        raise OfflinePolicyError("invalid logging propensity distribution or sampled action")
    return values


def _weighted_mean(pairs, total):
    # Both float ratios have power-of-two denominators. Align the products with
    # shifts and round only once, after summing and dividing by the case count.
    numerator = denominator_power = 0
    for weight, outcome in pairs:
        weight_num, weight_den = weight.as_integer_ratio()
        outcome_num, outcome_den = outcome.as_integer_ratio()
        term_power = weight_den.bit_length() + outcome_den.bit_length() - 2
        if term_power > denominator_power:
            numerator <<= term_power - denominator_power
            denominator_power = term_power
        numerator += (weight_num * outcome_num) << (denominator_power - term_power)
    return float(Fraction(numerator, total << denominator_power))


def _weighted(samples, total, clip=None):
    pairs = [
        (min(weight, clip) if clip is not None else weight, value) for weight, value in samples
    ]
    if not pairs:
        return {"estimate": None, "effective_sample_size": 0.0}
    largest = max(weight for weight, _ in pairs)
    scaled = [weight / largest for weight, _ in pairs]
    ess = math.fsum(scaled) ** 2 / math.fsum(weight * weight for weight in scaled)
    try:
        value = _weighted_mean(pairs, total)
    except OverflowError:
        value = None
    return {"estimate": value, "effective_sample_size": ess}


def evaluate_logged_policy(protocol: Mapping, policy: Mapping, evidence: Mapping) -> dict[str, Any]:
    """Evaluate known-propensity logs, abstaining on inadequate overlap or feedback."""
    unsupported: dict[str, str] = {}
    samples = []
    matched = 0
    censored = 0
    fields = ("selected_action", "propensities", "outcome_status", "observed_value")
    for row, chosen in _rows(protocol, policy, evidence, LOG_SCHEMA, fields):
        case, selected = row["case_id"], row["selected_action"]
        if selected not in row["eligible_actions"]:
            raise OfflinePolicyError("logged selected action is ineligible")
        probabilities = _distribution(row["propensities"], row["eligible_actions"], selected)
        value, status = row["observed_value"], row["outcome_status"]
        if status not in ("completed", "failed", "cancelled", "unknown"):
            raise OfflinePolicyError("unknown outcome status")
        if value is not None:
            if status != "completed":
                raise OfflinePolicyError("censored log records cannot supply a measured outcome")
            value = _number(value, "logged outcome")
        censored += value is None
        matched += selected == chosen
        if probabilities is None:
            unsupported[case] = "unknown_propensities"
        elif probabilities[chosen] == 0:
            unsupported[case] = "no_overlap"
        elif selected == chosen:
            weight = 1.0 / probabilities[chosen]
            if value is None:
                unsupported[case] = "missing_matched_outcome"
            elif not math.isfinite(weight):
                unsupported[case] = "nonfinite_weight"
            else:
                samples.append((weight, value))

    total = len(evidence["rows"])
    statistics = _weighted(samples, total)
    reasons = []
    if unsupported:
        reasons.append("unsupported_cases")
    if statistics["effective_sample_size"] < protocol["minimum_ess"]:
        reasons.append("insufficient_effective_sample_size")
    if statistics["estimate"] is None:
        reasons.append("unavailable_estimate")
    return _report(
        protocol,
        policy,
        evidence,
        "inverse_propensity_weighting",
        status="unsupported" if reasons else "estimated",
        estimate=None if reasons else statistics["estimate"],
        effective_sample_size=statistics["effective_sample_size"],
        planned_cases=total,
        matched_cases=matched,
        censored_cases=censored,
        unsupported_cases=unsupported,
        reasons=reasons,
        clipping_sensitivity=[]
        if unsupported
        else [
            {"weight_limit": clip, **_weighted(samples, total, clip)}
            for clip in protocol["weight_clips"]
        ],
    )
