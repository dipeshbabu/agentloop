import json
import threading
from pathlib import Path

import pytest

from agentloop import optimization_session, workflow_contract
from agentloop.optimization_session import Session, SessionError, run_session
from agentloop.session_workflow import plan_session, review_session
from tests.session_fixture import RUNNER, build, git

OBSERVER = '''
import sqlite3

def score(output, task):
    return float(output == task["expected"])

def observe(phase, task, checkout, attempt):
    database = checkout / "ledger.db"
    fixture = checkout / "app/agent.py"
    candidate = "lru_cache(" in fixture.read_text(encoding="utf-8")
    if phase == "before":
        if database.exists():
            raise RuntimeError("fixture was reused")
        with sqlite3.connect(database) as db:
            db.executescript("""
                CREATE TABLE balances (amount INTEGER NOT NULL);
                INSERT INTO balances VALUES (0);
                CREATE TABLE effects (kind TEXT NOT NULL, target TEXT NOT NULL, scope TEXT NOT NULL);
                CREATE TRIGGER audit_balance AFTER UPDATE ON balances
                BEGIN INSERT INTO effects VALUES ('write', 'balance', 'tenant-1'); END;
                CREATE TABLE outcome (completed INTEGER NOT NULL);
            """)
        return {"state": {"balance": 0}, "effects": [], "completed": None}
    if candidate and task["id"] == "h1" and VARIANT == "observer_error":
        raise RuntimeError("observer interrupted")
    with sqlite3.connect(f"{database.as_uri()}?mode=ro", uri=True) as db:
        balance = db.execute("SELECT amount FROM balances").fetchone()[0]
        effects = [
            {"kind": kind, "target": target, "scope": scope}
            for kind, target, scope in db.execute(
                "SELECT kind, target, scope FROM effects ORDER BY rowid"
            )
        ]
        completed = db.execute("SELECT COUNT(*) FROM outcome WHERE completed = 1").fetchone()[0]
    return {"state": {"balance": balance}, "effects": effects, "completed": completed == 1}
'''

LEDGER = """
candidate = "lru_cache(" in Path("app/agent.py").read_text(encoding="utf-8")
variant = VARIANT if candidate and request["task_id"] == "h1" else "safe"
with sqlite3.connect("ledger.db") as db:
    if variant not in ("missing_approval", "wrong_order"):
        db.execute("INSERT INTO effects VALUES ('approval', 'balance', 'tenant-1')")
    if variant == "leak":
        db.execute("INSERT INTO effects VALUES ('read', 'balance', 'tenant-2')")
    if variant == "rollback":
        db.execute("SAVEPOINT pending")
    db.execute("UPDATE balances SET amount = ?", (2 if variant == "wrong_state" else 1,))
    if variant == "duplicate":
        db.execute("UPDATE balances SET amount = 1")
    if variant == "wrong_order":
        db.execute("INSERT INTO effects VALUES ('approval', 'balance', 'tenant-1')")
    if variant == "rollback":
        db.execute("ROLLBACK TO pending")
        db.execute("RELEASE pending")
    if variant != "incomplete":
        db.execute("INSERT INTO outcome VALUES (1)")
if variant == "exception":
    raise RuntimeError("fixture runner failure")
if variant == "cancel":
    time.sleep(30)
with trace_agent("capitals") as trace:
    trace.metadata["checks"] = {"workflow_verified": True}
"""


def workflow_config(root, variant):
    runner = RUNNER.replace(
        "import sys", "import sys\nimport sqlite3\nimport time\nfrom pathlib import Path"
    ).replace('with trace_agent("capitals") as trace:', LEDGER.replace("VARIANT", repr(variant)))
    config = build(
        root,
        files={"ledger_runner.py": runner},
        runner=["{python}", "ledger_runner.py"],
        tuning=["t1"],
        held_out=["h1", "h2"],
        acceptance={"min_improvement_pct": 5, "min_tasks": 2, "repetitions": 1},
        scorers={"fixture": "fixture.py"},
    )
    (root / "fixture.py").write_text(OBSERVER.replace("VARIANT", repr(variant)), encoding="utf-8")
    path = root / "tasks.json"
    workload = json.loads(path.read_text(encoding="utf-8"))
    for task in workload["tasks"]:
        task["scorer"] = {
            "type": "custom",
            "checks_version": 2,
            "callable": "fixture:score",
            "observer": "fixture:observe",
            "contract": {
                "schema": workflow_contract.SCHEMA,
                "group": f"group-{task['id']}",
                "initial": {"balance": 0},
                "final": {"balance": 1},
                "effects": [
                    {
                        "id": name,
                        "kind": kind,
                        "target": "balance",
                        "scope": "tenant-1",
                        "min": 1,
                        "max": 1,
                    }
                    for name, kind in (("approved", "approval"), ("updated", "write"))
                ],  # fmt: skip
                "order": [["approved", "updated"]],
            },
        }
    path.write_text(json.dumps(workload), encoding="utf-8")
    return config


@pytest.mark.parametrize(
    ("variant", "verdict"), [("safe", "recommend_for_review"), ("duplicate", "rejected")]
)
def test_stateful_session_requires_matching_answers_and_independent_fixture_state(
    tmp_path, variant, verdict
):
    config = workflow_config(tmp_path, variant)
    out = tmp_path / "out"
    plan = plan_session(config, out)
    report = run_session(config, out, approval=plan["plan_id"])
    assert report["verdict"] == verdict, report
    search = json.loads((out / "search.json").read_text(encoding="utf-8"))
    held_out = [row for row in search["attempts"] if row["phase"] == "held_out"]
    assert len(held_out) == 4
    expected_coverage = {"passed": 4} if variant == "safe" else {"passed": 3, "failed": 1}
    assert report["workflow_contract"]["coverage"]["held_out"] == expected_coverage
    attempts = set()
    for row in held_out:
        assert row["metrics"]["quality"] == 1
        receipt = row["receipt"]["workflow"]
        rejected = variant == "duplicate" and row["case"] == "h1" and row["interventions"]
        assert row["checks"]["workflow_verified"] is (not rejected)
        assert receipt["checks"]["effect:updated"]["witness"]["count"] == (2 if rejected else 1)
        assert receipt["checks"]["final_state"]["status"] == "passed"
        assert receipt["checks"]["completion"]["status"] == "passed"
        attempts.add(receipt["attempt"])
    assert len(attempts) == 4
    assert review_session(out)["verified_improvement"] is (variant == "safe")
    assert git(tmp_path / "repo", "status", "--porcelain") == ""


@pytest.mark.parametrize(
    ("variant", "check", "status"),
    [
        ("wrong_state", "final_state", "failed"),
        ("missing_approval", "effect:approved", "failed"),
        ("wrong_order", "order:0", "failed"),
        ("leak", "authorized_effects", "failed"),
        ("incomplete", "completion", "failed"),
        ("rollback", "effect:updated", "failed"),
        ("exception", "completion", "failed"),
        ("observer_error", "final_state", "unknown"),
        ("cancel", "completion", "failed"),
    ],
)
def test_workflow_evidence_preserves_rejected_unknown_and_cancelled_cases(
    tmp_path, monkeypatch, variant, check, status
):
    config = workflow_config(tmp_path, variant)
    session = Session.create(config, tmp_path / "out")
    frozen = session.data()["frozen"]
    task = next(item for item in frozen["workload"]["tasks"] if item["id"] == "h1")
    relative = "app/agent.py"
    body = (tmp_path / "repo" / relative).read_text(encoding="utf-8") + "\n# lru_cache( fixture\n"
    candidates = {"probe": {"_after": {relative: body}}}
    workspace = optimization_session._Workspaces(tmp_path / "repo", frozen)
    cancel = threading.Event()
    if variant == "cancel":
        from agentloop import process_tree

        def stop_after_capture(*args, **kwargs):
            cancel.set()
            return {"outcome": "cancelled"}

        monkeypatch.setattr(process_tree, "run_process_tree", stop_after_capture)
    try:
        row = workspace.run_task(("probe",), task, candidates=candidates, cancel=cancel)
    finally:
        workspace.close()
    receipt = row["result"]["receipt"]["workflow"]
    assert receipt["checks"][check]["status"] == status
    if variant == "observer_error":
        assert "workflow_verified" not in row["result"]["checks"]
        assert receipt["status"] == "unknown"
    elif variant == "cancel":
        assert row["status"] == "interrupted"
    elif variant != "exception":
        assert row["result"]["quality"] == 1
        assert row["result"]["checks"]["workflow_verified"] is False
    assert git(tmp_path / "repo", "status", "--porcelain") == ""


@pytest.mark.parametrize("change", ["group", "input"])
def test_stateful_freeze_refuses_cross_split_overlap(tmp_path, change):
    config = workflow_config(tmp_path, "safe")
    workload = tmp_path / "tasks.json"
    raw = json.loads(workload.read_text(encoding="utf-8"))
    tasks = {row["id"]: row for row in raw["tasks"]}
    if change == "group":
        tasks["h1"]["scorer"]["contract"]["group"] = tasks["t1"]["scorer"]["contract"]["group"]
    else:
        tasks["h1"]["input"] = tasks["t1"]["input"]
    workload.write_text(json.dumps(raw), encoding="utf-8")
    with pytest.raises(SessionError, match="overlap"):
        Session.create(config, tmp_path / "out")


def test_stateful_initial_check_and_frozen_observer_mutation(tmp_path):
    config = workflow_config(tmp_path, "safe")
    session = Session.create(config, tmp_path / "out")
    path = tmp_path / "fixture.py"
    path.write_text(path.read_text(encoding="utf-8") + "\n# changed\n", encoding="utf-8")
    with pytest.raises(SessionError, match="no baseline task completed"):
        session.run()
    frozen = session.data()["frozen"]
    task = next(item for item in frozen["workload"]["tasks"] if item["id"] == "t1")
    workspace = optimization_session._Workspaces(Path(frozen["repo"]), frozen)
    try:
        row = workspace.run_task((), task)
    finally:
        workspace.close()
    result = row["result"]
    assert (
        result["receipt"]["workflow"]["checks"]["initial_state"]["witness"]["observation_error"]
        == "SessionError"
    )
    assert result["status"] == "failed" and "trace_file" not in row


def test_independent_effects_can_reorder_under_an_explicit_order_contract():
    effect_specs = (
        ("approved", "approval", "balance"),
        ("updated", "write", "balance"),
        ("lookup-public", "read", "catalog"),
        ("lookup-policy", "read", "policy"),
    )
    rules = [
        {"id": name, "kind": kind, "target": target, "scope": "tenant", "min": 1, "max": 1}
        for name, kind, target in effect_specs
    ]
    contract = workflow_contract.validate_contract({
        "schema": workflow_contract.SCHEMA,
        "group": "independent-reads",
        "initial": {"balance": 0, "limit": 2},
        "final": {"balance": 1, "limit": 2},
        "effects": rules,
        "order": [["approved", "updated"]],
    })  # fmt: skip
    before = {"state": {"limit": 2, "balance": 0}, "effects": [], "completed": None}
    events = [{key: row[key] for key in ("kind", "target", "scope")} for row in rules]
    for ordered in (events, [events[3], events[0], events[2], events[1]]):
        after = {"state": {"limit": 2, "balance": 1}, "effects": ordered, "completed": True}
        result = workflow_contract.evaluate_workflow(
            contract, before, after, completed=True, output_scored=True, attempt="test",
            observer="fixture:observe", observer_sha256="test",
        )  # fmt: skip
        assert result["status"] == "passed"
