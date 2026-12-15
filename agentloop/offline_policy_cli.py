"""Read-only command for evaluating frozen offline policy artifacts."""

from __future__ import annotations

import json
from pathlib import Path

import typer

from agentloop.offline_policy import OfflinePolicyError
from agentloop.offline_policy_files import PolicyArtifactError, evaluate_policy_files

policy_app = typer.Typer(help="Evaluate frozen policies on offline evidence.")


@policy_app.command("evaluate")
def evaluate_command(
    protocol: Path = typer.Option(..., "--protocol", help="Frozen evaluation protocol JSON."),
    policy: Path = typer.Option(..., "--policy", help="Frozen policy decision table JSON."),
    evidence: Path = typer.Option(
        ..., "--evidence", help="Recorded fixture or logging evidence JSON."
    ),
) -> None:
    """Print a JSON evaluation report from three local artifact files."""
    try:
        report = evaluate_policy_files(protocol, policy, evidence)
    except PolicyArtifactError as error:
        typer.echo(f"Invalid value for --{error.field}. {error}", err=True)
        raise typer.Exit(2) from None
    except OfflinePolicyError as error:
        typer.echo(f"Offline policy evaluation failed. {error}", err=True)
        raise typer.Exit(2) from None
    typer.echo(json.dumps(report, indent=2, allow_nan=False))
