"""Explicit, resumable offline learning rounds over pinned native evidence."""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from agentloop.acceptance import AcceptanceContract, evaluate_acceptance
from agentloop.experience_ledger import MAX_RECORDS, _action, _digest, _identifier, import_snapshot
from agentloop.experiment_artifacts import journal_lock, local_path, write_bytes_once, write_once
from agentloop.experiment_types import canonical, fingerprint
from agentloop.interoperability.validation import ImportLimits, parse_json_bytes
from agentloop.intervention_selector import (
    MIN_INDEPENDENT_CASES,
    CalibratedEstimate,
    select_intervention,
)
from agentloop.offline_policy import _protocol, freeze_offline_policy
from agentloop.optimization_search import Intervention, Objective, _number
from agentloop.outcome_models import evaluate_outcome_model, fit_outcome_model

SCHEMA = "agentloop.learning_round/v1"
EVALUATION_SCHEMA = "agentloop.learning_round_evaluation/v1"
_STAGES = ("proposal", "evaluation", "review")
_LIMITS = ImportLimits(max_json_bytes=32 * 1024 * 1024, max_nodes=2_500_000)


class LearningRoundError(ValueError):
    """The round is out of order, out of scope, stale, or incomplete."""


def _require(condition: bool, message: str) -> None:
    if not condition:
        raise LearningRoundError(message)


def _sealed(body: dict[str, Any]) -> dict[str, Any]:
    return {**body, "sha256": fingerprint(body)}


def _write(root: Path, name: str, artifact: dict[str, Any]) -> None:
    encoded = (canonical(artifact) + "\n").encode("utf-8")
    parse_json_bytes(encoded, _LIMITS)
    write_bytes_once(root, name, encoded)


def _read(path: Path, schema: str = SCHEMA) -> dict[str, Any]:
    try:
        with path.open("rb") as stream:
            artifact = parse_json_bytes(stream.read(_LIMITS.max_json_bytes + 1), _LIMITS)
        _require(isinstance(artifact, dict), "round artifact must be an object")
        expected = artifact.get("sha256")
        actual = fingerprint({key: value for key, value in artifact.items() if key != "sha256"})
        _require(
            artifact.get("schema") == schema and actual == expected,
            "round artifact digest or schema does not match",
        )
    except (OSError, ValueError) as error:
        raise LearningRoundError(f"invalid {path.name}: {error}") from error
    return artifact


def _context_candidates(plan: dict, model: dict) -> dict[str, CalibratedEstimate]:
    supported = {}
    for action in plan["action_order"]:
        token = _action(plan["project_id"], action)
        for cohort in model["cohorts"].values():
            if (
                cohort["action_ids"] != [token]
                or cohort["application_id"] != plan["application_id"]
                or cohort["evidence_kind"] != plan["evidence_kind"]
                or cohort["versions"] != plan["versions"]
                or cohort["gain_metric"] != plan["protocol"]["metric"]
                or cohort["support"] != "supported"
                or cohort["success"]["mean_group_rate"] != 1
            ):
                continue
            gain = cohort["measured_gain_pct"]
            supported[action] = CalibratedEstimate(
                model["artifact_sha256"],
                cohort["group_count"],
                0,
                cohort["success"]["smoothed_probability"],
                (gain["p05"], gain["p95"]),
            )
    return supported


class LearningRound:
    """A local project round. Prospective trials are carried out by the host."""

    def __init__(self, path: Path, plan_sha256: str, revision: str) -> None:
        self.path = path
        self.plan_sha256 = _digest(plan_sha256, "round plan digest")
        self.revision = revision
        self._plan()

    @classmethod
    def open(
        cls, root: str | Path, *, project_id: str, round_id: str, plan_sha256: str, revision: str
    ) -> LearningRound:
        project = local_path(root, _identifier(project_id, "project ID"))
        path = local_path(project, _identifier(round_id, "round ID"))
        round_ = cls(path, plan_sha256, revision)
        plan = round_._plan()
        _require(
            plan["project_id"] == project_id and plan["round_id"] == round_id,
            "round is outside its declared project or identity",
        )
        return round_

    @classmethod
    def prepare(
        cls,
        root: str | Path,
        *,
        project_id: str,
        round_id: str,
        application_id: str,
        evidence_kind: str,
        versions: Mapping[str, str],
        protocol: Mapping[str, Any],
        case_digests: Mapping[str, str],
        action_order: Sequence[str],
        training: dict[str, Any],
        validation: dict[str, Any],
        acceptance: AcceptanceContract,
        objective: Objective,
        attempt_budget: int,
        previous_review: tuple[str, str] | None = None,
    ) -> LearningRound:
        project = local_path(root, _identifier(project_id, "project ID"))
        path = local_path(project, _identifier(round_id, "round ID"))
        _identifier(application_id, "application ID")
        _identifier(evidence_kind, "evidence kind")
        _require(
            evidence_kind in {"synthetic", "developer_controlled", "independently_measured"},
            "round evidence needs a known provenance class",
        )
        _require(
            set(versions) == {"source", "framework", "model", "strategy"},
            "round requires exact source, framework, model and strategy versions",
        )
        for name, version in versions.items():
            _identifier(version, f"{name} version")
        cases = _protocol(protocol)
        _require(
            protocol["project"] == project_id and protocol["metric"] == objective.metric,
            "round protocol has a different project or objective",
        )
        _require(
            acceptance.min_quality is not None and len(cases) >= acceptance.min_tasks,
            "round needs an absolute quality requirement and enough evaluation tasks",
        )
        pairs = len(cases) * acceptance.repetitions
        _require(
            type(attempt_budget) is int and 2 * pairs <= attempt_budget <= 2 * MAX_RECORDS,
            "round budget must cover both arms of every planned evaluation pair",
        )
        _require(
            not isinstance(action_order, str) and 1 <= len(action_order) <= 64,
            "the host must provide 1 to 64 eligible actions in incumbent order",
        )
        actions = [_identifier(action, "action ID") for action in action_order]
        _require(len(set(actions)) == len(actions), "the host action list contains duplicates")
        all_cases = {
            case
            for groups in protocol["splits"].values()
            for members in groups.values()
            for case in members
        }
        _require(case_digests.keys() == all_cases, "content digests must cover every frozen case")
        digests = {
            case: _digest(digest, "case content digest") for case, digest in case_digests.items()
        }
        evaluation_content = {digests[case] for case in cases}
        _require(
            len(evaluation_content) == len(cases)
            and not evaluation_content.intersection(
                digests[case] for case in all_cases - cases.keys()
            ),
            "held-out content appears in more than one case or split",
        )
        training = import_snapshot(training, project_id=project_id)
        validation = import_snapshot(validation, project_id=project_id)
        for snapshot in (training, validation):
            _require(
                not set(cases.values()).intersection(
                    record["scope"]["task_group_id"] for record in snapshot["records"]
                ),
                "evaluation groups overlap the frozen learning inputs",
            )

        incumbent = freeze_offline_policy(
            protocol, policy_id="incumbent", decisions=dict.fromkeys(cases, actions[0])
        )
        with journal_lock(project):
            _require(not (path / "plan.json").exists(), "round ID already exists")
            previous = None
            if previous_review is not None:
                _require(
                    isinstance(previous_review, tuple) and len(previous_review) == 2,
                    "previous review needs a round ID and a pinned digest",
                )
                prior_id, prior_digest = previous_review
                prior_root = local_path(project, _identifier(prior_id, "previous round ID"))
                prior_plan = _read(local_path(prior_root, "plan.json"))
                prior_round = cls.open(
                    root,
                    project_id=project_id,
                    round_id=prior_id,
                    plan_sha256=prior_plan["sha256"],
                    revision=prior_plan["versions"]["source"],
                )
                review = prior_round._chain().get("review")
                if (
                    review is None
                    or review["sha256"] != _digest(prior_digest, "previous review digest")
                    or prior_plan["application_id"] != application_id
                ):
                    raise LearningRoundError(
                        "previous review is missing, changed, or for a different application"
                    )
                _require(
                    review["approved"] or actions[0] == prior_plan["action_order"][0],
                    "a rejected review cannot change the incumbent in the next round",
                )
                previous = {"round_id": prior_id, "sha256": prior_digest}
            for prior_path in sorted(project.glob("*/plan.json")):
                prior = _read(local_path(project, prior_path.relative_to(project)))
                prior_cases = _protocol(prior["protocol"])
                previous_content = {prior["case_digests"][case] for case in prior_cases}
                _require(
                    not (
                        cases.keys() & prior_cases.keys()
                        or set(cases.values()).intersection(prior_cases.values())
                        or evaluation_content & previous_content
                    ),
                    "evaluation case, group, or content was held out in an earlier round",
                )
            plan = _sealed(
                {
                    "schema": SCHEMA,
                    "round_id": round_id,
                    "project_id": project_id,
                    "application_id": application_id,
                    "evidence_kind": evidence_kind,
                    "versions": dict(versions),
                    "protocol": dict(protocol),
                    "case_digests": digests,
                    "action_order": actions,
                    "incumbent": incumbent,
                    "acceptance": acceptance.frozen(),
                    "direction": objective.direction,
                    "attempt_budget": attempt_budget,
                    "evidence_cutoff": datetime.now(UTC).isoformat(),
                    "training_sha256": training["snapshot_sha256"],
                    "validation_sha256": validation["snapshot_sha256"],
                    "previous_review": previous,
                }
            )
            _write(path, "plan.json", plan)
        return cls.open(
            root,
            project_id=project_id,
            round_id=round_id,
            plan_sha256=plan["sha256"],
            revision=versions["source"],
        )

    def _plan(self) -> dict[str, Any]:
        plan = _read(local_path(self.path, "plan.json"))
        _require(plan["sha256"] == self.plan_sha256, "round plan changed after freezing")
        _require(plan["versions"]["source"] == self.revision, "round source revision is stale")
        return plan

    def _chain(self) -> dict[str, dict]:
        receipts = {}
        previous = self.plan_sha256
        gap = False
        for stage in _STAGES:
            path = local_path(self.path, f"{stage}.json")
            if not path.exists():
                gap = True
                continue
            item = _read(path)
            _require(
                not gap
                and item.get("stage") == stage
                and item.get("plan_sha256") == self.plan_sha256
                and item.get("previous_sha256") == previous,
                "round receipt chain is broken",
            )
            receipts[stage] = item
            previous = item["sha256"]
        return receipts

    def status(self) -> dict[str, Any]:
        """Inspect an existing round without writing artifacts."""
        plan = self._plan()
        stages = self._chain()
        return {
            "schema": SCHEMA,
            "plan_sha256": self.plan_sha256,
            "state": next(reversed(stages), "prepared"),
            "stages": {stage: artifact["sha256"] for stage, artifact in stages.items()},
            "interruption_count": sum(1 for _ in self.path.glob("interrupt-*.json")),
            "evidence_cutoff": plan["evidence_cutoff"],
            "incumbent": plan["incumbent"],
            "previous_review": plan["previous_review"],
        }

    @contextmanager
    def _doing(self, stage):
        with journal_lock(self.path):
            try:
                yield self._plan(), self._chain()
            except KeyboardInterrupt:
                index = sum(1 for _ in self.path.glob("interrupt-*.json"))
                write_once(
                    self.path,
                    f"interrupt-{index:04}.json",
                    _sealed(
                        {
                            "schema": SCHEMA,
                            "stage": stage,
                            "plan_sha256": self.plan_sha256,
                            "time": datetime.now(UTC).isoformat(),
                        }
                    ),
                )
                raise

    def _publish(self, stage: str, previous: str, **items) -> dict[str, Any]:
        artifact = _sealed(
            {
                "schema": SCHEMA,
                "stage": stage,
                "plan_sha256": self.plan_sha256,
                "previous_sha256": previous,
                **items,
            }
        )
        _write(self.path, f"{stage}.json", artifact)
        return artifact

    def fit(
        self, training: dict, validation: dict, *, cancelled: Callable[[], bool] | None = None
    ) -> dict[str, Any]:
        """Fit and score an inactive proposal using the pinned learning inputs."""

        def check_stop() -> None:
            if cancelled is not None and cancelled():
                raise KeyboardInterrupt

        with self._doing("proposal") as (plan, stages):
            check_stop()
            project = plan["project_id"]
            training = import_snapshot(training, project_id=project)
            validation = import_snapshot(validation, project_id=project)
            check_stop()
            _require(
                training["snapshot_sha256"] == plan["training_sha256"]
                and validation["snapshot_sha256"] == plan["validation_sha256"],
                "learning evidence is outside the frozen cutoff",
            )
            if "proposal" in stages:
                return stages["proposal"]
            model = fit_outcome_model(
                training, project_id=project, min_groups=MIN_INDEPENDENT_CASES
            )
            check_stop()
            scores = evaluate_outcome_model(
                training, validation, project_id=project, min_groups=MIN_INDEPENDENT_CASES
            )
            check_stop()
            selection = select_intervention(
                [Intervention(action) for action in plan["action_order"]],
                remaining_attempts=1,
                calibration_key=model["artifact_sha256"],
                estimates=_context_candidates(plan, model),
            )
            actions = plan["incumbent"]["decisions"]
            candidate = freeze_offline_policy(
                plan["protocol"],
                policy_id="candidate",
                decisions=dict.fromkeys(actions, selection["selected"])
                if selection["selected"]
                else actions,
            )
            check_stop()
            return self._publish(
                "proposal",
                self.plan_sha256,
                model=model,
                validation=scores,
                selection=selection,
                candidate=candidate,
                active=False,
            )

    def evaluate(self, evidence: dict, *, expected_sha256: str) -> dict[str, Any]:
        """Check a complete set of independently scored prospective trial slots."""
        with self._doing("evaluation") as (plan, stages):
            proposal = stages.get("proposal")
            _require(proposal is not None, "fit the round before submitting held-out evidence")
            _require(isinstance(evidence, dict), "held-out evidence must be an object")
            _require(
                fingerprint(evidence) == _digest(expected_sha256, "evaluation digest"),
                "evaluation bytes differ from their pinned digest",
            )
            if "evaluation" in stages:
                existing = stages["evaluation"]
                _require(
                    existing["evidence_sha256"] == expected_sha256,
                    "the round already has different held-out evidence",
                )
                return existing
            contract = AcceptanceContract(
                **{name: value for name, value in plan["acceptance"].items() if name != "schema"}
            )
            pairs = self._check_evidence(evidence, plan, stages["proposal"], contract)
            result = evaluate_acceptance(
                contract, pairs, primary=plan["protocol"]["metric"], direction=plan["direction"]
            )
            changed = stages["proposal"]["candidate"]["decisions"] != plan["incumbent"]["decisions"]
            return self._publish(
                "evaluation",
                stages["proposal"]["sha256"],
                evidence_sha256=expected_sha256,
                attempts=2 * len(pairs),
                evidence=evidence,
                acceptance=result,
                changed=changed,
                reviewable_improvement=changed and result["verdict"] == "accepted",
            )

    def _check_evidence(self, evidence, plan, proposal, contract) -> list[dict]:
        expected = {
            "schema": EVALUATION_SCHEMA,
            "plan_sha256": self.plan_sha256,
            "proposal_sha256": proposal["sha256"],
            "scorer_sha256": plan["protocol"]["scorer_sha256"],
        }
        _require(
            set(evidence) == {*expected, "pairs"}
            and all(evidence[name] == value for name, value in expected.items()),
            "held-out evidence does not match the frozen proposal or scorer",
        )
        cases = plan["incumbent"]["decisions"]
        slots = {(case, repeat) for case in cases for repeat in range(contract.repetitions)}
        pairs = evidence["pairs"]
        _require(
            isinstance(pairs, list) and len(pairs) == len(slots),
            "held-out evidence must retain every planned pair",
        )
        allowed_metrics = {"quality", plan["protocol"]["metric"], *contract.secondary_limits}
        for pair in pairs:
            _require(
                isinstance(pair, dict)
                and set(pair) == {"case", "repetition", "baseline", "candidate"},
                "held-out pair fields are invalid",
            )
            case, rep = pair["case"], pair["repetition"]
            _require(
                isinstance(case, str) and type(rep) is int and (case, rep) in slots,
                "held-out case or repetition is reused or unplanned",
            )
            slots.remove((case, rep))
            for side, action in (
                ("baseline", cases[case]),
                ("candidate", proposal["candidate"]["decisions"][case]),
            ):
                trial = pair[side]
                _require(
                    isinstance(trial, dict)
                    and set(trial) == {"action", "status", "metrics", "checks"}
                    and trial["action"] == action
                    and trial["status"] in ("ok", "failed", "cancelled", "interrupted", "unknown"),
                    "held-out attempt does not match the frozen action or outcome contract",
                )
                metrics, checks = trial["metrics"], trial["checks"]
                _require(
                    isinstance(metrics, dict)
                    and metrics.keys() <= allowed_metrics
                    and all(
                        value is None
                        or (
                            _number(value) is not None
                            and (name not in {"runtime_ms", "cost_usd"} or value >= 0)
                        )
                        for name, value in metrics.items()
                    )
                    and isinstance(checks, dict)
                    and checks.keys() <= set(contract.required_checks)
                    and all(type(value) is bool for value in checks.values()),
                    "held-out attempt has invalid objective values or checks",
                )
        return pairs

    def review(self, *, approved: bool, reviewer_ref: str) -> dict[str, Any]:
        """Record explicit review. The incumbent is retained in the round artifacts."""
        _require(type(approved) is bool, "review must say whether the candidate was approved")
        _identifier(reviewer_ref, "review reference")
        with self._doing("review") as (plan, stages):
            _require("evaluation" in stages, "evaluate the proposal before review")
            assessment = stages["evaluation"]
            _require(
                not approved or assessment["reviewable_improvement"],
                "approval requires a changed policy with a verified held-out improvement",
            )
            if "review" in stages:
                existing = stages["review"]
                _require(
                    (existing["approved"], existing["reviewer_ref"]) == (approved, reviewer_ref),
                    "this round already has a different review",
                )
                return existing
            return self._publish(
                "review",
                assessment["sha256"],
                approved=approved,
                reviewer_ref=reviewer_ref,
                incumbent=plan["incumbent"],
                active=False,
            )
