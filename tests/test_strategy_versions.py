from dataclasses import replace
from datetime import timedelta

import pytest

from agentloop.drift import ReviewedBaseline
from agentloop.drift_types import DriftRule, WindowSpec, timestamp
from agentloop.drift_windows import WindowBuilder
from agentloop.experience_ledger import build_snapshot
from agentloop.experiment_types import fingerprint
from agentloop.optimization_search import Intervention
from agentloop.promotion_types import OperatorApproval
from agentloop.strategy_versions import StrategyError, StrategyRegistry, propose_strategy
from tests.test_drift import QUALITY, trace
from tests.test_learning_round import PROJECT, VERSIONS, evidence, prepare, snapshot

SCOPE = "retrieval"
ACTIONS = [Intervention(name) for name in ("incumbent", "reuse", "index")]


def window(start, *, score=1.0):
    end = start + timedelta(minutes=1)
    spec = WindowSpec(
        f"window-{int(start.timestamp())}",
        "v1",
        start.isoformat(),
        end.isoformat(),
        "ranking-v1",
        "local-config",
        VERSIONS["model"],
    )
    builder = WindowBuilder(spec, quality_metrics=(QUALITY,))
    for index in range(20):
        sample = trace(index)
        finished = start + timedelta(seconds=2 + index)
        sample.started_at = (finished - timedelta(milliseconds=100)).isoformat()
        sample.ended_at = finished.isoformat()
        sample.events[0].started_at = sample.started_at
        sample.events[0].ended_at = sample.ended_at
        builder.add(sample, timeout=False, abstention=False, quality={"accuracy": score})
    return builder.to_dict()


def reviewed(root, name, action, *, approved=True):
    training, validation = snapshot(f"{name}-fit", action), snapshot(f"{name}-valid", action)
    round_ = prepare(root, name, training, validation)
    policy = round_.fit(training, validation)
    observed = evidence(round_, policy)
    round_.evaluate(observed, expected_sha256=fingerprint(observed))
    round_.review(approved=approved, reviewer_ref=f"review-{name}")
    cutoff = timestamp(round_.status()["evidence_cutoff"])
    baseline = ReviewedBaseline(
        window(cutoff - timedelta(minutes=5)),
        rules=(DriftRule("quality:accuracy", direction="decrease", absolute=0.02),),
        review_ref="quality-baseline",
    )
    return round_, baseline, cutoff


def approve(proposal, cutoff):
    return OperatorApproval(
        proposal["sha256"],
        "operator",
        proposal["review_ref"],
        True,
        (SCOPE,),
        (cutoff + timedelta(seconds=1)).isoformat(),
        (cutoff + timedelta(hours=5)).isoformat(),
    )


def activate(registry, round_, baseline, cutoff, *, previous=None, delay=2):
    proposal = propose_strategy(round_, scope=SCOPE, baseline=baseline, max_age_s=3600)
    receipt = registry.activate(
        round_,
        baseline=baseline,
        max_age_s=3600,
        approval=approve(proposal, cutoff),
        expected_active=previous,
        now=(cutoff + timedelta(minutes=delay)).isoformat(),
    )
    return proposal, receipt


def test_versioned_rollback_restores_prior_ordering_and_matches_host_scope(tmp_path):
    registry = StrategyRegistry(tmp_path / "versions", project_id=PROJECT, scope=SCOPE)
    first, base1, at1 = reviewed(tmp_path / "rounds", "first", "reuse")
    old, approval = activate(registry, first, base1, at1)
    second, base2, at2 = reviewed(tmp_path / "rounds", "second", "index")
    new, replacement = activate(registry, second, base2, at2, previous=approval["active"], delay=3)
    now = (at2 + timedelta(minutes=4)).isoformat()
    selection = registry.select(ACTIONS, remaining_attempts=1, context=new["context"], now=now)
    assert selection["selection"]["selected"] == "index"
    assert selection["strategy_sha256"] == replacement["active"]
    assert (
        registry.select(ACTIONS[:2], remaining_attempts=1, context=new["context"], now=now)[
            "selection"
        ]["selected"]
        == "incumbent"
    )
    assert (
        registry.select(ACTIONS, remaining_attempts=0, context=new["context"], now=now)[
            "selection"
        ]["selected"]
        is None
    )
    rollback = registry.rollback(
        expected_active=replacement["active"], review_ref="rollback", now=now
    )
    assert rollback["active"] == approval["active"]
    assert (
        registry.select(ACTIONS, remaining_attempts=1, context=old["context"], now=now)[
            "selection"
        ]["selected"]
        == "reuse"
    )
    assert registry.audit()["events"] == [approval, replacement, rollback]


def test_unapproved_cross_project_stale_incompatible_and_corrupt_strategies(tmp_path):
    registry = StrategyRegistry(tmp_path / "versions", project_id=PROJECT, scope=SCOPE)
    denied, rejected_baseline, _ = reviewed(tmp_path / "rounds", "denied", "reuse", approved=False)
    with pytest.raises(StrategyError, match="approved learning-round"):
        propose_strategy(denied, scope=SCOPE, baseline=rejected_baseline, max_age_s=3600)
    round_, baseline, cutoff = reviewed(tmp_path / "rounds", "approved", "reuse")
    proposal = propose_strategy(round_, scope=SCOPE, baseline=baseline, max_age_s=3600)
    approval = approve(proposal, cutoff)
    now = (cutoff + timedelta(minutes=2)).isoformat()
    with pytest.raises(StrategyError, match="explicit approval"):
        registry.activate(
            round_,
            baseline=baseline,
            max_age_s=3600,
            expected_active=None,
            now=now,
            approval=replace(approval, review_ref="another-review"),
        )
    other = StrategyRegistry(tmp_path / "versions", project_id="another_project", scope=SCOPE)
    with pytest.raises(StrategyError, match="different project"):
        other.activate(
            round_,
            baseline=baseline,
            max_age_s=3600,
            expected_active=None,
            now=now,
            approval=approval,
        )
    _, receipt = activate(registry, round_, baseline, cutoff)
    assert (
        registry.select(
            ACTIONS,
            remaining_attempts=1,
            context={**proposal["context"], "scorer_sha256": "stale"},
            now=now,
        )["reason"]
        == "incompatible_context"
    )
    assert (
        registry.select(
            ACTIONS,
            remaining_attempts=1,
            context=proposal["context"],
            now=(cutoff + timedelta(hours=2)).isoformat(),
        )["reason"]
        == "stale_strategy"
    )
    (registry.path / "versions" / f"{receipt['active']}.json").write_text("{}", encoding="utf-8")
    result = registry.select(ACTIONS, remaining_attempts=1, context=proposal["context"], now=now)
    assert result["reason"] == "invalid_strategy"
    assert result["selection"]["selected"] == "incumbent"


def test_activation_carries_only_the_prospectively_verified_action(tmp_path):
    reuse = snapshot("reuse-fit", "reuse")
    index = snapshot("index-fit", "index")
    training = build_snapshot(PROJECT, [*reuse["records"], *index["records"]])
    validation = snapshot("valid", "reuse")
    round_ = prepare(tmp_path / "rounds", "mixed", training, validation)
    proposal = round_.fit(training, validation)
    assert proposal["selection"]["selected"] == "reuse"
    observed = evidence(round_, proposal)
    round_.evaluate(observed, expected_sha256=fingerprint(observed))
    round_.review(approved=True, reviewer_ref="review-mixed")
    cutoff = timestamp(round_.status()["evidence_cutoff"])
    baseline = ReviewedBaseline(
        window(cutoff - timedelta(minutes=5)),
        rules=(DriftRule("quality:accuracy", direction="decrease", absolute=0.02),),
        review_ref="quality-baseline",
    )
    scoped = propose_strategy(round_, scope=SCOPE, baseline=baseline, max_age_s=3600)
    assert set(scoped["estimates"]) == {"reuse"}


@pytest.mark.parametrize(
    "score,reason", [(0.5, "quality_regression"), (None, "incomplete_or_incompatible_monitoring")]
)
def test_quality_drift_or_missing_metrics_pause_ordering(tmp_path, score, reason):
    registry = StrategyRegistry(tmp_path / "versions", project_id=PROJECT, scope=SCOPE)
    round_, baseline, cutoff = reviewed(tmp_path / "rounds", "approved", "reuse")
    proposal, activated = activate(registry, round_, baseline, cutoff)
    window_start = cutoff + timedelta(minutes=7)
    now = (window_start + timedelta(minutes=2)).isoformat()
    event = registry.observe(
        window(window_start, score=score), expected_active=activated["active"], now=now
    )
    assert event["action"] == "pause"
    assert event["reason"] == reason
    assert (registry.path / "monitoring" / f"{event['report_sha256']}.json").exists()
    assert (
        registry.select(ACTIONS, remaining_attempts=1, context=proposal["context"], now=now)[
            "selection"
        ]["selected"]
        == "incumbent"
    )
    assert registry.audit()["paused"] is True
    rollback = registry.rollback(
        expected_active=activated["active"], review_ref="rollback", now=now
    )
    assert rollback["active"] is None
    assert (
        registry.select(ACTIONS, remaining_attempts=1, context=proposal["context"], now=now)[
            "reason"
        ]
        == "no_active_strategy"
    )
