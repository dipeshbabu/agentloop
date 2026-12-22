"""Init, plan, status and review for optimization sessions (issue #441).

The CLI (``agentloop session ...``) and the MCP server share these functions,
so both produce the same structured results.

``init_config``
    Write a starting config from a workload: a tuning and held-out split, the
    runner, a default acceptance contract and budget. No passes are enabled,
    so a session from it reports findings and abstains until you declare them.
``plan_session``
    A dry run. It validates the config and reports what would run and where:
    - the commit it would run at, and whether the checkout has uncommitted
      changes;
    - the runner argv and the names of the environment variables it gets;
    - the budget, time limit and task counts;
    - the most held-out runs it will make.

    The ``plan_id`` it returns is what an approval names. Running with an
    approval that doesn't match the current plan is refused. So is running
    after the config, commit, runner, budget, workload, passes or output
    directory changed.
``session_status``
    Where a session is, and whether its records are intact. Read-only.
``review_session``
    The verdict with its evidence. ``verified_improvement`` is true only when
    the records are intact, the session finished, and its held-out evidence
    met the frozen acceptance contract. A validation command that exits zero,
    a proposed candidate and an estimate are each not enough.
"""

from __future__ import annotations

import json
import math
import os
import shlex
from pathlib import Path
from typing import Any

from agentloop.acceptance import AcceptanceContract
from agentloop.optimization_search import SearchBudget
from agentloop.optimization_session import (
    CONFIG_SCHEMA,
    Session,
    SessionError,
    _freeze,
    _git,
    _read,
    _sha,
    load_config,
)

DEFAULT_ACCEPTANCE = {"min_improvement_pct": 10.0, "min_quality": 1.0, "repetitions": 2,
                      "min_tasks": 5}  # fmt: skip
DEFAULT_BUDGET = {"max_attempts": 200, "max_elapsed_s": 1800}


def init_config(
    path: str | os.PathLike[str],
    *,
    workload: str | os.PathLike[str],
    runner: str | list[str],
    repo: str | os.PathLike[str] = ".",
    held_out_share: float = 2 / 3,
) -> dict[str, Any]:
    """Write a starting config next to ``path``; never overwrites an existing file."""
    from agentloop.improvement_capture import read_workload

    target = Path(path).resolve()
    if target.exists():
        raise SessionError(f"{target} already exists")
    if not 0 < held_out_share < 1:
        raise SessionError("held_out_share must be between 0 and 1")
    argv = shlex.split(runner) if isinstance(runner, str) else list(runner)
    if not argv or not all(isinstance(part, str) and part for part in argv):
        raise SessionError("runner must be a command")
    base = target.parent
    try:
        tasks = read_workload(Path(workload).resolve())["tasks"]
    except ValueError as error:
        raise SessionError(f"workload: {error}") from None
    ids = sorted(task["id"] for task in tasks)
    if len(ids) < 3:
        raise SessionError("the workload needs at least 3 tasks to split")
    held = max(1, min(len(ids) - 1, math.ceil(len(ids) * held_out_share)))
    # Every third id goes to tuning first, so both splits span the workload's order.
    tuning = [task for index, task in enumerate(ids) if index % 3 == 0][: len(ids) - held]
    tuning += [task for task in ids if task not in tuning][: len(ids) - held - len(tuning)]
    config = {
        "schema": CONFIG_SCHEMA,
        "repo": os.path.relpath(Path(repo).resolve(), base).replace(os.sep, "/"),
        "workload": os.path.relpath(Path(workload).resolve(), base).replace(os.sep, "/"),
        "tuning": tuning,
        "held_out": [task for task in ids if task not in tuning],
        "runner": argv,
        "objective": "runtime_ms",
        "effects": {},
        "passes": {},
        "acceptance": {**DEFAULT_ACCEPTANCE, "min_tasks": min(5, len(ids) - len(tuning))},
        "budget": dict(DEFAULT_BUDGET),
        "timeout_s": 120,
    }
    target.write_text(json.dumps(config, indent=2) + "\n", encoding="utf-8", newline="\n")
    load_config(target)  # fail now, not at plan time, if it can't be used
    return {"config": str(target), "tuning": len(tuning),
            "held_out": len(ids) - len(tuning), "passes": [],
            "next": f"agentloop session plan {target.name} --out DIR"}  # fmt: skip


def plan_session(config_path: str | os.PathLike[str], out: str | os.PathLike[str]) -> dict:
    """Dry run: validate, and describe exactly what an approved run would do."""
    root = Path(out).resolve()
    frozen = _freeze(config_path, root)
    config = frozen["config"]
    repo = Path(frozen["repo"])
    dirty = _git(["status", "--porcelain=v1", "--untracked-files=no"], repo).strip()
    acceptance = config["acceptance"]
    repetitions = AcceptanceContract(**acceptance).repetitions
    warnings = []
    if dirty:
        warnings.append(
            "the checkout has uncommitted changes; sessions run the committed revision only"
        )
    if root.exists() and any(root.iterdir()):
        warnings.append(f"{root} is not empty; a new session needs an empty directory")
    if not config.get("passes"):
        warnings.append("no passes are configured, so every finding will abstain")
    max_attempts = SearchBudget(**config.get("budget", {})).max_attempts
    least = len(config["tuning"]) + 2 * len(config["held_out"]) * repetitions
    covers = max_attempts >= least
    if not covers:
        warnings.append(
            f"max_attempts is {max_attempts}, but the baseline and held-out runs alone need "
            f"{least}, before any candidate is tried; the session will end incomplete. "
            "Raise max_attempts or use fewer held-out tasks or repetitions"
        )
    return {
        "schema": "agentloop.session_plan/v1",
        "plan_id": frozen["plan_id"],
        "dry_run": True,
        "out": str(root),
        "repo": str(repo),
        "source_revision": frozen["source_revision"],
        "uncommitted_changes": bool(dirty),
        "runs": {
            "command": config["runner"],
            "where": "a temporary git worktree per run, never your checkout",
            "env_names": sorted(config.get("env", {})),
            "inherit_env": bool(config.get("inherit_env", False)),
            "timeout_s": config.get("timeout_s", 120),
        },
        "tasks": {"tuning": len(config["tuning"]), "held_out": len(config["held_out"])},
        "budget": config.get("budget", {}),
        "max_held_out_runs": 2 * len(config["held_out"]) * repetitions,
        "least_attempts": least,
        "budget_covers_held_out": covers,
        "scorers": {name: item["sha256"] for name, item in frozen.get("scorers", {}).items()},
        "acceptance": acceptance,
        "passes": sorted(config.get("passes", {})),
        "pass_versions": frozen["pass_versions"],
        "applies_changes": False,
        "warnings": warnings,
        "approve_with": f"agentloop session run CONFIG --out {root} --approve {frozen['plan_id']}",
    }


def session_status(directory: str | os.PathLike[str]) -> dict[str, Any]:
    """State, progress and integrity of a session directory. Read-only."""
    session = Session(Path(directory).resolve())
    if not session.state_path.is_file():
        raise SessionError(f"{directory} has no session.json")
    data = session.data()
    frozen = data.get("frozen") or {}
    try:
        checked = session.verify(check_revision=False)
        pinned = data.get("search_sha256")
        if pinned is not None:
            search_path = session.root / "search.json"
            if search_path.is_file():
                if _sha(_read(search_path)) != pinned:
                    raise SessionError("the completed search report was changed")
            elif data["state"] == "reported":
                raise SessionError("the completed search report is missing")
        integrity: dict[str, Any] = {"intact": True}
    except SessionError as error:
        checked = None
        integrity = {"intact": False, "problem": str(error)}
    head = None
    if frozen.get("repo"):
        try:
            head = _git(["rev-parse", "HEAD"], Path(frozen["repo"])).strip()
        except SessionError:
            head = None
    moved = head is not None and head != frozen.get("source_revision")
    report_path = session.root / "report.json"
    report = _read(report_path) if report_path.is_file() else None
    return {
        "schema": "agentloop.session_status/v1",
        "directory": str(session.root),
        "state": data.get("state"),
        "plan_id": frozen.get("plan_id"),
        "source_revision": frozen.get("source_revision"),
        "attempts": checked["attempts"] if checked else None,
        "interrupted": data.get("last_stop"),
        **(
            {"search_checkpoint": data["last_search_checkpoint"]}
            if "last_search_checkpoint" in data
            else {}
        ),  # fmt: skip
        "integrity": integrity,
        # Resuming needs the frozen commit; a finished session's records don't.
        "checkout_moved": moved,
        "verdict": report.get("verdict") if report else None,
        "finished": data.get("state") == "reported",
        "next": (
            f"agentloop session review {session.root}"
            if data.get("state") == "reported"
            else f"agentloop session resume {session.root} --approve {frozen.get('plan_id')}"
        ),
    }


def review_session(directory: str | os.PathLike[str]) -> dict[str, Any]:
    """The verdict and its evidence, with ``verified_improvement`` decided fail-closed."""
    status = session_status(directory)
    root = Path(status["directory"])
    report = _read(root / "report.json") if (root / "report.json").is_file() else None
    reasons = []
    if not status["integrity"]["intact"]:
        reasons.append(
            f"the session's records failed verification: {status['integrity']['problem']}"
        )
    if not status["finished"] or report is None:
        reasons.append("the session hasn't finished; resume it to get a verdict")
    search = _read(root / "search.json") if (root / "search.json").is_file() else {}
    acceptance = (report or {}).get("acceptance") or {}
    if report is not None:
        if report.get("verdict") != "recommend_for_review":
            reasons.append(f"the verdict is {report.get('verdict')}: {report.get('reason')}")
        if acceptance.get("verdict") != "accepted":
            reasons.append("no held-out evidence met the frozen acceptance contract")
        decision = (search.get("decision") or {}).get("status")
        if decision != report.get("verdict"):
            reasons.append("the report's verdict doesn't match the recorded search decision")
        if (search.get("decision", {}).get("recommendation") or []) != (
            report.get("recommendation") or []
        ):
            reasons.append("the report's recommendation differs from the recorded search")
        if (search.get("held_out") or {}).get("acceptance") != report.get("acceptance"):
            reasons.append("the report's acceptance differs from the recorded held-out evidence")
    interval = (acceptance.get("effect") or {}).get("interval") or {}
    return {
        "schema": "agentloop.session_review/v1",
        "directory": str(root),
        "verdict": (report or {}).get("verdict"),
        "reason": (report or {}).get("reason"),
        "verified_improvement": not reasons,
        "not_verified_because": reasons,
        "recommendation": (report or {}).get("recommendation") or [],
        "measured": {
            "held_out_pairs": acceptance.get("pairs"),
            "improvement_interval_pct": [interval.get("lower"), interval.get("upper")]
            if interval
            else None,
            "acceptance": acceptance.get("verdict"),
        },
        "bindings": [
            {key: item.get(key) for key in ("rule_id", "pass", "status", "candidate", "tasks")}
            | ({"reasons": (item.get("reasons") or [])[:3]} if item.get("reasons") else {})
            for item in (report or {}).get("bindings", [])
        ],
        "candidates": {
            name: {
                "pass": c["pass"]["id"],
                "diff": c["diff"],
                "estimate": (c.get("evidence") or {}).get("predicted_savings"),
            }
            for name, c in ((report or {}).get("candidates") or {}).items()
        },  # fmt: skip
        "shadow_proposals": sorted(((report or {}).get("shadow_proposals") or {})),
        "prediction_check": (report or {}).get("prediction_check") or [],
        "applied": False,
        "how_to_apply": (report or {}).get("how_to_apply") or [],
        "integrity": status["integrity"],
    }


__all__ = ["init_config", "plan_session", "review_session", "session_status"]
