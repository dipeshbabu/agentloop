"""Inspect frozen finding errors and review bounded emission prerequisites offline."""

from __future__ import annotations

from collections import Counter, defaultdict
from copy import deepcopy
from time import perf_counter_ns

from agentloop.finding_benchmarks import (
    _score,
    _validated_rows,
    compare_finding_benchmarks,
    summarize_finding_benchmark,
)
from agentloop.judgment_types import fingerprint

FINDING_REVIEW_VERSION = "1.0"
_PROPOSALS = {
    "unchanged-output-min-two": ("unchanged_output", "1.0", "fingerprinted_calls", 2),
    "unchanged-output-min-three": ("unchanged_output", "1.0", "fingerprinted_calls", 3),
    "repeated-result-min-two": ("repeated_result", "1.0", "later_calls_with_new_input", 2),
    "repeated-result-min-three": ("repeated_result", "1.0", "later_calls_with_new_input", 3),
}
FINDING_REVIEW_PROPOSALS = tuple(_PROPOSALS)


def _diagnostics(protocol, result):
    groups, details = defaultdict(Counter), []
    for case, row in _validated_rows(protocol, result):
        scored, missed = _score(case, row)
        evaluated = row["status"] in {"emitted", "abstained"}
        if not evaluated:
            for finding in scored:
                finding["correct"] = None
        missing = row["evidence"]["missing"]
        group = groups[
            (row["rule_id"], row["rule_version"], case["scenario"], tuple(sorted(missing)))
        ]
        group.update(
            {
                "cases": 1,
                "abstentions": int(row["status"] == "abstained"),
                "analysis_errors": int(row["status"] == "error"),
                "missing_analyses": int(row["status"] == "missing"),
                "known_negative_cases": int(case["label"] == "no_opportunity"),
                "unknown_cases": int(case["label"] == "unknown"),
                "ambiguous_cases": int(case["label"] == "ambiguous"),
                "false_positive_findings": sum(item["correct"] is False for item in scored),
                "unscored_findings": sum(item["correct"] is None for item in scored),
                "missed_opportunities": len(missed) if evaluated else 0,
                "unevaluated_opportunities": len(case["opportunities"]) if not evaluated else 0,
                "findings_missing_required_evidence": len(scored) if missing else 0,
            }
        )
        details.append(
            {
                "case_id": case["id"],
                "group": case["group"],
                "scenario": case["scenario"],
                "rule_id": row["rule_id"],
                "rule_version": row["rule_version"],
                "status": row["status"],
                "label": case["label"],
                "label_ref": case["label_ref"],
                "label_version": case["label_version"],
                "rationale": case["rationale"],
                "evidence": row["evidence"],
                "findings": scored,
                "missed_opportunities": missed if evaluated else [],
                "unevaluated_opportunities": case["opportunities"] if not evaluated else [],
            }
        )
    return {
        "strata": [
            {
                "rule_id": rule_id,
                "rule_version": version,
                "scenario": scenario,
                "missing_evidence": list(missing),
                **counts,
            }
            for (rule_id, version, scenario, missing), counts in sorted(groups.items())
        ],
        "cases": details,
    }


def _assess_prerequisite(baseline, rule_id, version, field, minimum):
    # Labels, expected findings, and the scorer are absent from this function.
    start = perf_counter_ns()
    candidate = deepcopy({key: value for key, value in baseline.items() if key != "summary"})
    suppressed, unassessable = [], []
    for row in candidate["rows"]:
        if row["rule_id"] != rule_id or row["status"] != "emitted":
            continue
        keep = []
        for finding in row["findings"]:
            observations = finding.get("observations")
            support = observations.get(field) if isinstance(observations, dict) else None
            identity = {"case_id": row["case_id"], "spans": finding["affected_nodes"]}
            if (
                row["rule_version"] != version
                or finding["type"] != rule_id
                or type(support) is not int
                or not 1 <= support <= 10000
                or observations.get("basis") != "content_fingerprint"
            ):
                unassessable.append(identity)
                keep.append(finding)
            elif support < minimum:
                suppressed.append({**identity, "support": support})
            else:
                keep.append(finding)
        row.update(findings=keep, status="emitted" if keep else "abstained")
    return candidate, suppressed, unassessable, (perf_counter_ns() - start) / 1_000_000


def review_finding_benchmark(protocol, baseline, *, proposal=None):
    """Explain retained benchmark rows and optionally assess one inactive proposal."""
    if proposal is not None and proposal not in FINDING_REVIEW_PROPOSALS:
        raise ValueError("choose one explicitly allowlisted finding prerequisite")
    before = summarize_finding_benchmark(protocol, baseline)
    review = {
        "schema_version": FINDING_REVIEW_VERSION,
        "corpus_hash": protocol.corpus_hash,
        "policy": baseline["policy"],
        "source_revision": baseline["source_revision"],
        "baseline_rows_sha256": fingerprint(baseline["rows"]),
        "split": baseline["split"],
        "baseline": _diagnostics(protocol, baseline),
        "limits": {
            "label_scope": "Exact family and affected spans on frozen labels only. Unknown and ambiguous labels are unscored.",
            "transformation_validity": "not_evaluated",
            "prediction_accuracy": "not_evaluated",
            "production_overhead": "not_measured",
        },
    }
    if proposal is None:
        return review

    rule_id, version, field, minimum = _PROPOSALS[proposal]
    old = next((row for row in before["per_rule"] if row["rule_id"] == rule_id), None)
    if old is None or old["rule_version"] != version:
        raise ValueError(f"the selected split must contain {rule_id} version {version}")
    candidate, suppressed, unassessable, application_ms = _assess_prerequisite(
        baseline, rule_id, version, field, minimum
    )
    candidate["summary"] = summarize_finding_benchmark(protocol, candidate)
    after = next(row for row in candidate["summary"]["per_rule"] if row["rule_id"] == rule_id)
    gate = no_op = None
    if baseline["split"] == "evaluation":
        no_op = compare_finding_benchmarks(protocol, baseline, baseline)
        gate = compare_finding_benchmarks(protocol, baseline, candidate)

    if gate is None:
        status = "development_only"
    elif no_op["incomplete"] or unassessable:
        status = "incomplete"
    elif not gate["passed"]:
        status = "regressed"
    elif not old["true_positive_findings"] or not old["negative_cases"]:
        status = "insufficient_controls"
    elif after["false_positive_findings"] < old["false_positive_findings"]:
        status = "fewer_labeled_false_positives"
    else:
        status = "no_labeled_improvement"

    return {
        **review,
        "proposal": {
            "id": proposal,
            "rule_id": rule_id,
            "rule_version": version,
            "observation": field,
            "minimum": minimum,
            "status": status,
            "activation": "none",
            "suppressed": suppressed,
            "unassessable": unassessable,
            "offline_filter_ms": application_ms,
            "offline_filter_timing_scope": "One local candidate copy and filter, including audit bookkeeping. Per-case analysis_ms is inherited from the shared native run.",
        },
        "target_rule_before": old,
        "target_rule_after": after,
        "no_op_gate": no_op,
        "proposal_gate": gate,
        "candidate_result": candidate,
        "candidate": _diagnostics(protocol, candidate),
    }
