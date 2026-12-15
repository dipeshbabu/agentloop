import sqlite3
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import UTC, datetime, timedelta

import pytest

from agentloop.acceptance import AcceptanceContract, evaluate_acceptance
from agentloop.application_rollout import (
    ApplicationRollout,
    Exposure,
    MatchedOutcome,
    RolloutError,
    RuntimeBinding,
    prepare_rollout,
)
from agentloop.constrained_passes import BATCH_PASS
from agentloop.drift_windows import DRIFT_VERSION, seal
from agentloop.experiment_types import fingerprint
from agentloop.policy_promotion import CanaryOutcome
from agentloop.promotion_types import CanaryLimits, OperatorApproval
from agentloop.transformations import default_registry, propose
from tests.test_constrained_passes import batch_request, batch_trace

START = datetime(2026, 1, 1, tzinfo=UTC)
MATCHED = "9" * 64
SCORER = "a" * 64
DRIFT = "b" * 64
WORKLOAD = "c" * 64


class Clock:
    def __init__(self):
        self.now = START

    def __call__(self):
        return self.now.isoformat()

    def advance(self, seconds):
        self.now += timedelta(seconds=seconds)


@pytest.fixture
def setup(tmp_path):
    (tmp_path / "agent.json").write_text('{"batch":{"size":1}}', encoding="utf-8")
    candidate = propose(default_registry(), BATCH_PASS, batch_request(), repo=tmp_path,
                        trace=batch_trace())  # fmt: skip
    assert candidate["status"] == "proposed"
    gate = AcceptanceContract(5, min_quality=1, repetitions=1, min_tasks=2)
    quality = [
        {
            "case": label, "repetition": 0,
            "baseline": {"status": "ok", "metrics": {"quality": 1, "runtime_ms": 12}},
            "candidate": {"status": "ok", "metrics": {"quality": 1, "runtime_ms": 8}},
        }
        for label in ("fixture-1", "fixture-2")
    ]  # fmt: skip
    result = evaluate_acceptance(gate, quality, primary="runtime_ms")
    binding = RuntimeBinding("app", WORKLOAD, "f" * 40, {"adapter": "v1", "schema": "v1"})
    exposure = Exposure(
        CanaryLimits(max_admissions=3, max_duration_s=60, max_latency_ms=15, max_cost_usd=1),
        shadow_attempts=2, canary_basis_points=1_000, max_in_flight=2,
        lease_seconds=10, total_cost_bound_usd=5,
    )  # fmt: skip
    artifact = prepare_rollout(
        candidate, result, binding, exposure, evidence_sha256=fingerprint(quality),
        scorer_sha256=SCORER, drift_baseline_sha256=DRIFT,
        evaluated_at=START.isoformat(), valid_until=(START + timedelta(hours=2)).isoformat(),
    )  # fmt: skip
    clock = Clock()
    database = tmp_path / "rollout.sqlite"
    rollout = ApplicationRollout(database, artifact, expected_sha256=artifact["artifact_sha256"],
                                 clock=clock)  # fmt: skip
    return rollout, artifact, binding, clock, database


def approval(control, clock, phase, *, reference=None, age=40, scopes=("app",)):
    return OperatorApproval(
        control.challenge(phase), "reviewer", reference or f"approve-{phase}", True, scopes,
        clock(), (clock.now + timedelta(seconds=age)).isoformat(),
    )  # fmt: skip


def drift_report(clock, *, status="within_bounds", workload=WORKLOAD):
    return seal({
        "schema_version": DRIFT_VERSION, "kind": "agentloop.drift_report", "status": status,
        "baseline_sha256": DRIFT, "current_window": {"workload_version": workload, "ended_at": clock()},
        "potential_confounders": [], "metrics": [{"metric": "quality:answer", "status": status}],
        "quality_evidence": {"current": {"status": "complete_for_declared_metrics"}},
    })  # fmt: skip


def _outcome(artifact, **changed):
    config = artifact["configuration"]
    good = MatchedOutcome(
        CanaryOutcome("completed", 1, 12, 0, True),
        CanaryOutcome("completed", 1, 8, 0, True),
        MATCHED, config["baseline_sha256"], config["candidate_sha256"], SCORER, "d" * 64,
        True, ("read",),
    )  # fmt: skip
    return replace(good, **changed)


def subject(artifact, *, selected=True):
    for index in range(1000):
        name = f"fixture-{index}"
        bucket = int(fingerprint([artifact["artifact_sha256"], "app", name])[:16], 16) % 10_000
        if (bucket < artifact["exposure"]["canary_basis_points"]) == selected:
            return name
    raise AssertionError("fixture must contain both assignment buckets")


def reserve(control, binding, identifier, cohort="shadow", mode="read_only"):
    return control.reserve(
        request=identifier, subject=cohort, matched_input_sha256=MATCHED,
        binding=binding, opted_in=True, mode=mode,
    )  # fmt: skip


def shadow(setup):
    control, artifact, binding, clock, _ = setup
    assert control.approve("shadow", approval(control, clock, "shadow"), binding)
    assert reserve(control, binding, "external-write", mode="live") is None
    for case in ("shadow-a", "shadow-b"):
        lease = reserve(control, binding, case, mode="fixture")
        assert control.begin(lease, binding)
        assert control.report(lease, _outcome(artifact))
    assert control.tick() == "shadow_review"


def canary(setup):
    shadow(setup)
    control, _, binding, clock, _ = setup
    assert control.record_drift(drift_report(clock))
    assert control.approve("canary", approval(control, clock, "canary"), binding)


def test_durable_two_phase_approval_and_regression_rollback_with_retry(setup):
    control, artifact, binding, clock, database = setup
    shadow(setup)
    assert not control.approve("canary", approval(control, clock, "canary"), binding)
    assert not control.record_drift(drift_report(clock, status="indeterminate"))
    assert control.record_drift(drift_report(clock))
    assert not control.approve(
        "canary", approval(control, clock, "canary", reference="approve-shadow"), binding
    )
    assert control.approve("canary", approval(control, clock, "canary"), binding)

    reopened = ApplicationRollout(
        database, artifact, expected_sha256=artifact["artifact_sha256"], clock=clock
    )
    assert reserve(reopened, binding, "control", subject(artifact, selected=False)) is None
    match = subject(artifact)
    lease = reserve(reopened, binding, "matched-one", match)
    assert lease.configuration_sha256 != reopened.baseline_configuration()
    assert reserve(control, binding, "matched-one", match) is None
    assert reopened.begin(lease, binding)
    assert not control.begin(lease, binding)
    faster_wrong = _outcome(artifact, candidate=CanaryOutcome("completed", 0, 1, 0, True))
    assert not control.report(lease, faster_wrong)
    assert not reopened.report(lease, faster_wrong)
    assert reserve(control, binding, "matched-two", match) is None
    assert reopened.tick() == "rollback_pending"
    original = reopened.rollback("operator_revoked")
    assert not reopened.confirm_rollback(success=False, configuration_sha256=original)
    assert not control.confirm_rollback(
        success=True, configuration_sha256=lease.configuration_sha256
    )
    assert control.confirm_rollback(success=True, configuration_sha256=original)
    assert reopened.confirm_rollback(success=True, configuration_sha256=original)
    snapshot = control.export_evidence()
    assert snapshot["state"]["phase"] == "rolled_back"
    assert snapshot["state"]["admissions"] == {"shadow": 2, "canary": 1}
    recorded = [row for row in snapshot["leases"] if row["phase"] == "canary"]
    assert recorded[0]["outcome"]["observed"]["candidate"]["latency_ms"] == 1
    assert [row["action"] for row in snapshot["audit"]].count("rollback_retry_needed") == 2


@pytest.mark.parametrize(
    ("scenario", "reason"),
    [
        ("unknown_quality", "regression_or_missing_evidence"),
        ("unknown_cost", "regression_or_missing_evidence"),
        ("cancelled", "regression_or_missing_evidence"),
        ("forbidden_effect", "regression_or_missing_evidence"),
        ("expiry", "unreported_lease_expired"),
        ("drift", "drift_unverified_or_alerting"),
        ("incompatible", "incompatible_runtime"),
    ],
)
def test_missing_evidence_and_runtime_changes_block_further_admission(setup, scenario, reason):
    control, artifact, binding, clock, _ = setup
    canary(setup)
    match = subject(artifact)
    lease = reserve(control, binding, "current", match)
    assert control.begin(lease, binding)
    if scenario == "expiry":
        clock.advance(11)
        assert control.tick() == "rollback_pending"
    elif scenario == "drift":
        assert not control.record_drift(drift_report(clock, status="alert"))
    elif scenario == "incompatible":
        assert (
            reserve(control, replace(binding, versions={"adapter": "v2"}), "different", match)
            is None
        )
    else:
        matched = _outcome(artifact)
        if scenario == "forbidden_effect":
            matched = replace(matched, effects=("write",))
        else:
            candidates = {
                "unknown_quality": CanaryOutcome("completed", None, 8, 0, True),
                "unknown_cost": CanaryOutcome("completed", 1, 8, None, False),
                "cancelled": CanaryOutcome("cancelled", None, None, None, False),
            }
            matched = replace(matched, candidate=candidates[scenario])
        assert not control.report(lease, matched)
    assert reserve(control, binding, "future", match) is None
    assert control.tick() == "rollback_pending"
    reasons = [record["detail"].get("reason") for record in control.export_evidence()["audit"]]
    assert reason in reasons


def test_concurrent_restarts_claim_only_bounded_leases(setup):
    control, artifact, binding, clock, database = setup
    canary(setup)
    match = subject(artifact)

    def worker(index):
        copy = ApplicationRollout(database, artifact, expected_sha256=artifact["artifact_sha256"],
                                  clock=clock)  # fmt: skip
        return reserve(copy, binding, f"concurrent-{index}", match)

    with ThreadPoolExecutor(max_workers=8) as workers:
        admitted = [lease for lease in workers.map(worker, range(8)) if lease is not None]
    assert len(admitted) == 2
    assert len({lease.key for lease in admitted}) == 2
    assert control.export_evidence()["state"]["reserved_cost"] == "4"
    for lease in admitted:
        assert control.begin(lease, binding)
        assert control.report(lease, _outcome(artifact))
    last = reserve(control, binding, "final", match)
    assert control.begin(last, binding)
    assert control.report(last, _outcome(artifact))
    assert control.tick() == "canary_complete"
    assert reserve(control, binding, "automatic-expansion", match) is None


def test_caps_expired_approvals_and_tampered_artifacts_fail_closed(setup):
    control, artifact, binding, clock, database = setup
    with pytest.raises(RolloutError, match="pinned digest"):
        ApplicationRollout(database, {**artifact, "valid_until": clock()},
                           expected_sha256=artifact["artifact_sha256"])  # fmt: skip
    expired = approval(control, clock, "shadow", age=2)
    clock.advance(3)
    assert not control.approve("shadow", expired, binding)
    assert not control.approve(
        "shadow", approval(control, clock, "shadow", scopes=("other",)), binding
    )
    assert control.approve("shadow", approval(control, clock, "shadow"), binding)
    working = reserve(control, binding, "shadow", mode="fixture")
    with pytest.raises(RolloutError, match="claimed"):
        control.report(working, _outcome(artifact))
    control.rollback("operator_revoked")
    assert not control.begin(working, binding)


def test_budget_exhaustion_is_durable_and_never_dispatches_unreserved_work(setup, tmp_path):
    _, artifact, binding, clock, _ = setup
    body = {key: value for key, value in artifact.items() if key != "artifact_sha256"}
    body["exposure"]["total_cost_bound_usd"] = 2
    limited = {**body, "artifact_sha256": fingerprint(body)}
    control = ApplicationRollout(tmp_path / "limited.sqlite", limited,
                                 expected_sha256=limited["artifact_sha256"], clock=clock)  # fmt: skip
    canary((control, limited, binding, clock, tmp_path / "limited.sqlite"))
    assert reserve(control, binding, "unreserved", subject(limited)) is None
    evidence = control.export_evidence()
    assert evidence["state"]["admissions"]["canary"] == 0
    assert evidence["state"]["phase"] == "rollback_pending"
    assert evidence["audit"][-1]["detail"]["reason"] == "cost_budget_exhausted"


def test_tampered_durable_state_cannot_admit_after_restart(setup):
    control, artifact, _, clock, database = setup
    canary(setup)
    assert control.tick() == "canary"
    with sqlite3.connect(database) as db:
        db.execute("UPDATE state SET value = ? WHERE id = 1", ('{"artifact_sha256":"invalid"}',))
    with pytest.raises(RolloutError, match="does not match"):
        ApplicationRollout(
            database, artifact, expected_sha256=artifact["artifact_sha256"], clock=clock
        )
