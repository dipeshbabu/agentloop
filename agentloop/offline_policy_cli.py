"""Read-only command for evaluating frozen offline policy artifacts."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any, NoReturn

import typer

from agentloop.interoperability.validation import (
    ImportLimits,
    ImportValidationError,
    parse_json_bytes,
)
from agentloop.offline_policy import (
    FIXTURE_SCHEMA,
    LOG_SCHEMA,
    OfflinePolicyError,
    evaluate_logged_policy,
    replay_fixture_policy,
)

policy_app = typer.Typer(help="Evaluate frozen policies on offline evidence.")
_LIMITS = ImportLimits()
_EVALUATORS = {FIXTURE_SCHEMA: replay_fixture_policy, LOG_SCHEMA: evaluate_logged_policy}


def _artifact_error(option: str, message: str) -> NoReturn:
    typer.echo(f"Invalid value for {option}. {message}", err=True)
    raise typer.Exit(2)


def _read_artifact(path: Path, option: str) -> dict[str, Any]:
    try:
        if not path.is_file():
            _artifact_error(option, "Choose an existing regular JSON file.")
        with path.open("rb") as stream:
            data = stream.read(_LIMITS.max_json_bytes + 1)
        payload = parse_json_bytes(data, _LIMITS)
    except OSError:
        _artifact_error(option, "Could not read the JSON file.")
    except ImportValidationError as error:
        _artifact_error(option, str(error))
    if not isinstance(payload, dict):
        _artifact_error(option, "Expected a JSON object.")
    return payload


@policy_app.command("evaluate")
def evaluate_command(
    protocol: Path = typer.Option(..., "--protocol", help="Frozen evaluation protocol JSON."),
    policy: Path = typer.Option(..., "--policy", help="Frozen policy decision table JSON."),
    evidence: Path = typer.Option(
        ..., "--evidence", help="Recorded fixture or logging evidence JSON."
    ),
) -> None:
    """Print a JSON evaluation report from three local artifact files."""
    frozen = _read_artifact(protocol, "--protocol")
    decision_table = _read_artifact(policy, "--policy")
    observed = _read_artifact(evidence, "--evidence")
    schema = observed.get("schema")
    if not isinstance(schema, str) or schema not in _EVALUATORS:
        _artifact_error("--evidence", f"Evidence schema must be {FIXTURE_SCHEMA} or {LOG_SCHEMA}.")
    try:
        report = _EVALUATORS[schema](frozen, decision_table, observed)
    except OfflinePolicyError as error:
        typer.echo(f"Offline policy evaluation failed. {error}", err=True)
        raise typer.Exit(2) from None
    typer.echo(json.dumps(report, indent=2, allow_nan=False))
