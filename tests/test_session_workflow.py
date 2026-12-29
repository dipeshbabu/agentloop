"""Init, plan, approval, status and review for optimization sessions (issue #441)."""

from __future__ import annotations

import json
import os
import py_compile
import shutil
import sys
import threading
import time

import pytest

from agentloop import optimization_session
from agentloop.mcp_server import Server
from agentloop.optimization_session import Session, SessionError, run_session
from agentloop.session_workflow import init_config, plan_session, review_session, session_status
from scripts.smoke_session_workflow import run_flow
from tests.session_fixture import RUNNER, build, git, verifying

pytestmark = pytest.mark.skipif(shutil.which("git") is None, reason="git is required")


# The same flow through the CLI and stdio MCP --------------------------------------------------


def test_cli_and_mcp_reach_the_same_verdict_and_fail_closed(tmp_path):
    command = [sys.executable, "-c", "from agentloop.entrypoint import app; app()"]
    result = run_flow(command, tmp_path)
    assert result["cli"] == result["mcp"]
    assert result["cli"]["verdict"] == "recommend_for_review"
    assert result["cli"]["verified_improvement"] is True
    assert result["interrupted"] == "the time limit was reached"


# Init -----------------------------------------------------------------------------------


def test_init_writes_a_loadable_config_without_passes(tmp_path):
    config = build(tmp_path)
    workload = tmp_path / "tasks.json"
    result = init_config(tmp_path / "new.json", workload=workload,
                         runner="{python} runner.py", repo=tmp_path / "repo")  # fmt: skip
    written = json.loads((tmp_path / "new.json").read_text(encoding="utf-8"))
    assert written["passes"] == {} and written["runner"] == ["{python}", "runner.py"]
    assert not set(written["tuning"]) & set(written["held_out"])
    assert len(written["tuning"]) + len(written["held_out"]) == 9
    assert result["tuning"] == 3 and result["held_out"] == 6
    optimization_session.load_config(tmp_path / "new.json")
    with pytest.raises(SessionError, match="already exists"):
        init_config(config, workload=workload, runner="python runner.py")
    plan = plan_session(tmp_path / "new.json", tmp_path / "out")
    assert "no passes are configured" in " ".join(plan["warnings"])


# Plans and approvals ----------------------------------------------------------------------


def test_a_plan_is_a_dry_run_naming_what_would_run(tmp_path):
    config = build(tmp_path)
    plan = plan_session(config, tmp_path / "out")
    assert plan["dry_run"] and not (tmp_path / "out").exists()
    assert plan["source_revision"] == git(tmp_path / "repo", "rev-parse", "HEAD").strip()
    assert plan["runs"]["command"] == ["{python}", "runner.py"]
    assert plan["runs"]["env_names"] == ["PYTHONPATH"]  # names only, never values
    assert plan["max_held_out_runs"] == 2 * 6 * 2
    assert plan["applies_changes"] is False and len(plan["plan_id"]) == 64
    assert plan == plan_session(config, tmp_path / "out")  # deterministic


def test_the_plan_id_changes_with_anything_an_approval_covers(tmp_path):
    config = build(tmp_path)
    original = plan_session(config, tmp_path / "out")["plan_id"]
    assert plan_session(config, tmp_path / "elsewhere")["plan_id"] != original
    data = json.loads(config.read_text(encoding="utf-8"))
    config.write_text(json.dumps({**data, "budget": {"max_attempts": 999}}), encoding="utf-8")
    assert plan_session(config, tmp_path / "out")["plan_id"] != original
    config.write_text(json.dumps(data), encoding="utf-8")
    assert plan_session(config, tmp_path / "out")["plan_id"] == original
    repo = tmp_path / "repo"
    (repo / "notes.txt").write_text("x", encoding="utf-8")
    git(repo, "add", "notes.txt")
    git(repo, "commit", "-qm", "move the revision")
    assert plan_session(config, tmp_path / "out")["plan_id"] != original


def test_uncommitted_changes_are_warned_about(tmp_path):
    config = build(tmp_path)
    (tmp_path / "repo/app/agent.py").write_text("# edited\n", encoding="utf-8")
    plan = plan_session(config, tmp_path / "out")
    assert plan["uncommitted_changes"] is True
    assert "committed revision only" in " ".join(plan["warnings"])


def test_a_mismatched_approval_runs_nothing(tmp_path):
    config = build(tmp_path)
    with pytest.raises(SessionError, match="doesn't match the current plan"):
        run_session(config, tmp_path / "out", approval="0" * 64)
    assert not (tmp_path / "out").exists()


def test_resume_needs_the_sessions_own_plan_id(tmp_path):
    config = build(tmp_path)
    plan = plan_session(config, tmp_path / "out")
    Session.create(config, tmp_path / "out", approval=plan["plan_id"])
    with pytest.raises(SessionError, match="doesn't match this session's plan"):
        run_session(None, tmp_path / "out", resume=True, approval="1" * 64)


def test_resume_refuses_when_the_installed_passes_changed(tmp_path, monkeypatch):
    config = build(tmp_path)
    plan = plan_session(config, tmp_path / "out")
    Session.create(config, tmp_path / "out", approval=plan["plan_id"])
    from agentloop import transformations

    real = transformations.default_registry

    def changed():
        registry = real()
        registry._passes["config.json_set"] = transformations.JSON_SET.__class__(
            **{**transformations.JSON_SET.__dict__, "version": "99"}
        )
        return registry

    monkeypatch.setattr(transformations, "default_registry", changed)
    with pytest.raises(SessionError, match="passes differ"):
        run_session(None, tmp_path / "out", resume=True, approval=plan["plan_id"])


def test_resuming_a_frozen_session_ignores_new_unplanned_passes(tmp_path, monkeypatch):
    from agentloop import transformations
    from agentloop.constrained_passes import BATCH_PASS, ROUTE_PASS

    real = transformations.default_registry
    extra = {BATCH_PASS, ROUTE_PASS}
    config = build(
        tmp_path, tuning=["t1"], held_out=["h1", "h2"],
        acceptance={"min_improvement_pct": 5, "min_quality": 1, "min_tasks": 2, "repetitions": 1},
    )  # fmt: skip
    out = tmp_path / "out"
    registry = real()
    prior = transformations.PassRegistry(
        [registry.get(row["id"]) for row in registry.contracts() if row["id"] not in extra]
    )
    with monkeypatch.context() as temporary:
        temporary.setattr(transformations, "default_registry", lambda: prior)
        frozen = Session.create(config, out)
    result = run_session(None, out, resume=True)
    assert frozen.data()["state"] == "reported"
    assert all(row.get("pass") not in extra for row in result["bindings"])


def test_an_edited_frozen_plan_is_detected(tmp_path):
    config = build(tmp_path)
    Session.create(config, tmp_path / "out")
    path = tmp_path / "out/session.json"
    data = json.loads(path.read_text(encoding="utf-8"))
    data["frozen"]["out"] = str(tmp_path / "other")
    path.write_text(json.dumps(data), encoding="utf-8")
    with pytest.raises(SessionError, match="frozen plan was changed"):
        Session.open(tmp_path / "out")


# Status and review ------------------------------------------------------------------------


def test_an_unfinished_session_is_never_verified(tmp_path):
    config = build(tmp_path)
    Session.create(config, tmp_path / "out")
    status = session_status(tmp_path / "out")
    assert status["state"] == "frozen" and not status["finished"]
    assert "--approve" in status["next"]
    review = review_session(tmp_path / "out")
    assert review["verified_improvement"] is False
    assert "hasn't finished" in " ".join(review["not_verified_because"])


def test_a_rejected_session_is_reported_but_not_verified(tmp_path):
    config = verifying(tmp_path, needed=True)
    run_session(config, tmp_path / "out")
    review = review_session(tmp_path / "out")
    assert review["verdict"] == "rejected" and review["verified_improvement"] is False
    assert review["candidates"]  # the rejected candidate and its estimate stay visible
    assert any("verdict is rejected" in r for r in review["not_verified_because"])


def test_tampered_records_are_never_verified(tmp_path):
    config = verifying(tmp_path, needed=False)
    run_session(config, tmp_path / "out")
    assert review_session(tmp_path / "out")["verified_improvement"] is True
    journal = tmp_path / "out/journal.jsonl"
    lines = journal.read_text(encoding="utf-8").splitlines()
    journal.write_text("\n".join(lines[:-1] + [lines[-1].replace('"index"', '"Index"')]) + "\n",
                       encoding="utf-8")  # fmt: skip
    review = review_session(tmp_path / "out")
    assert review["verified_improvement"] is False and not review["integrity"]["intact"]
    assert session_status(tmp_path / "out")["integrity"]["intact"] is False


# MCP boundaries ---------------------------------------------------------------------------


def call(server, name, arguments, identity=1):
    server.initialized = True
    message = {"jsonrpc": "2.0", "id": identity, "method": "tools/call",
               "params": {"name": name, "arguments": arguments}}  # fmt: skip
    return server.handle(message)


def text(response):
    return response["result"]["content"][0]["text"]


def test_modified_search_acceptance_cannot_support_session_review(tmp_path):
    config = verifying(tmp_path, needed=False)
    out = tmp_path / "out"
    run_session(config, out)
    assert review_session(out)["verified_improvement"]
    report = out / "report.json"
    claimed = json.loads(report.read_text(encoding="utf-8"))
    claimed["acceptance"]["effect"]["interval"]["lower"] = 99
    report.write_text(json.dumps(claimed), encoding="utf-8")
    assert not review_session(out)["verified_improvement"]
    search = out / "search.json"
    original = json.loads(search.read_text(encoding="utf-8"))
    original["held_out"]["acceptance"] = claimed["acceptance"]
    search.write_text(json.dumps(original), encoding="utf-8")
    review = review_session(out)
    assert not review["verified_improvement"]
    assert "search report was changed" in review["integrity"]["problem"]


def test_mcp_session_tools_stay_inside_the_root(tmp_path):
    config = build(tmp_path)
    inner = tmp_path / "workspace"
    inner.mkdir()
    data = json.loads(config.read_text(encoding="utf-8"))
    (inner / "session.config.json").write_text(
        json.dumps({**data, "repo": "../repo", "workload": "../tasks.json"}), encoding="utf-8"
    )
    server = Server(inner)
    escaped = call(server, "session_plan", {"config": "session.config.json", "out": "out"})
    assert "outside the workspace root" in text(escaped)
    absolute = call(server, "session_status", {"directory": str(tmp_path)})
    assert "relative" in text(absolute)


def _blocking_session(tmp_path):
    launched = tmp_path / "runner-launched"
    config = build(
        tmp_path,
        runner=[
            "{python}",
            "-c",
            f"from pathlib import Path; import time; Path({str(launched)!r}).touch(); time.sleep(60)",
        ],
    )
    return config, launched


def _wait_for_runner(launched, worker):
    deadline = time.monotonic() + 60
    while not launched.is_file() and worker.is_alive() and time.monotonic() < deadline:
        time.sleep(0.05)
    assert launched.is_file(), "the runner must launch before testing cancellation"


def test_mcp_cancellation_stops_a_session_and_answers_nothing(tmp_path):
    config, launched = _blocking_session(tmp_path)
    server = Server(tmp_path, allow_execution=True, timeout_s=600)
    plan = call(server, "session_plan", {"config": config.name, "out": "out"})
    approval = plan["result"]["structuredContent"]["result"]["plan_id"]
    outcome = {}

    def run():
        outcome["response"] = call(server, "session_run",
                                   {"config": config.name, "out": "out", "approve": approval}, 7)  # fmt: skip

    worker = threading.Thread(target=run)
    worker.start()
    try:
        _wait_for_runner(launched, worker)
    finally:
        server.handle({"jsonrpc": "2.0", "method": "notifications/cancelled",
                       "params": {"requestId": 7}})  # fmt: skip
        worker.join(120)
    assert not worker.is_alive() and outcome["response"] is None
    deadline = time.monotonic() + 60
    status = session_status(tmp_path / "out")
    while not status["interrupted"] and time.monotonic() < deadline:
        if status["finished"]:
            break
        time.sleep(0.1)
        status = session_status(tmp_path / "out")
    assert status["interrupted"] == "cancelled" and status["finished"] is False


def test_a_baseline_cancelled_midway_is_interrupted_and_resumable(tmp_path):
    config, launched = _blocking_session(tmp_path)
    cancel = threading.Event()
    result = {}

    def run():
        result.update(run_session(config, tmp_path / "out", cancel=cancel))

    worker = threading.Thread(target=run)
    worker.start()
    try:
        _wait_for_runner(launched, worker)
    finally:
        cancel.set()
        worker.join(30)
    assert not worker.is_alive() and result["status"] == "interrupted"
    status = session_status(tmp_path / "out")
    assert status["state"] == "frozen" and status["interrupted"] == "cancelled"
    assert review_session(tmp_path / "out")["verified_improvement"] is False


def test_a_budget_too_small_for_the_held_out_runs_is_warned_about(tmp_path):
    # The December 2026 benchmark froze max_attempts 40 against 4 + 64 needed runs,
    # and two sessions ended incomplete before judging held-out evidence.
    config = build(tmp_path, budget={"max_attempts": 20})
    plan = plan_session(config, tmp_path / "out")
    assert plan["least_attempts"] == 3 + 2 * 6 * 2 and plan["budget_covers_held_out"] is False
    assert "will end incomplete" in " ".join(plan["warnings"])
    assert plan_session(build(tmp_path / "ok"), tmp_path / "out2")["budget_covers_held_out"]


@pytest.mark.parametrize(
    ("repetitions", "limit", "held_out_runs", "effective_limit"),
    [
        (None, 30, 36, 30),
        (20, None, 240, 100),
    ],
)
def test_plan_uses_the_search_defaults_for_omitted_settings(
    tmp_path, repetitions, limit, held_out_runs, effective_limit
):
    config = build(tmp_path)
    data = json.loads(config.read_text(encoding="utf-8"))
    if repetitions is None:
        del data["acceptance"]["repetitions"]
    else:
        data["acceptance"]["repetitions"] = repetitions
    data["budget"] = {} if limit is None else {"max_attempts": limit}
    config.write_text(json.dumps(data), encoding="utf-8")

    plan = plan_session(config, tmp_path / "out")
    assert plan["max_held_out_runs"] == held_out_runs
    assert plan["least_attempts"] == 3 + held_out_runs
    assert plan["budget_covers_held_out"] is False
    assert f"max_attempts is {effective_limit}" in " ".join(plan["warnings"])


def test_host_scorers_grade_tasks_and_are_part_of_the_plan(tmp_path):
    config = build(tmp_path)
    grader = "def half(output, task):{nl}    return {value}{nl}"
    (tmp_path / "graders.py").write_text(
        grader.format(nl=chr(10), value="0.5 if output else 0.0"), encoding="utf-8"
    )
    workload = json.loads((tmp_path / "tasks.json").read_text(encoding="utf-8"))
    for task in workload["tasks"]:
        task["scorer"] = {"type": "custom", "callable": "graders:half"}
    (tmp_path / "tasks.json").write_text(json.dumps(workload), encoding="utf-8")
    data = json.loads(config.read_text(encoding="utf-8"))
    config.write_text(json.dumps({**data, "scorers": {"graders": "graders.py"}}), encoding="utf-8")
    plan = plan_session(config, tmp_path / "out")
    assert set(plan["scorers"]) == {"graders"}
    (tmp_path / "graders.py").write_text(grader.format(nl=chr(10), value="1.0"), encoding="utf-8")
    assert plan_session(config, tmp_path / "out")["plan_id"] != plan["plan_id"]
    undeclared = {**data, "scorers": {}}
    config.write_text(json.dumps(undeclared), encoding="utf-8")
    with pytest.raises(SessionError, match="custom scorer"):
        plan_session(config, tmp_path / "out")


def test_a_host_scorer_changed_after_freezing_is_refused(tmp_path):
    import hashlib

    path = tmp_path / "graders.py"
    path.write_text(
        "def score(output, task):" + chr(10) + "    return 0.25" + chr(10), encoding="utf-8"
    )
    frozen = {"scorers": {"graders": {"path": str(path),
                                      "sha256": hashlib.sha256(path.read_bytes()).hexdigest()}}}  # fmt: skip
    task = {"id": "t", "expected": 1, "scorer": {"type": "custom", "callable": "graders:score"}}
    assert optimization_session._host_score(frozen, "x", task)["score"] == 0.25
    path.write_text(
        "def score(output, task):" + chr(10) + "    return 1.0" + chr(10), encoding="utf-8"
    )
    with pytest.raises(SessionError, match="changed after the session was frozen"):
        optimization_session._host_score(frozen, "x", task)


def test_host_scorer_executes_verified_source_instead_of_stale_bytecode(tmp_path):
    path = tmp_path / "graders.py"
    path.write_text("def score(output, task):\n    return 0.25\n", encoding="utf-8")
    stat = path.stat()
    py_compile.compile(str(path), doraise=True)
    path.write_text("def score(output, task):\n    return 0.75\n", encoding="utf-8")
    os.utime(path, ns=(stat.st_atime_ns, stat.st_mtime_ns))
    frozen = {"scorers": {"graders": {
        "path": str(path), "sha256": optimization_session._sha(path.read_bytes()),
    }}}  # fmt: skip
    task = {"id": "t", "scorer": {"type": "custom", "callable": "graders:score"}}
    assert optimization_session._host_score(frozen, None, task)["score"] == 0.75


@pytest.mark.parametrize(
    ("variant", "expected_check", "verdict"),
    [
        ("safe", True, "recommend_for_review"),
        ("duplicate", False, "rejected"),
        ("missing", None, "indeterminate"),
    ],
)
def test_session_judges_host_observed_effects_even_when_answers_match(
    tmp_path, variant, expected_check, verdict
):
    runner = RUNNER.replace("import sys", "import sys\nfrom pathlib import Path").replace(
        'with trace_agent("capitals") as trace:',
        f"""lookup = agent.lookup
while not hasattr(lookup, "cache_info") and hasattr(lookup, "__wrapped__"):
    lookup = lookup.__wrapped__
candidate = hasattr(lookup, "cache_info")
ledger = Path("fixture-ledger.txt")
if candidate and {variant!r} == "missing":
    ledger.unlink(missing_ok=True)
else:
    count = 2 if candidate and {variant!r} == "duplicate" else 1
    ledger.write_text("write\\n" * count, encoding="utf-8")
with trace_agent("capitals") as trace:
    trace.metadata["checks"] = {{"single_write": True}}""",
    )
    config = build(
        tmp_path,
        files={"stateful_runner.py": runner},
        runner=["{python}", "stateful_runner.py"],
        held_out=["h1", "h2"],
        acceptance={
            "min_improvement_pct": 5,
            "min_quality": 1,
            "min_tasks": 2,
            "repetitions": 1,
            "required_checks": ["single_write"],
        },
        scorers={"graders": "graders.py"},
    )
    (tmp_path / "graders.py").write_text(
        """def score(output, task, checkout):
    ledger = checkout / "fixture-ledger.txt"
    lines = ledger.read_text(encoding="utf-8").splitlines() if ledger.exists() else None
    return {"score": float(output == task["expected"]),
            "checks": {"single_write": None if lines is None else lines == ["write"]}}
""",
        encoding="utf-8",
    )
    workload_path = tmp_path / "tasks.json"
    workload = json.loads(workload_path.read_text(encoding="utf-8"))
    for task in workload["tasks"]:
        task["scorer"] = {"type": "custom", "callable": "graders:score", "checks_version": 1}
    workload_path.write_text(json.dumps(workload), encoding="utf-8")

    out = tmp_path / "out"
    report = run_session(config, out)
    assert report["verdict"] == verdict
    assert review_session(out)["verified_improvement"] is (verdict == "recommend_for_review")
    search = json.loads((out / "search.json").read_text(encoding="utf-8"))
    held_out = [row for row in search["attempts"] if row["phase"] == "held_out"]
    assert len(held_out) == 4
    assert all(row["metrics"]["quality"] == 1 for row in held_out)
    assert all(
        row["checks"].get("single_write") is (expected_check if row["interventions"] else True)
        for row in held_out
    )


# Regressions -------------------------------------------------------------------------------


def test_a_finished_session_stays_verified_after_the_checkout_moves_on(tmp_path):
    config = verifying(tmp_path, needed=False)
    run_session(config, tmp_path / "out")
    assert review_session(tmp_path / "out")["verified_improvement"] is True
    repo = tmp_path / "repo"
    (repo / "NOTES.md").write_text("applied after review\n", encoding="utf-8")
    git(repo, "add", "NOTES.md")
    git(repo, "commit", "-qm", "later work")
    status = session_status(tmp_path / "out")
    assert status["integrity"]["intact"] is True and status["checkout_moved"] is True
    assert review_session(tmp_path / "out")["verified_improvement"] is True
    with pytest.raises(SessionError, match="moved from the frozen source revision"):
        Session.open(tmp_path / "out")  # resuming still needs the frozen commit


def test_a_search_finished_but_not_saved_is_searched_again_from_the_journal(tmp_path):
    config = verifying(tmp_path, needed=False)
    first = run_session(config, tmp_path / "out")
    session = Session(tmp_path / "out")
    attempts = session_status(tmp_path / "out")["attempts"]
    (tmp_path / "out/search.json").unlink()  # as if killed after the state was saved
    data = session.data()
    data["state"] = "searched"
    optimization_session._write_atomic(session.state_path, data)
    again = run_session(None, tmp_path / "out", resume=True)
    assert again["verdict"] == first["verdict"] == "recommend_for_review"
    assert session_status(tmp_path / "out")["attempts"] == attempts  # replayed, not rerun


def test_review_prints_an_uncomputed_interval_instead_of_crashing(tmp_path, monkeypatch):
    from typer.testing import CliRunner

    from agentloop import session_workflow
    from agentloop.session_cli import session_app

    review = {"verdict": "indeterminate", "reason": "too few tasks", "verified_improvement": False,
              "not_verified_because": ["no held-out evidence met the contract"],
              "measured": {"held_out_pairs": 4, "improvement_interval_pct": [None, None],
                           "acceptance": "indeterminate"},
              "bindings": [], "how_to_apply": []}  # fmt: skip
    monkeypatch.setattr(session_workflow, "review_session", lambda directory: review)
    result = CliRunner().invoke(session_app, ["review", str(tmp_path)])
    assert result.exit_code == 1, result.output
    assert "interval wasn't computed" in result.output


def test_mcp_refuses_a_scorer_module_outside_the_root(tmp_path):
    inner = tmp_path / "workspace"
    inner.mkdir()
    config = build(inner)
    (tmp_path / "outside.py").write_text("def score(output, task):\n    return 1.0\n",
                                         encoding="utf-8")  # fmt: skip
    data = json.loads(config.read_text(encoding="utf-8"))
    config.write_text(json.dumps({**data, "scorers": {"outside": "../outside.py"}}),
                      encoding="utf-8")  # fmt: skip
    server = Server(inner)
    refused = call(server, "session_plan", {"config": config.name, "out": "out"})
    assert "scorer 'outside' is outside the workspace root" in text(refused)
