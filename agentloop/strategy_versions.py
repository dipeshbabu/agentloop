"""Reviewed versions of project-scoped optimizer ordering strategies."""

from __future__ import annotations

import argparse
import json
from collections.abc import Mapping, Sequence
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from agentloop.drift import ReviewedBaseline, compare_drift
from agentloop.drift_types import timestamp
from agentloop.experience_ledger import MAX_RECORDS, _digest, _identifier
from agentloop.experiment_artifacts import journal_lock, local_path
from agentloop.intervention_selector import (
    CALIBRATED,
    STATIC,
    CalibratedEstimate,
    select_intervention,
)
from agentloop.learning_round import LearningRound, _context_candidates, _read, _sealed, _write
from agentloop.optimization_search import Intervention
from agentloop.promotion_types import OperatorApproval
from agentloop.workload_context import SCHEMA as FEATURE_SCHEMA

SCHEMA = "agentloop.optimizer_strategy/v1"
_GENESIS = "0" * 64


class StrategyError(ValueError):
    """A strategy version, approval, or audit event is invalid."""


def _require(condition: bool, message: str) -> None:
    if not condition:
        raise StrategyError(message)


def _now(value: str | None) -> datetime:
    return timestamp(value if value is not None else datetime.now(UTC).isoformat())


def propose_strategy(
    round_: LearningRound, *, scope: str, baseline: ReviewedBaseline, max_age_s: int
) -> dict[str, Any]:
    """Derive an inactive ordering strategy from a reviewed learning round."""
    _identifier(scope, "ordering scope")
    _require(type(max_age_s) is int and max_age_s > 0, "strategy evidence needs a finite age limit")
    _require(isinstance(baseline, ReviewedBaseline), "a reviewed drift baseline is required")
    plan = round_._plan()
    stages = round_._chain()
    review = stages.get("review")
    if review is None or review.get("approved") is not True:
        raise StrategyError("an approved learning-round review is required")
    evaluation = stages["evaluation"]
    _require(
        evaluation["reviewable_improvement"] is True
        and evaluation["acceptance"]["verdict"] == "accepted",
        "independent evaluation did not verify an improvement",
    )
    proposal = stages["proposal"]
    model = proposal["model"]
    estimates = _context_candidates(plan, model)
    selected = proposal["selection"]["selected"]
    _require(
        isinstance(selected, str)
        and selected in estimates
        and set(proposal["candidate"]["decisions"].values()) == {selected},
        "the reviewed action needs a supported estimate and matched evaluation",
    )
    reference = baseline.to_dict()
    spec = reference["window"]["spec"]
    _require(
        spec["model_version"] == plan["versions"]["model"]
        and any(rule["metric"].startswith("quality:") for rule in reference["rules"]),
        "the reviewed baseline needs compatible model and quality evidence",
    )
    return _sealed(
        {
            "schema": SCHEMA,
            "kind": "proposal",
            "project_id": plan["project_id"],
            "scope": scope,
            "context": {
                "application_id": plan["application_id"],
                "versions": plan["versions"],
                "feature_schema": FEATURE_SCHEMA,
                "scorer_sha256": plan["protocol"]["scorer_sha256"],
                "workload_version": spec["workload_version"],
                "config_version": spec["config_version"],
            },
            "training_sha256": plan["training_sha256"],
            "round_plan_sha256": plan["sha256"],
            "model_sha256": model["artifact_sha256"],
            "validation_sha256": proposal["validation"]["held_out_snapshot_sha256"],
            "evaluation_sha256": evaluation["sha256"],
            "review_sha256": review["sha256"],
            "review_ref": review["reviewer_ref"],
            "evidence_cutoff": plan["evidence_cutoff"],
            "max_age_s": max_age_s,
            "drift_baseline": reference,
            "estimates": {selected: asdict(estimates[selected])},
            "active": False,
        }
    )


@dataclass
class _State:
    active: str | None = None
    paused: bool = False
    previous: list[str] = field(default_factory=list)
    events: list[dict[str, Any]] = field(default_factory=list)
    last_window_end: str | None = None


class StrategyRegistry:
    """Keep durable ordering approvals within one host-owned project and scope."""

    def __init__(self, root: str | Path, *, project_id: str, scope: str) -> None:
        self.project_id = _identifier(project_id, "project ID")
        self.scope = _identifier(scope, "ordering scope")
        self.path = local_path(local_path(root, self.project_id), self.scope)

    def _state(self) -> _State:
        state = _State()
        events_dir = local_path(self.path, "events")
        for number, path in enumerate(sorted(events_dir.glob("*.json"))):
            _require(
                number < MAX_RECORDS and path.name == f"{number:06}.json",
                "strategy journal has invalid sequence or size",
            )
            event = _read(local_path(events_dir, path.name), schema=SCHEMA)
            parent = state.events[-1]["sha256"] if state.events else _GENESIS
            _require(
                event.get("kind") == "event"
                and event.get("previous_sha256") == parent
                and event.get("prior_active") == state.active
                and event.get("project_id") == self.project_id
                and event.get("scope") == self.scope,
                "strategy event chain is broken or outside its scope",
            )
            kind = event["action"]
            if kind == "activate":
                if state.active is not None:
                    state.previous.append(state.active)
                state.active = _digest(event["active"], "active strategy version")
                state.paused = False
                state.last_window_end = None
            elif kind == "rollback":
                state.active = state.previous.pop() if state.previous else None
                state.paused = False
                state.last_window_end = None
            elif kind in {"pause", "observe"}:
                _require(state.active is not None, "a monitoring event needs an active version")
                state.paused = state.paused or kind == "pause"
                state.last_window_end = event["window_ended_at"]
            else:
                raise StrategyError("unknown strategy event")
            _require(event["active"] == state.active, "strategy event restores the wrong version")
            state.events.append(event)
        return state

    def _event(
        self, state: _State, action: str, active: str | None, now: datetime, **details
    ) -> dict:
        number = len(state.events)
        _require(number < MAX_RECORDS, "strategy journal is full")
        if state.events:
            _require(
                now >= timestamp(state.events[-1]["occurred_at"]), "strategy clock moved backwards"
            )
        receipt = _sealed(
            {
                "schema": SCHEMA,
                "kind": "event",
                "action": action,
                "project_id": self.project_id,
                "scope": self.scope,
                "previous_sha256": state.events[-1]["sha256"] if state.events else _GENESIS,
                "prior_active": state.active,
                "active": active,
                "occurred_at": now.isoformat(),
                **details,
            }
        )
        _write(self.path, f"events/{number:06}.json", receipt)
        return receipt

    def _version(self, digest: str) -> dict[str, Any]:
        path = local_path(self.path, f"versions/{_digest(digest, 'strategy version')}.json")
        version = _read(path, schema=SCHEMA)
        _require(
            version.get("kind") == "approved_version" and version["sha256"] == digest,
            "approved strategy version does not match the requested digest",
        )
        proposal = version["proposal"]
        _require(
            proposal["project_id"] == self.project_id and proposal["scope"] == self.scope,
            "approved strategy belongs to another project or scope",
        )
        return version

    @staticmethod
    def _fresh(version: dict, now: datetime) -> bool:
        proposal = version["proposal"]
        approval = version["approval"]
        age = (now - timestamp(proposal["evidence_cutoff"])).total_seconds()
        return 0 <= age < proposal["max_age_s"] and timestamp(
            approval["approved_at"]
        ) <= now < timestamp(approval["valid_until"])

    def activate(
        self,
        round_: LearningRound,
        *,
        baseline: ReviewedBaseline,
        max_age_s: int,
        approval: OperatorApproval,
        expected_active: str | None,
        now: str | None = None,
    ) -> dict[str, Any]:
        """Activate ordering only, after an explicit approval of the exact proposal."""
        proposal = propose_strategy(
            round_, scope=self.scope, baseline=baseline, max_age_s=max_age_s
        )
        moment = _now(now)
        _require(proposal["project_id"] == self.project_id, "round belongs to a different project")
        _require(
            isinstance(approval, OperatorApproval)
            and approval.approved
            and approval.proposal_hash == proposal["sha256"]
            and approval.scopes == (self.scope,)
            and approval.review_ref == proposal["review_ref"]
            and timestamp(approval.approved_at) >= timestamp(proposal["evidence_cutoff"]),
            "an explicit approval of this proposal and ordering scope is required",
        )
        version = _sealed(
            {
                "schema": SCHEMA,
                "kind": "approved_version",
                "proposal": proposal,
                "approval": asdict(approval),
            }
        )
        _require(self._fresh(version, moment), "strategy approval or evidence is stale")
        with journal_lock(self.path):
            state = self._state()
            _require(state.active == expected_active, "active strategy changed before approval")
            _require(state.active != version["sha256"], "strategy version is already current")
            _write(self.path, f"versions/{version['sha256']}.json", version)
            return self._event(
                state, "activate", version["sha256"], moment, approval_ref=approval.review_ref
            )

    def select(
        self,
        eligible_actions: Sequence[Intervention],
        *,
        remaining_attempts: int,
        context: Mapping[str, Any],
        now: str | None = None,
    ) -> dict[str, Any]:
        """Order only the host's current eligible actions under its current budget."""
        reason = "no_active_strategy"
        moment = _now(now)
        detail: str | None = None
        try:
            state = self._state()
            if state.active is not None:
                version = self._version(state.active)
                proposal = version["proposal"]
                if state.paused:
                    reason = "monitoring_paused_strategy"
                elif moment < timestamp(state.events[-1]["occurred_at"]) or not self._fresh(
                    version, moment
                ):
                    reason = "stale_strategy"
                elif context != proposal["context"]:
                    reason = "incompatible_context"
                else:
                    estimates = {}
                    for action in eligible_actions:
                        if (
                            isinstance(action, Intervention)
                            and action.name in proposal["estimates"]
                        ):
                            raw = dict(proposal["estimates"][action.name])
                            if raw["net_value_interval"] is not None:
                                raw["net_value_interval"] = tuple(raw["net_value_interval"])
                            estimates[action.name] = CalibratedEstimate(**raw)
                    receipt = select_intervention(
                        eligible_actions,
                        remaining_attempts=remaining_attempts,
                        policy=CALIBRATED,
                        calibration_key=proposal["model_sha256"],
                        estimates=estimates,
                    )
                    return {
                        "strategy_sha256": state.active,
                        "reason": "reviewed_strategy",
                        "selection": receipt,
                    }
        except (KeyError, TypeError, ValueError) as error:
            reason = "invalid_strategy"
            detail = type(error).__name__
        return {
            "strategy_sha256": None,
            "reason": reason,
            "diagnostic": detail,
            "selection": select_intervention(
                eligible_actions, remaining_attempts=remaining_attempts, policy=STATIC
            ),
        }

    def observe(
        self, current_window: dict, *, expected_active: str, now: str | None = None
    ) -> dict[str, Any]:
        """Use the configured drift rules and pause ordering when support is lost."""
        moment = _now(now)
        _digest(expected_active, "active strategy version")
        with journal_lock(self.path):
            state = self._state()
            _require(state.active == expected_active, "active strategy changed before monitoring")
            version = self._version(expected_active)
            baseline = ReviewedBaseline.from_dict(version["proposal"]["drift_baseline"])
            report = compare_drift(
                baseline, current_window, expected_baseline_sha256=baseline.sha256
            )
            window_end = report["current_window"]["ended_at"]
            _require(
                timestamp(version["proposal"]["evidence_cutoff"]) <= timestamp(window_end) <= moment
                and (
                    state.last_window_end is None
                    or timestamp(window_end) > timestamp(state.last_window_end)
                ),
                "monitoring windows must be observed in order",
            )
            if any(
                row["status"] == "alert" and row["metric"].startswith("quality:")
                for row in report["metrics"]
            ):
                reason = "quality_regression"
            elif report["status"] == "alert":
                reason = "observed_drift"
            elif report["status"] != "within_bounds" or report["potential_confounders"]:
                reason = "incomplete_or_incompatible_monitoring"
            elif not self._fresh(version, moment):
                reason = "stale_strategy"
            else:
                reason = "within_bounds"
            _write(self.path, f"monitoring/{report['sha256']}.json", report)
            return self._event(
                state,
                "observe" if reason == "within_bounds" else "pause",
                state.active,
                moment,
                reason=reason,
                window_ended_at=window_end,
                report_sha256=report["sha256"],
            )

    def rollback(
        self, *, expected_active: str, review_ref: str, now: str | None = None
    ) -> dict[str, Any]:
        _identifier(review_ref, "rollback review reference")
        _digest(expected_active, "active strategy version")
        with journal_lock(self.path):
            state = self._state()
            _require(state.active == expected_active, "active strategy changed before rollback")
            previous = state.previous[-1] if state.previous else None
            if previous is not None:
                self._version(previous)
            return self._event(state, "rollback", previous, _now(now), review_ref=review_ref)

    def audit(self) -> dict[str, Any]:
        state = self._state()
        return {
            "project_id": self.project_id,
            "scope": self.scope,
            "active": state.active,
            "paused": state.paused,
            "previous": state.previous,
            "events": state.events,
        }


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m agentloop.strategy_versions")
    for option in ("root", "project", "scope"):
        parser.add_argument(f"--{option}", required=True)
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("audit")
    rollback = commands.add_parser("rollback")
    rollback.add_argument("--expected-active", required=True)
    rollback.add_argument("--review-ref", required=True)
    args = parser.parse_args(argv)
    try:
        registry = StrategyRegistry(args.root, project_id=args.project, scope=args.scope)
        result = (
            registry.audit()
            if args.command == "audit"
            else registry.rollback(expected_active=args.expected_active, review_ref=args.review_ref)
        )
    except (OSError, ValueError) as error:
        parser.exit(2, f"error: {error}\n")
    print(json.dumps(result, indent=2, allow_nan=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
