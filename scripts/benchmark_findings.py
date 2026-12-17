"""Run frozen finding evaluations and optionally enforce a reviewed release baseline."""

from __future__ import annotations

import argparse
import json
from pathlib import Path

from agentloop.finding_benchmark_types import FindingBenchmark
from agentloop.finding_benchmarks import (
    compare_finding_benchmarks,
    finding_benchmark_markdown,
    run_finding_benchmark,
)
from agentloop.finding_review import (
    FINDING_REVIEW_PROPOSALS,
    evaluate_finding_plan,
    plan_finding_prerequisites,
    review_finding_benchmark,
    review_finding_revision,
)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("corpus", type=Path)
    parser.add_argument("--split", choices=("development", "evaluation"), required=True)
    parser.add_argument("--source-revision", required=True)
    parser.add_argument("--baseline", type=Path)
    parser.add_argument(
        "--review-ref", help="Explicit review of a labeled regression, retained in gate JSON"
    )
    parser.add_argument(
        "--diagnostics", action="store_true", help="Explain labeled detector errors"
    )
    proposal_options = parser.add_mutually_exclusive_group()
    proposal_options.add_argument(
        "--proposal", choices=FINDING_REVIEW_PROPOSALS, help="Review one offline prerequisite"
    )
    proposal_options.add_argument(
        "--plan-prerequisites", action="store_true", help="Choose from development evidence"
    )
    proposal_options.add_argument("--frozen-plan", type=Path, help="Evaluate a development plan")
    parser.add_argument(
        "--review-revision",
        action="store_true",
        help="Review gains and regressions per case against a separate native baseline",
    )
    parser.add_argument("--out", type=Path, required=True)
    args = parser.parse_args()
    if args.out.exists() and any(args.out.iterdir()):
        parser.error("use a fresh or empty output directory")
    if args.review_ref and not args.baseline:
        parser.error("--review-ref requires --baseline")
    if args.baseline and args.split != "evaluation":
        parser.error("--baseline requires the evaluation split")
    if args.review_revision and (not args.baseline or args.split != "evaluation"):
        parser.error("--review-revision requires --baseline and the evaluation split")
    if args.plan_prerequisites and args.split != "development":
        parser.error("--plan-prerequisites requires the development split")
    if args.frozen_plan and args.split != "evaluation":
        parser.error("--frozen-plan requires the evaluation split")
    protocol = FindingBenchmark(json.loads(args.corpus.read_text(encoding="utf-8")))
    result = run_finding_benchmark(protocol, split=args.split, source_revision=args.source_revision)
    gate = None
    revision = None
    if args.baseline:
        baseline = json.loads(args.baseline.read_text(encoding="utf-8"))
        gate = compare_finding_benchmarks(protocol, baseline, result, review_ref=args.review_ref)
        if args.review_revision:
            revision = review_finding_revision(protocol, baseline, result)
    review = None
    plan = None
    try:
        if args.plan_prerequisites:
            plan = plan_finding_prerequisites(protocol, result)
        if args.frozen_plan:
            review = evaluate_finding_plan(
                protocol, result, json.loads(args.frozen_plan.read_text(encoding="utf-8"))
            )
        elif args.diagnostics or args.proposal:
            review = review_finding_benchmark(protocol, result, proposal=args.proposal)
    except (OSError, ValueError) as error:
        parser.error(str(error))
    args.out.mkdir(parents=True, exist_ok=True)
    (args.out / "results.json").write_text(json.dumps(result, indent=2) + "\n", encoding="utf-8")
    (args.out / "report.md").write_text(
        finding_benchmark_markdown(protocol, result, gate), encoding="utf-8"
    )
    if gate:
        (args.out / "gate.json").write_text(json.dumps(gate, indent=2) + "\n", encoding="utf-8")
    if review is not None:
        (args.out / "review.json").write_text(json.dumps(review, indent=2) + "\n", encoding="utf-8")
    if plan is not None:
        (args.out / "proposal-plan.json").write_text(
            json.dumps(plan, indent=2) + "\n", encoding="utf-8"
        )
    if revision is not None:
        (args.out / "revision-review.json").write_text(
            json.dumps(revision, indent=2) + "\n", encoding="utf-8"
        )
    print(f"{len(result['rows'])} planned cases; report: {args.out / 'report.md'}")
    if review is not None and "proposal" in review:
        status = review["proposal"]["status"]
        print(f"Offline proposal: {status}; evidence: {args.out / 'review.json'}")
        if status in {"regressed", "incomplete", "insufficient_controls"}:
            return 1
    if revision is not None and revision["status"] in {
        "regressed",
        "incomplete",
        "insufficient_controls",
        "same_revision_disagreement",
    }:
        return 1
    return 1 if gate and not gate["passed"] else 0


if __name__ == "__main__":
    raise SystemExit(main())
