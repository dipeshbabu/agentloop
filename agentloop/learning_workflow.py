"""File-backed input and review views for the learning CLI and MCP tools."""

from __future__ import annotations

from collections import Counter
from collections.abc import Callable
from pathlib import Path
from typing import Any

from agentloop.acceptance import AcceptanceContract
from agentloop.experience_ledger import import_snapshot
from agentloop.interoperability.validation import ImportLimits, parse_json_bytes
from agentloop.learning_round import LearningRound, LearningRoundError
from agentloop.optimization_search import Objective

CONFIG_SCHEMA = "agentloop.learning_round_inputs/v1"
_LIMITS = ImportLimits(max_json_bytes=32 * 1024 * 1024, max_nodes=2_500_000)
_CONFIG_KEYS = frozenset(
    {
        "project_id",
        "round_id",
        "application_id",
        "evidence_kind",
        "versions",
        "protocol",
        "case_digests",
        "action_order",
        "acceptance",
        "objective",
        "attempt_budget",
        "previous_review",
    }
)


def read_learning_artifact(path: Path, field: str) -> dict[str, Any]:
    if not path.is_file():
        raise LearningRoundError(f"{field} must be an existing JSON file")
    try:
        with path.open("rb") as stream:
            value = parse_json_bytes(stream.read(_LIMITS.max_json_bytes + 1), _LIMITS)
    except (OSError, ValueError) as error:
        raise LearningRoundError(f"invalid {field}: {error}") from error
    if not isinstance(value, dict):
        raise LearningRoundError(f"{field} must contain a JSON object")
    return value


def prepare_learning_round(
    root: Path, config: Path, training: Path, validation: Path
) -> dict[str, Any]:
    values = read_learning_artifact(config, "round config")
    if (
        values.pop("schema", None) != CONFIG_SCHEMA
        or set(values) - _CONFIG_KEYS
        or _CONFIG_KEYS - {"previous_review"} - values.keys()
    ):
        raise LearningRoundError("round config has an unsupported schema or missing/extra fields")
    try:
        values["acceptance"] = AcceptanceContract(**values["acceptance"])
        values["objective"] = Objective(**values["objective"])
        if isinstance(values.get("previous_review"), list):
            values["previous_review"] = tuple(values["previous_review"])
        round_ = LearningRound.prepare(
            root,
            training=read_learning_artifact(training, "training snapshot"),
            validation=read_learning_artifact(validation, "validation snapshot"),
            **values,
        )
    except (TypeError, KeyError) as error:
        raise LearningRoundError("invalid round acceptance, objective, or configuration") from error
    return {**round_.status(), "directory": str(round_.path)}


def open_learning_round(directory: Path, plan_sha256: str, revision: str) -> LearningRound:
    path = directory.resolve()
    return LearningRound.open(
        path.parent.parent,
        project_id=path.parent.name,
        round_id=path.name,
        plan_sha256=plan_sha256,
        revision=revision,
    )


def learning_report(round_: LearningRound) -> dict[str, Any]:
    """Return the review data without embedding raw prospective outcomes."""
    plan = round_._plan()
    stages = round_._chain()
    report: dict[str, Any] = {
        "plan_sha256": round_.plan_sha256,
        "state": next(reversed(stages), "prepared"),
        "training_sha256": plan["training_sha256"],
        "validation_sha256": plan["validation_sha256"],
        "evidence_cutoff": plan["evidence_cutoff"],
        "attempt_budget": plan["attempt_budget"],
        "planned_pairs": len(plan["incumbent"]["decisions"]) * plan["acceptance"]["repetitions"],
        "incumbent": plan["incumbent"],
    }
    if proposal := stages.get("proposal"):
        report.update(
            proposal_sha256=proposal["sha256"],
            candidate=proposal["candidate"],
            selection=proposal["selection"],
            validation=proposal["validation"],
            policy_changes=[
                {"case_id": case, "incumbent": action, "candidate": other}
                for case, action in plan["incumbent"]["decisions"].items()
                if (other := proposal["candidate"]["decisions"][case]) != action
            ],
        )
    if evaluation := stages.get("evaluation"):
        report.update(
            evaluation_sha256=evaluation["sha256"],
            evidence_sha256=evaluation["evidence_sha256"],
            acceptance=evaluation["acceptance"],
            reviewable_improvement=evaluation["reviewable_improvement"],
            attempts=evaluation["attempts"],
        )
    if review := stages.get("review"):
        report["review"] = review
    return report


def fit_learning_round(
    round_: LearningRound,
    training: Path,
    validation: Path,
    *,
    cancelled: Callable[[], bool] | None = None,
) -> dict[str, Any]:
    round_.fit(
        read_learning_artifact(training, "training snapshot"),
        read_learning_artifact(validation, "validation snapshot"),
        cancelled=cancelled,
    )
    return learning_report(round_)


def inspect_experience(path: Path, project_id: str) -> dict[str, Any]:
    snapshot = import_snapshot(
        read_learning_artifact(path, "experience snapshot"), project_id=project_id
    )
    records = snapshot["records"]
    return {
        "project_id": project_id,
        "snapshot_sha256": snapshot["snapshot_sha256"],
        "records": len(records),
        "groups": len(
            {(row["scope"]["application_id"], row["scope"]["task_group_id"]) for row in records}
        ),
        "outcomes": dict(sorted(Counter(row["outcome"]["status"] for row in records).items())),
        "evidence_kinds": dict(
            sorted(Counter(row["scope"]["evidence_kind"] for row in records).items())
        ),
    }
