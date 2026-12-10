import json

import pytest
from test_offline_policy import fixture, logged, protocol_and_policy
from typer.testing import CliRunner

from agentloop.cli import app
from agentloop.offline_policy import evaluate_logged_policy, replay_fixture_policy

runner = CliRunner()


def _inputs(tmp_path, build_evidence):
    protocol, policy = protocol_and_policy()
    artifacts = {"protocol": protocol, "policy": policy, "evidence": build_evidence(protocol)}
    for label, data in artifacts.items():
        (tmp_path / f"{label}.json").write_text(json.dumps(data), encoding="utf-8")
    return artifacts


def _invoke(tmp_path):
    args = ["policy", "evaluate"]
    for label in ("protocol", "policy", "evidence"):
        args.extend([f"--{label}", str(tmp_path / f"{label}.json")])
    return runner.invoke(app, args, color=True, terminal_width=40)


@pytest.mark.parametrize(
    ("build_evidence", "evaluate"),
    [(fixture, replay_fixture_policy), (logged, evaluate_logged_policy)],
)
def test_cli_matches_pure_report_and_leaves_inputs_intact(tmp_path, build_evidence, evaluate):
    artifacts = _inputs(tmp_path, build_evidence)
    before = {path.name: path.read_bytes() for path in tmp_path.iterdir()}
    result = _invoke(tmp_path)
    assert result.exit_code == 0, result.output
    assert result.stderr == ""
    assert json.loads(result.stdout) == evaluate(**artifacts)
    assert {path.name: path.read_bytes() for path in tmp_path.iterdir()} == before


def test_cli_reports_unsupported_evidence_as_a_json_result(tmp_path):
    artifacts = _inputs(tmp_path, fixture)
    artifacts["evidence"]["rows"][0]["outcomes"]["candidate"] = None
    (tmp_path / "evidence.json").write_text(json.dumps(artifacts["evidence"]), encoding="utf-8")
    result = _invoke(tmp_path)
    assert result.exit_code == 0, result.output
    report = json.loads(result.stdout)
    assert report["status"] == "unsupported"
    assert report["estimate"] is None
    assert report["promotion_evidence"] is False


@pytest.mark.parametrize(
    ("label", "data", "message"),
    [
        ("protocol", None, "regular JSON file"),
        ("protocol", b"{", "invalid UTF-8 JSON"),
        ("policy", b"[]", "Expected a JSON object"),
        ("policy", b'{"x": 1, "x": 2}', "duplicate"),
        ("evidence", b'{"schema": {}}', "Evidence schema"),
        ("evidence", b"[" * 70 + b"]" * 70, "depth"),
    ],
)
def test_cli_names_invalid_artifact_options(tmp_path, label, data, message):
    _inputs(tmp_path, fixture)
    target = tmp_path / f"{label}.json"
    if data is None:
        target.unlink()
    else:
        target.write_bytes(data)
    result = _invoke(tmp_path)
    assert result.exit_code == 2
    assert result.stdout == ""
    assert result.stderr.startswith(f"Invalid value for --{label}. ")
    assert message in result.stderr
    assert "\x1b[" not in result.stderr


def test_cli_rejects_artifacts_larger_than_the_parser_limit(tmp_path):
    _inputs(tmp_path, fixture)
    with (tmp_path / "evidence.json").open("wb") as stream:
        stream.truncate(8 * 1024 * 1024 + 1)
    result = _invoke(tmp_path)
    assert result.exit_code == 2
    assert "JSON byte limit exceeded" in result.stderr


def test_cli_refuses_a_stale_policy_without_a_partial_report(tmp_path):
    artifacts = _inputs(tmp_path, fixture)
    artifacts["policy"]["decisions"]["a"] = "incumbent"
    (tmp_path / "policy.json").write_text(json.dumps(artifacts["policy"]), encoding="utf-8")
    result = _invoke(tmp_path)
    assert result.exit_code == 2
    assert result.stdout == ""
    assert "policy is changed or incompatible" in result.stderr
