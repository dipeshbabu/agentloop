"""Exercise the local pilot's workflow without starting an inference server."""

from __future__ import annotations

import io
import json
from types import SimpleNamespace

import pytest

from agentloop import improvement
from scripts import run_hermes_adoption as adoption


def test_pilot_discovers_baseline_focus_and_retains_control_after_rejection(tmp_path, monkeypatch):
    class LocalResponse(io.BytesIO):
        status = 200

    calls = []

    def cli(*arguments, expected=0):
        calls.append((arguments, expected))
        if arguments[1] == "capture":
            capture = arguments[arguments.index("--out") + 1]
            capture.mkdir()
            (capture / "capture.json").write_text('{"runs":[]}', encoding="utf-8")

    monkeypatch.setattr(adoption, "cli", cli)

    def launch(arguments, **kwargs):
        assert arguments[arguments.index("--port") + 1] == "0"
        return object()

    monkeypatch.setattr(adoption.subprocess, "Popen", launch)
    monkeypatch.setattr(adoption, "wait_for_loopback", lambda *_a, **_kw: 41882)
    monkeypatch.setattr(adoption, "urlopen", lambda *_a, **_kw: LocalResponse(b"{}"))
    monkeypatch.setattr(improvement, "_stop_process", lambda _process: None)
    monkeypatch.setattr(
        adoption, "read_evaluation", lambda _path: {"passed": False, "passed_attempts": 0}
    )
    runtime = tmp_path / "runtime.json"
    runtime.write_text(json.dumps({"server": "unused", "model": "unused", "assets": {}}))
    out = tmp_path / "out"
    args = SimpleNamespace(
        out=out,
        model_runtime=runtime,
        hermes_root=tmp_path / "host",
        plugin_dir=tmp_path / "plugin",
    )

    with pytest.raises(RuntimeError, match="candidate failed its declared gates"):
        adoption.run(args)

    (start,) = [arguments for arguments, _ in calls if arguments[1] == "start"]
    assert "--focus" not in start
    assert [arguments[-1] for arguments, _ in calls if arguments[1] == "capture"] == [
        "baseline",
        "candidate",
        "validated",
        "wrong",
    ]
    (validated,) = [
        expected for arguments, expected in calls if out / "validated-results" in arguments
    ]
    assert validated == (0, 1)
    assert (out / "protocol.json").is_file()
