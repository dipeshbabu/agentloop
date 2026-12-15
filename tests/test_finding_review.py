from __future__ import annotations

import json
from copy import deepcopy
from pathlib import Path

import pytest

from agentloop.finding_benchmark_types import FindingBenchmark
from agentloop.finding_benchmarks import run_finding_benchmark
from agentloop.finding_review import (
    evaluate_finding_plan,
    plan_finding_prerequisites,
    review_finding_benchmark,
    review_finding_revision,
)

EXAMPLES = Path(__file__).resolve().parents[1] / "examples"
CONTENT_CORPUS = EXAMPLES / "finding_benchmark_content_corpus.json"


def _read(path):
    return json.loads(path.read_text(encoding="utf-8"))


def _case(rows, identity):
    return next(row for row in rows if row["case_id"] == identity)


@pytest.fixture(scope="module")
def content():
    corpus = FindingBenchmark(_read(CONTENT_CORPUS))
    return corpus, run_finding_benchmark(corpus, split="evaluation", source_revision="test")


def test_error_analysis_distinguishes_old_false_batching_unknown_and_abstention():
    corpus = FindingBenchmark(_read(EXAMPLES / "finding_benchmark_corpus.json"))
    baseline = _read(EXAMPLES / "finding_benchmark_baseline.json")
    review = review_finding_benchmark(corpus, baseline)
    rows = review["baseline"]["cases"]
    false_batching = _case(rows, "batch-stateful-shift")
    assert false_batching["label"] == "no_opportunity"
    assert false_batching["findings"][0]["correct"] is False
    unknown = _case(rows, "semantic_redundancy-unknown")
    assert unknown["label"] == "unknown" and unknown["status"] == "abstained"
    assert unknown["evidence"]["missing"] == ["semantic"]
    assert not unknown["missed_opportunities"]
    assert any(
        item["rule_id"] == "batch_model_calls" and item["false_positive_findings"] == 1
        for item in review["baseline"]["strata"]
    )
    assert review["limits"]["prediction_accuracy"] == "not_evaluated"


@pytest.mark.parametrize("status", ["error", "missing"])
def test_detection_miss_and_unevaluated_opportunity_are_separate(content, status):
    corpus, baseline = content
    result = deepcopy(baseline)
    row = _case(result["rows"], "unchanged-verify-single")
    if status == "error":
        row.update(status="error", findings=[])
    else:
        result["rows"].remove(row)
    review = review_finding_benchmark(corpus, result, proposal="unchanged-output-min-two")
    unknown = _case(review["baseline"]["cases"], "unchanged-verify-single")
    assert unknown["status"] == status
    assert unknown["unevaluated_opportunities"] and not unknown["missed_opportunities"]
    assert review["proposal"]["status"] == "incomplete"


def test_proposal_retains_required_verifier_control_and_reports_recall_loss(content):
    corpus, baseline = content
    original = deepcopy(baseline)
    frozen = corpus.to_dict()
    review = review_finding_benchmark(corpus, baseline, proposal="unchanged-output-min-two")
    assert review["proposal"]["status"] == "regressed"
    assert review["proposal"]["activation"] == "none"
    assert review["no_op_gate"]["passed"]
    assert not review["proposal_gate"]["passed"]
    assert review["target_rule_before"]["recall"] == 1
    assert review["target_rule_after"]["recall"] == 0.5
    after = review["candidate"]["cases"]
    missed = _case(after, "unchanged-verify-single")
    assert missed["missed_opportunities"] and missed["status"] == "abstained"
    required = _case(after, "unchanged-verify-required")
    assert required["label"] == "no_opportunity" and not required["findings"]
    assert _case(after, "unchanged-verify-no-fingerprints")["label"] == "unknown"
    assert _case(after, "unchanged-verify-case-only")["label"] == "ambiguous"
    assert _case(after, "repeated-retrieval-reordered")["findings"][0]["correct"] is None
    assert corpus.to_dict() == frozen and baseline == original


def test_filtering_only_unknown_emissions_cannot_claim_improvement(content):
    corpus, baseline = content
    result = deepcopy(baseline)
    for row in result["rows"]:
        if row["rule_id"] == "repeated_result" and row["status"] == "emitted":
            row["findings"][0]["observations"]["later_calls_with_new_input"] = 2
    _case(result["rows"], "repeated-retrieval-reordered")["findings"][0]["observations"][
        "later_calls_with_new_input"
    ] = 1
    review = review_finding_benchmark(corpus, result, proposal="repeated-result-min-two")
    assert review["proposal_gate"]["passed"]
    assert review["proposal"]["status"] == "no_labeled_improvement"
    assert review["target_rule_before"]["unscored_findings"] == 1
    assert review["target_rule_after"]["unscored_findings"] == 0


def test_removing_a_labeled_false_positive_with_controls(content):
    corpus, baseline = content
    result = deepcopy(baseline)
    positive = _case(result["rows"], "unchanged-verify-single")["findings"][0]
    false_positive = deepcopy(positive)
    negative = _case(result["rows"], "unchanged-verify-required")
    negative.update(status="emitted", findings=[false_positive])
    positive["observations"]["fingerprinted_calls"] = 2
    review = review_finding_benchmark(corpus, result, proposal="unchanged-output-min-two")
    assert review["proposal"]["status"] == "fewer_labeled_false_positives"
    assert review["proposal_gate"]["passed"]
    assert review["target_rule_before"]["false_positive_findings"] == 1
    assert review["target_rule_after"]["false_positive_findings"] == 0
    assert review["target_rule_after"]["recall"] == 1


def test_development_plan_freezes_one_proposal_and_evaluation_can_reject_it():
    source = _read(CONTENT_CORPUS)
    for case in source["cases"]:
        if case["id"] == "unchanged-verify-required":
            case["split"] = "development"
    corpus = FindingBenchmark(source)
    development = run_finding_benchmark(corpus, split="development", source_revision="fixture")
    positive = _case(development["rows"], "unchanged-verify-development")["findings"][0]
    negative = _case(development["rows"], "unchanged-verify-required")
    false_positive = deepcopy(positive)
    false_positive["observations"]["fingerprinted_calls"] = 1
    negative.update(status="emitted", findings=[false_positive])
    positive["observations"]["fingerprinted_calls"] = 2
    plan = plan_finding_prerequisites(corpus, development)
    assert plan["selected"] == "unchanged-output-min-two"
    evaluation = run_finding_benchmark(corpus, split="evaluation", source_revision="fixture")
    review = evaluate_finding_plan(corpus, evaluation, plan)
    assert review["development_plan_sha256"] == plan["sha256"]
    assert review["proposal"]["status"] == "regressed"
    with pytest.raises(ValueError, match="development split"):
        plan_finding_prerequisites(corpus, evaluation)
    with pytest.raises(ValueError, match="changed after freezing"):
        evaluate_finding_plan(corpus, evaluation, {**plan, "selected": None})
    with pytest.raises(ValueError, match="frozen corpus, revision, and policy"):
        evaluate_finding_plan(corpus, {**evaluation, "source_revision": "different"}, plan)


def test_native_revision_audit_recovers_missed_case_and_refuses_offsetting_miss(content):
    corpus, native = content
    baseline = deepcopy(native)
    _case(baseline["rows"], "unchanged-verify-single").update(status="abstained", findings=[])
    candidate = {**deepcopy(native), "source_revision": "new-revision"}
    recovered = review_finding_revision(corpus, baseline, candidate)
    assert recovered["status"] == "labeled_improvement"
    assert recovered["totals"]["recovered_opportunities"] == 1
    assert recovered["totals"]["new_misses"] == 0
    disagreement = review_finding_revision(corpus, baseline, native)
    assert disagreement["status"] == "same_revision_disagreement"
    _case(candidate["rows"], "unchanged-verify-batch").update(status="abstained", findings=[])
    offsetting = review_finding_revision(corpus, baseline, candidate)
    assert offsetting["native_gate"]["passed"]
    assert offsetting["status"] == "regressed"
    assert {row["case_id"] for row in offsetting["changes"]} == {
        "unchanged-verify-single",
        "unchanged-verify-batch",
    }


def test_unassessable_observation_is_retained(content):
    corpus, baseline = content
    result = deepcopy(baseline)
    finding = _case(result["rows"], "unchanged-verify-single")["findings"][0]
    finding["observations"]["fingerprinted_calls"] = True
    review = review_finding_benchmark(corpus, result, proposal="unchanged-output-min-two")
    assert review["proposal"]["status"] == "incomplete"
    assert review["proposal"]["unassessable"][0]["case_id"] == "unchanged-verify-single"
    assert _case(review["candidate_result"]["rows"], "unchanged-verify-single")["findings"] == [
        finding
    ]


def test_validation_requires_named_proposal_and_matching_rule_version(content):
    corpus, baseline = content
    with pytest.raises(ValueError, match="allowlisted"):
        review_finding_benchmark(corpus, baseline, proposal="disable-all")
    result = deepcopy(baseline)
    result["rules"]["unchanged_output"] = "2.0"
    for row in result["rows"]:
        if row["rule_id"] == "unchanged_output":
            row["rule_version"] = "2.0"
            for finding in row["findings"]:
                finding["rule_version"] = "2.0"
    with pytest.raises(ValueError, match="version 1.0"):
        review_finding_benchmark(corpus, result, proposal="unchanged-output-min-two")


def test_cli_retains_rejected_proposal_and_refuses_overwrite(tmp_path, monkeypatch):
    from scripts.benchmark_findings import main

    monkeypatch.setattr(
        "sys.argv",
        [
            "benchmark_findings",
            str(CONTENT_CORPUS),
            "--split",
            "evaluation",
            "--source-revision",
            "test:cli",
            "--proposal",
            "unchanged-output-min-three",
            "--out",
            str(tmp_path),
        ],
    )
    assert main() == 1
    review = _read(tmp_path / "review.json")
    baseline = _read(tmp_path / "results.json")
    assert review["proposal"]["status"] == "regressed"
    assert review["corpus_hash"] == baseline["corpus_hash"]
    with pytest.raises(SystemExit):
        main()
