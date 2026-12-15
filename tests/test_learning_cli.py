import json
import subprocess
import sys
import threading
import time

from typer.testing import CliRunner

from agentloop import learning_round
from agentloop.cli import app
from agentloop.experiment_types import fingerprint
from agentloop.learning_workflow import CONFIG_SCHEMA
from agentloop.mcp_server import Server
from agentloop.offline_policy import freeze_offline_protocol
from tests.test_learning_round import ACCEPTANCE, PROJECT, VERSIONS, prepare, snapshot


def _write(path, value):
    path.write_text(json.dumps(value), encoding="utf-8")
    return path


def test_learning_cli_prepares_and_requires_the_exact_plan_before_fit(tmp_path):
    training = _write(tmp_path / "training.json", snapshot("training", "reuse"))
    validation = _write(tmp_path / "validation.json", snapshot("validation", "reuse"))
    protocol = freeze_offline_protocol(
        project=PROJECT,
        metric="runtime_ms",
        scorer_sha256=fingerprint("oracle"),
        splits={"fit": {}, "validation": {}, "evaluation": {"g1": ["case1"], "g2": ["case2"]}},
    )
    contract = ACCEPTANCE.frozen()
    contract.pop("schema")
    config = _write(
        tmp_path / "config.json",
        {
            "schema": CONFIG_SCHEMA,
            "project_id": PROJECT,
            "round_id": "round",
            "application_id": "retrieval",
            "evidence_kind": "synthetic",
            "versions": VERSIONS,
            "protocol": protocol,
            "case_digests": {name: fingerprint(name) for name in ("case1", "case2")},
            "action_order": ["incumbent", "reuse"],
            "acceptance": contract,
            "objective": {"metric": "runtime_ms"},
            "attempt_budget": 8,
        },
    )
    runner = CliRunner()
    prepared = runner.invoke(
        app,
        [
            "learning",
            "prepare",
            str(config),
            "--root",
            str(tmp_path / "rounds"),
            "--training",
            str(training),
            "--validation",
            str(validation),
            "--json",
        ],
    )
    assert prepared.exit_code == 0, prepared.output
    plan = json.loads(prepared.output)
    base = [
        "learning",
        "fit",
        plan["directory"],
        str(training),
        str(validation),
        "--revision",
        VERSIONS["source"],
        "--json",
    ]
    wrong = runner.invoke(app, [*base, "--approve", "1" * 64])
    assert wrong.exit_code == 2
    assert "round plan changed" in wrong.output
    fitted = runner.invoke(app, [*base, "--approve", plan["plan_sha256"]])
    assert fitted.exit_code == 0, fitted.output
    report = json.loads(fitted.output)
    assert report["state"] == "proposal"
    assert report["selection"]["selected"] == "reuse"
    assert len(report["policy_changes"]) == 2


def _fixture(root):
    fitting, validation = snapshot("training", "reuse"), snapshot("validation", "reuse")
    round_ = prepare(root / "rounds", "demo", fitting, validation)
    training = _write(root / "training.json", fitting)
    holdout = _write(root / "validation.json", validation)
    return round_, {
        "directory": round_.path.relative_to(root).as_posix(),
        "revision": VERSIONS["source"],
        "approve": round_.plan_sha256,
        "training": training.name,
        "validation": holdout.name,
    }


def _request(identity, method, params):
    return {"jsonrpc": "2.0", "id": identity, "method": method, "params": params}


def _stdio(root, requests, *, execution=False):
    args = [
        sys.executable,
        "-c",
        "from agentloop.entrypoint import app; app()",
        "mcp",
        "--root",
        str(root),
    ]
    if execution:
        args.append("--allow-execution")
    result = subprocess.run(  # nosec B603 - fixed local MCP integration test
        args,
        input="".join(json.dumps(row) + "\n" for row in requests),
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=60,
        check=True,
    )
    return {row["id"]: row for line in result.stdout.splitlines() if (row := json.loads(line))}


def test_real_stdio_is_read_only_by_default_and_allows_explicit_offline_fit(tmp_path):
    round_, args = _fixture(tmp_path)
    init = _request(1, "initialize", {"protocolVersion": "2025-06-18"})
    listing = _request(2, "tools/list", {})
    status = _request(
        3,
        "tools/call",
        {
            "name": "learning_status",
            "arguments": {
                "directory": args["directory"],
                "revision": args["revision"],
                "plan_sha256": args["approve"],
            },
        },
    )
    read_only = _stdio(tmp_path, [init, listing, status])
    tools = {item["name"]: item for item in read_only[2]["result"]["tools"]}
    assert "learning_fit" not in tools
    assert tools["learning_report"]["annotations"]["readOnlyHint"] is True
    assert read_only[3]["result"]["structuredContent"]["result"]["state"] == "prepared"
    denied = _request(
        4, "tools/call", {"name": "learning_fit", "arguments": {**args, "approve": "0" * 64}}
    )
    refused = _stdio(tmp_path, [init, denied], execution=True)
    assert refused[4]["result"]["isError"] is True
    assert round_.status()["state"] == "prepared"
    accepted = _request(5, "tools/call", {"name": "learning_fit", "arguments": args})
    fitted = _stdio(tmp_path, [init, accepted], execution=True)
    assert fitted[5]["result"]["structuredContent"]["result"]["state"] == "proposal"
    assert round_.status()["state"] == "proposal"


def test_cancelled_learning_mcp_fit_leaves_a_resumable_round(tmp_path, monkeypatch):
    round_, args = _fixture(tmp_path)
    started, release = threading.Event(), threading.Event()
    original = learning_round.fit_outcome_model

    def interruptible(*values, **options):
        started.set()
        assert release.wait(10)
        return original(*values, **options)

    monkeypatch.setattr(learning_round, "fit_outcome_model", interruptible)
    server = Server(tmp_path, allow_execution=True)
    server.handle(_request(1, "initialize", {"protocolVersion": "2025-06-18"}))
    responses = []
    worker = threading.Thread(
        target=lambda: responses.append(
            server.handle(_request(2, "tools/call", {"name": "learning_fit", "arguments": args}))
        )
    )
    worker.start()
    try:
        assert started.wait(10)
        server.handle(
            {"jsonrpc": "2.0", "method": "notifications/cancelled", "params": {"requestId": 2}}
        )
    finally:
        release.set()
        worker.join(timeout=10)
    assert responses == [None]
    deadline = time.monotonic() + 10
    while round_.status()["interruption_count"] == 0 and time.monotonic() < deadline:
        time.sleep(0.05)
    assert round_.status()["interruption_count"] == 1
    assert round_.status()["state"] == "prepared"
