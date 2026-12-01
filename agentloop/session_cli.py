"""``agentloop session``: run, resume and verify optimization sessions (issue #437)."""

from __future__ import annotations

import json
import threading
from pathlib import Path

import typer

session_app = typer.Typer(
    help="Run a resumable optimization session from one host config: baseline, findings, "
    "candidates, a bounded search and a verdict. Nothing is applied."
)


def _print_report(report: dict) -> None:
    typer.echo(f"Verdict: {report['verdict']}")
    if report.get("reason"):
        typer.echo(f"Reason: {report['reason']}")
    for name in report.get("recommendation") or []:
        typer.echo(f"Recommended for review: candidate {name}")
    typer.echo("Nothing was applied.")


def _run(action) -> None:
    from agentloop.optimization_session import SessionError

    cancel = threading.Event()
    try:
        report = action(cancel)
    except KeyboardInterrupt:
        cancel.set()
        typer.echo("Interrupted. Resume with: agentloop session resume DIR", err=True)
        raise typer.Exit(130) from None
    except SessionError as error:
        typer.echo(f"Session error: {error}", err=True)
        raise typer.Exit(2) from None
    if report.get("status") == "interrupted":
        typer.echo(f"Interrupted. Resume with: agentloop session resume {report['resume']}")
        raise typer.Exit(130)
    _print_report(report)


@session_app.command("run")
def run_command(
    config: Path = typer.Argument(..., help="Session config (agentloop.session_config/v1)."),
    out: Path = typer.Option(..., "--out", help="New, empty directory for the session."),
) -> None:
    """Freeze the config and run the session to a verdict."""
    from agentloop.optimization_session import run_session

    _run(lambda cancel: run_session(config, out, cancel=cancel, progress=typer.echo))


@session_app.command("resume")
def resume_command(
    directory: Path = typer.Argument(..., help="An interrupted session directory."),
) -> None:
    """Continue an interrupted session; recorded attempts are replayed, not rerun."""
    from agentloop.optimization_session import run_session

    _run(lambda cancel: run_session(None, directory, resume=True, cancel=cancel,
                                    progress=typer.echo))  # fmt: skip


@session_app.command("verify")
def verify_command(
    directory: Path = typer.Argument(..., help="A session directory."),
) -> None:
    """Check a session's frozen state, journal and candidates for changes."""
    from agentloop.optimization_session import Session, SessionError

    try:
        result = Session.open(directory).verify()
    except SessionError as error:
        typer.echo(f"Session error: {error}", err=True)
        raise typer.Exit(2) from None
    typer.echo(json.dumps(result))
