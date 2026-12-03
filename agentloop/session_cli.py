"""``agentloop session``: init, plan, run, status, review, resume and verify (issues #437, #441)."""

from __future__ import annotations

import json
import threading
from pathlib import Path
from typing import Any, NoReturn

import typer

session_app = typer.Typer(
    help="Optimize an agent in a resumable session: init a config, plan (a dry run), run with "
    "the plan's approval id, then check status and review the verdict. Nothing is applied."
)

APPROVE_HELP = (
    "The plan id from `agentloop session plan` (or `session status` when resuming). Running "
    "is refused when it doesn't match the current plan."
)


def _fail(error: Exception) -> NoReturn:
    typer.echo(f"Session error: {error}", err=True)
    raise typer.Exit(2)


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
        typer.echo("Interrupted. Resume with: agentloop session resume DIR --approve ID", err=True)
        raise typer.Exit(130) from None
    except SessionError as error:
        _fail(error)
    if report.get("status") == "interrupted":
        typer.echo(f"Interrupted. Resume with: agentloop session resume {report['resume']} "
                   "--approve PLAN_ID (see `agentloop session status`)")  # fmt: skip
        raise typer.Exit(130)
    _print_report(report)


def _emit(result: dict[str, Any], as_json: bool, lines: list[str]) -> None:
    if as_json:
        typer.echo(json.dumps(result, indent=2, default=str))
    else:
        for line in lines:
            typer.echo(line)


@session_app.command("init")
def init_command(
    config: Path = typer.Argument(..., help="Where to write the new config."),
    workload: Path = typer.Option(..., "--workload", help="Workload JSON with the tasks."),
    runner: str = typer.Option(..., "--runner", help='Runner command, e.g. "{python} runner.py".'),
    repo: Path = typer.Option(Path("."), "--repo", help="The agent's git checkout."),
    as_json: bool = typer.Option(False, "--json", help="Print JSON."),
) -> None:
    """Write a starting config: a task split, the runner, and default acceptance and budget."""
    from agentloop.optimization_session import SessionError
    from agentloop.session_workflow import init_config

    try:
        result = init_config(config, workload=workload, runner=runner, repo=repo)
    except SessionError as error:
        _fail(error)
    _emit(result, as_json, [
        f"Wrote {result['config']}: {result['tuning']} tuning and {result['held_out']} "
        "held-out tasks.",
        "No passes are enabled yet; add effects and pass settings, then:",
        f"  {result['next']}",
    ])  # fmt: skip


@session_app.command("plan")
def plan_command(
    config: Path = typer.Argument(..., help="Session config (agentloop.session_config/v1)."),
    out: Path = typer.Option(..., "--out", help="The new, empty directory the run would use."),
    as_json: bool = typer.Option(False, "--json", help="Print JSON."),
) -> None:
    """Dry run: show what would run, where and within what limits, and the plan id to approve."""
    from agentloop.optimization_session import SessionError
    from agentloop.session_workflow import plan_session

    try:
        plan = plan_session(config, out)
    except SessionError as error:
        _fail(error)
    runs = plan["runs"]
    lines = [
        f"Plan {plan['plan_id']} (dry run; nothing was run)",
        f"Checkout: {plan['repo']} at {plan['source_revision']}",
        f"Runs: {' '.join(runs['command'])}  in {runs['where']}",
        f"  timeout {runs['timeout_s']} s; environment: "
        f"{', '.join(runs['env_names']) or 'minimal'}"
        + ("; inherits yours" if runs["inherit_env"] else ""),
        f"Tasks: {plan['tasks']['tuning']} tuning, {plan['tasks']['held_out']} held-out; "
        f"up to {plan['max_held_out_runs']} held-out runs",
        f"Budget: {json.dumps(plan['budget'])}",
        f"Passes: {', '.join(plan['passes']) or 'none'}",
        f"Output: {plan['out']}",
        *[f"Warning: {warning}" for warning in plan["warnings"]],
        "To run it:",
        f"  agentloop session run {config} --out {plan['out']} --approve {plan['plan_id']}",
    ]
    _emit(plan, as_json, lines)


@session_app.command("run")
def run_command(
    config: Path = typer.Argument(..., help="Session config (agentloop.session_config/v1)."),
    out: Path = typer.Option(..., "--out", help="New, empty directory for the session."),
    approve: str = typer.Option(..., "--approve", help=APPROVE_HELP),
) -> None:
    """Run an approved plan to a verdict. Nothing is applied."""
    from agentloop.optimization_session import run_session

    _run(lambda cancel: run_session(config, out, cancel=cancel, progress=typer.echo,
                                    approval=approve))  # fmt: skip


@session_app.command("resume")
def resume_command(
    directory: Path = typer.Argument(..., help="An interrupted session directory."),
    approve: str = typer.Option(..., "--approve", help=APPROVE_HELP),
) -> None:
    """Continue an interrupted session; recorded attempts are replayed, not rerun."""
    from agentloop.optimization_session import run_session

    _run(lambda cancel: run_session(None, directory, resume=True, cancel=cancel,
                                    progress=typer.echo, approval=approve))  # fmt: skip


@session_app.command("status")
def status_command(
    directory: Path = typer.Argument(..., help="A session directory."),
    as_json: bool = typer.Option(False, "--json", help="Print JSON."),
) -> None:
    """Where a session is and whether its records are intact. Runs nothing."""
    from agentloop.optimization_session import SessionError
    from agentloop.session_workflow import session_status

    try:
        status = session_status(directory)
    except SessionError as error:
        _fail(error)
    integrity = status["integrity"]
    _emit(status, as_json, [
        f"State: {status['state']}; attempts recorded: {status['attempts']}",
        f"Plan: {status['plan_id']}",
        "Records: intact" if integrity["intact"] else f"Records: CHANGED ({integrity['problem']})",
        *(["Checkout: moved from the frozen commit; resuming needs it back"]
          if status["checkout_moved"] and not status["finished"] else []),
        f"Verdict: {status['verdict'] or 'not yet'}",
        f"Next: {status['next']}",
    ])  # fmt: skip


@session_app.command("review")
def review_command(
    directory: Path = typer.Argument(..., help="A session directory."),
    as_json: bool = typer.Option(False, "--json", help="Print JSON."),
) -> None:
    """The verdict and its evidence. Exits 1 unless the improvement is verified."""
    from agentloop.optimization_session import SessionError
    from agentloop.session_workflow import review_session

    try:
        review = review_session(directory)
    except SessionError as error:
        _fail(error)
    measured = review["measured"]
    lines = [
        f"Verdict: {review['verdict']}" + (f" ({review['reason']})" if review["reason"] else ""),
        f"Verified improvement: {'yes' if review['verified_improvement'] else 'no'}",
        *[f"  not verified: {reason}" for reason in review["not_verified_because"]],
    ]
    if measured["improvement_interval_pct"]:
        lower, upper = measured["improvement_interval_pct"]
        if isinstance(lower, int | float) and isinstance(upper, int | float):
            lines.append(f"Measured on {measured['held_out_pairs']} held-out pairs: "
                         f"{lower:.2f}% to {upper:.2f}% improvement")  # fmt: skip
        else:
            lines.append(f"Measured on {measured['held_out_pairs']} held-out pairs: "
                         "the improvement interval wasn't computed")  # fmt: skip
    for item in review["bindings"]:
        lines.append(f"  {item['rule_id']} -> {item.get('pass') or '-'}: {item['status']}"
                     + (f" ({item['candidate']})" if item.get("candidate") else ""))  # fmt: skip
    lines += [f"Apply after review: {command}" for command in review["how_to_apply"]]
    lines.append("Nothing was applied.")
    _emit(review, as_json, lines)
    if not review["verified_improvement"]:
        raise typer.Exit(1)


@session_app.command("verify")
def verify_command(
    directory: Path = typer.Argument(..., help="A session directory."),
) -> None:
    """Check a session's frozen state, journal and candidates for changes."""
    from agentloop.optimization_session import Session, SessionError

    try:
        result = Session.open(directory).verify()
    except SessionError as error:
        _fail(error)
    typer.echo(json.dumps(result))
