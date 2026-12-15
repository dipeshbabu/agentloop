"""CLI commands for local learning evidence, review, and approved ordering."""

from __future__ import annotations

import json
from collections.abc import Callable
from enum import Enum
from pathlib import Path
from typing import Any

import typer

from agentloop.drift import ReviewedBaseline
from agentloop.learning_round import LearningRoundError
from agentloop.learning_workflow import (
    fit_learning_round,
    inspect_experience,
    learning_report,
    open_learning_round,
    prepare_learning_round,
    read_learning_artifact,
)
from agentloop.promotion_types import OperatorApproval
from agentloop.strategy_versions import StrategyRegistry, propose_strategy

learning_app = typer.Typer(help="Prepare and review bounded offline learning rounds")
strategy_app = typer.Typer(help="Manage reviewed ordering strategies")
learning_app.add_typer(strategy_app, name="strategy")


class ReviewDecision(str, Enum):
    approve = "approve"
    reject = "reject"


def _emit(action: Callable[[], dict[str, Any]], as_json: bool) -> None:
    try:
        result = action()
    except KeyboardInterrupt:
        typer.echo("Interrupted. Resume using the same pinned inputs and approval.", err=True)
        raise typer.Exit(130) from None
    except (KeyError, OSError, TypeError, ValueError) as error:
        raise typer.BadParameter(str(error)) from error
    if as_json:
        typer.echo(json.dumps(result, indent=2, allow_nan=False))
        return
    for field in (
        "directory",
        "state",
        "plan_sha256",
        "proposal_sha256",
        "evaluation_sha256",
        "training_sha256",
        "validation_sha256",
        "evidence_cutoff",
        "attempt_budget",
        "planned_pairs",
        "records",
        "snapshot_sha256",
        "action",
        "active",
        "sha256",
    ):
        if field in result:
            typer.echo(f"{field.replace('_', ' ')} {result[field]}")
    if "selection" in result:
        typer.echo(f"selected action {result['selection']['selected']}")
        typer.echo(f"ordering reason {result['selection']['reason'].replace('_', ' ')}")
    if "policy_changes" in result:
        typer.echo(f"cases with a different action {len(result['policy_changes'])}")
    if "acceptance" in result:
        acceptance = result["acceptance"]
        typer.echo(f"held-out verdict {acceptance['verdict']}")
        interval = acceptance.get("effect", {}).get("interval", {})
        if interval.get("status") == "computed":
            typer.echo(f"paired gain interval {interval['lower']:.2f}% to {interval['upper']:.2f}%")
    if "events" in result:
        typer.echo(f"audit events {len(result['events'])}")
    if "approved" in result:
        typer.echo(f"review approved {result['approved']}")


@learning_app.command("prepare")
def prepare_command(
    config: Path,
    root: Path = typer.Option(..., "--root"),
    training: Path = typer.Option(..., "--training"),
    validation: Path = typer.Option(..., "--validation"),
    as_json: bool = typer.Option(False, "--json"),
) -> None:
    """Freeze a round's inputs, scope, and verification budget."""
    _emit(lambda: prepare_learning_round(root, config, training, validation), as_json)


@learning_app.command("status")
def status_command(
    directory: Path,
    plan_sha256: str = typer.Option(..., "--plan-sha256"),
    revision: str = typer.Option(..., "--revision"),
    as_json: bool = typer.Option(False, "--json"),
) -> None:
    """Inspect a pinned round and its interruption records."""
    _emit(lambda: open_learning_round(directory, plan_sha256, revision).status(), as_json)


@learning_app.command("report")
def report_command(
    directory: Path,
    plan_sha256: str = typer.Option(..., "--plan-sha256"),
    revision: str = typer.Option(..., "--revision"),
    as_json: bool = typer.Option(False, "--json"),
) -> None:
    """Read the proposed ordering, uncertainty, comparison, and review."""
    _emit(lambda: learning_report(open_learning_round(directory, plan_sha256, revision)), as_json)


@learning_app.command("fit")
@learning_app.command("resume")
def fit_command(
    directory: Path,
    training: Path,
    validation: Path,
    approve: str = typer.Option(..., "--approve", help="Exact round plan SHA-256"),
    revision: str = typer.Option(..., "--revision"),
    as_json: bool = typer.Option(False, "--json"),
) -> None:
    """Fit or resume an approved offline round with its frozen snapshots."""
    _emit(
        lambda: fit_learning_round(
            open_learning_round(directory, approve, revision), training, validation
        ),
        as_json,
    )


@learning_app.command("evaluate")
def evaluate_command(
    directory: Path,
    evidence: Path,
    approve: str = typer.Option(..., "--approve", help="Exact round plan SHA-256"),
    evidence_sha256: str = typer.Option(..., "--evidence-sha256"),
    revision: str = typer.Option(..., "--revision"),
    as_json: bool = typer.Option(False, "--json"),
) -> None:
    """Evaluate the host's pinned, independently scored trial evidence."""

    def evaluate():
        round_ = open_learning_round(directory, approve, revision)
        round_.evaluate(
            read_learning_artifact(evidence, "held-out evidence"), expected_sha256=evidence_sha256
        )
        return learning_report(round_)

    _emit(evaluate, as_json)


@learning_app.command("review")
def review_command(
    directory: Path,
    decision: ReviewDecision = typer.Option(..., "--decision"),
    reviewer_ref: str = typer.Option(..., "--review-ref"),
    evaluation_sha256: str = typer.Option(..., "--evaluation-sha256"),
    plan_sha256: str = typer.Option(..., "--plan-sha256"),
    revision: str = typer.Option(..., "--revision"),
    as_json: bool = typer.Option(False, "--json"),
) -> None:
    """Record a decision for an exact evaluation receipt."""

    def review():
        round_ = open_learning_round(directory, plan_sha256, revision)
        if round_.status()["stages"].get("evaluation") != evaluation_sha256:
            raise LearningRoundError("review must match the exact evaluation digest")
        return round_.review(approved=decision is ReviewDecision.approve, reviewer_ref=reviewer_ref)

    _emit(review, as_json)


@learning_app.command("experience")
def experience_command(
    snapshot: Path,
    project: str = typer.Option(..., "--project"),
    as_json: bool = typer.Option(False, "--json"),
) -> None:
    """Summarize one project-scoped experience snapshot."""
    _emit(lambda: inspect_experience(snapshot, project), as_json)


@strategy_app.command("propose")
def strategy_propose_command(
    directory: Path,
    baseline: Path = typer.Option(..., "--baseline"),
    scope: str = typer.Option(..., "--scope"),
    max_age_s: int = typer.Option(..., "--max-age-s"),
    plan_sha256: str = typer.Option(..., "--plan-sha256"),
    revision: str = typer.Option(..., "--revision"),
    as_json: bool = typer.Option(False, "--json"),
) -> None:
    """Read an inactive strategy proposal for an approved scope."""
    _emit(
        lambda: propose_strategy(
            open_learning_round(directory, plan_sha256, revision),
            scope=scope,
            baseline=ReviewedBaseline.from_dict(read_learning_artifact(baseline, "drift baseline")),
            max_age_s=max_age_s,
        ),
        as_json,
    )


@strategy_app.command("activate")
def strategy_activate_command(
    directory: Path,
    root: Path = typer.Option(..., "--root"),
    baseline: Path = typer.Option(..., "--baseline"),
    approval: Path = typer.Option(..., "--approval"),
    scope: str = typer.Option(..., "--scope"),
    max_age_s: int = typer.Option(..., "--max-age-s"),
    plan_sha256: str = typer.Option(..., "--plan-sha256"),
    revision: str = typer.Option(..., "--revision"),
    expected_active: str | None = typer.Option(None, "--expected-active"),
    as_json: bool = typer.Option(False, "--json"),
) -> None:
    """Activate ordering under a separate, exact operator approval."""

    def activate():
        round_ = open_learning_round(directory, plan_sha256, revision)
        registry = StrategyRegistry(root, project_id=round_.path.parent.name, scope=scope)
        return registry.activate(
            round_,
            baseline=ReviewedBaseline.from_dict(read_learning_artifact(baseline, "drift baseline")),
            max_age_s=max_age_s,
            approval=OperatorApproval(**read_learning_artifact(approval, "operator approval")),
            expected_active=expected_active,
        )

    _emit(activate, as_json)


@strategy_app.command("audit")
def strategy_audit_command(
    root: Path,
    project: str = typer.Option(..., "--project"),
    scope: str = typer.Option(..., "--scope"),
    as_json: bool = typer.Option(False, "--json"),
) -> None:
    """Read a strategy registry's audit receipts."""
    _emit(lambda: StrategyRegistry(root, project_id=project, scope=scope).audit(), as_json)


@strategy_app.command("rollback")
def strategy_rollback_command(
    root: Path,
    project: str = typer.Option(..., "--project"),
    scope: str = typer.Option(..., "--scope"),
    expected_active: str = typer.Option(..., "--expected-active"),
    review_ref: str = typer.Option(..., "--review-ref"),
    as_json: bool = typer.Option(False, "--json"),
) -> None:
    """Restore the exact prior ordering after an explicit host decision."""
    _emit(
        lambda: StrategyRegistry(root, project_id=project, scope=scope).rollback(
            expected_active=expected_active, review_ref=review_ref
        ),
        as_json,
    )
