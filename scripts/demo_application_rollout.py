"""Exercise the host rollout contract with synthetic authorization and outcomes."""

from __future__ import annotations

import argparse
import json
import tempfile
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path

from agentloop.application_rollout import (
    ApplicationRollout,
    Exposure,
    MatchedOutcome,
    RuntimeBinding,
    prepare_rollout,
)
from agentloop.drift_windows import DRIFT_VERSION, seal
from agentloop.experiment_types import fingerprint
from agentloop.policy_promotion import CanaryOutcome
from agentloop.promotion_types import CanaryLimits, OperatorApproval
from agentloop.runtime import reset_runtime
from scripts import benchmark_batch_pass


def run():
    study = benchmark_batch_pass.run()
    accepted = study["search"]["held_out"]["acceptance"]
    now = datetime.now(UTC)
    scope = "synthetic-catalog"
    baseline = fingerprint({"scope": scope, "source": "synthetic-drift-v1"})
    scorer = fingerprint({"scorer": "exact-vector", "version": "1"})
    binding = RuntimeBinding(
        scope, fingerprint(study["task_fingerprints"]), "a" * 40, {"adapter": "fixture-v1"}
    )
    exposure = Exposure(
        CanaryLimits(3, 60, 100, 0, min_quality_score=1),
        shadow_attempts=2,
        canary_basis_points=1_000,
        max_in_flight=1,
        lease_seconds=10,
        total_cost_bound_usd=0,
    )
    artifact = prepare_rollout(
        study["candidate"], accepted, binding, exposure, evidence_sha256=fingerprint(study["search"]),
        scorer_sha256=scorer, drift_baseline_sha256=baseline, evaluated_at=now.isoformat(),
        valid_until=(now + timedelta(minutes=5)).isoformat(),
    )  # fmt: skip
    config = artifact["configuration"]
    matched = fingerprint({"case": "fixture-match", "input": [1, 5, 1, 7]})
    quality_checks = fingerprint({"correct_output": True, "approved_effects": ["read"]})
    outcome = MatchedOutcome(
        CanaryOutcome("completed", 1, 32, 0, True),
        CanaryOutcome("completed", 1, 12, 0, True),
        matched, config["baseline_sha256"], config["candidate_sha256"],
        scorer, quality_checks, True, ("read",),
    )  # fmt: skip

    with tempfile.TemporaryDirectory(prefix="agentloop-rollout-demo-") as folder:
        db = Path(folder) / "rollout.sqlite"
        control = ApplicationRollout(db, artifact, expected_sha256=artifact["artifact_sha256"])

        def approve(phase):
            approved = datetime.now(UTC)
            permit = OperatorApproval(
                control.challenge(phase), "synthetic-reviewer", f"fixture-{phase}", True, (scope,),
                approved.isoformat(), (approved + timedelta(minutes=1)).isoformat(),
            )  # fmt: skip
            if not control.approve(phase, permit, binding):
                raise RuntimeError(f"the synthetic {phase} approval was rejected")

        approve("shadow")
        for index in range(2):
            lease = control.reserve(
                request=f"shadow-{index}", subject="fixture-worker", matched_input_sha256=matched,
                binding=binding, opted_in=True, mode="fixture",
            )  # fmt: skip
            if (
                lease is None
                or not control.begin(lease, binding)
                or not control.report(lease, outcome)
            ):
                raise RuntimeError("the controlled shadow case failed")
        report = seal({
            "schema_version": DRIFT_VERSION, "kind": "agentloop.drift_report",
            "baseline_sha256": baseline, "status": "within_bounds",
            "current_window": {"ended_at": datetime.now(UTC).isoformat(),
                               "workload_version": binding.workload_sha256},
            "potential_confounders": [],
            "metrics": [{"metric": "quality:fixture", "status": "within_bounds"}],
            "quality_evidence": {"current": {"status": "complete_for_declared_metrics"}},
        })  # fmt: skip
        if not control.record_drift(report):
            raise RuntimeError("the controlled drift observation failed")
        approve("canary")
        lease = None
        for index in range(1_000):
            lease = control.reserve(
                request=f"canary-{index}", subject=f"worker-{index}", matched_input_sha256=matched,
                binding=binding, opted_in=True, mode="read_only",
            )  # fmt: skip
            if lease is not None:
                break
        if lease is None or not control.begin(lease, binding):
            raise RuntimeError("the controlled canary did not admit a lease")
        faster_wrong = replace(outcome, candidate=CanaryOutcome("completed", 0, 3, 0, True))
        if control.report(lease, faster_wrong):
            raise RuntimeError("the controlled regression should fail")
        restore = control.rollback("fixture_regression")
        control.confirm_rollback(success=False, configuration_sha256=restore)
        reopened = ApplicationRollout(db, artifact, expected_sha256=artifact["artifact_sha256"])
        if not reopened.confirm_rollback(success=True, configuration_sha256=restore):
            raise RuntimeError("the controlled rollback did not resume through restart")
        return {
            "schema": "agentloop.application_rollout_demo/v1",
            "mode": "synthetic approval, drift and deployment acknowledgements",
            "batch_held_out_acceptance": accepted,
            "artifact": artifact,
            "rollout": reopened.export_evidence(),
        }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out", type=Path, required=True)
    args = parser.parse_args()
    reset_runtime()
    result = run()
    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text(json.dumps(result, indent=2, sort_keys=True) + "\n",
                        encoding="utf-8", newline="\n")  # fmt: skip


if __name__ == "__main__":
    main()
