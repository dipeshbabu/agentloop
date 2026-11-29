"""MCP request lifecycle: ids, limits, timeouts and cancellation (issue #433)."""

from __future__ import annotations

import json
import os
import queue
import random
import shutil
import subprocess
import sys
import threading
import time

import pytest

from agentloop import mcp_server
from agentloop.mcp_server import Server
from agentloop.tracer import trace_agent, trace_tool_call


@pytest.fixture
def workspace(tmp_path):
    root = tmp_path / "workspace"
    (root / "runs").mkdir(parents=True)
    with trace_agent("demo") as trace:
        with trace_tool_call("search"):
            pass
    trace.export_json(root / "runs/trace.json")
    (root / "config.json").write_text('{\n  "model": "large"\n}\n', encoding="utf-8")
    return root


def ready(workspace, **options):
    server = Server(workspace, **options)
    server.handle({"jsonrpc": "2.0", "id": 0, "method": "initialize", "params": {}})
    return server


def tool_call(identity, name="list_traces", arguments=None):
    return {"jsonrpc": "2.0", "id": identity, "method": "tools/call",
            "params": {"name": name, "arguments": arguments or {}}}  # fmt: skip


def cancel(identity):
    return {
        "jsonrpc": "2.0",
        "method": "notifications/cancelled",
        "params": {"requestId": identity},
    }


def blocking(server, name="list_traces", *, stoppable=False):
    """Replace a tool with one that runs until released.

    A stoppable one behaves like execute_candidate: it also stops when the call
    is cancelled or its deadline passes, and says which.
    """
    started, release, saw_cancel = threading.Event(), threading.Event(), threading.Event()

    def handler(args):
        started.set()
        call = mcp_server._current.call
        while not release.wait(0.01):
            if stoppable and call.cancel.is_set():
                saw_cancel.set()
                return {"stopped": "cancelled"}
            if stoppable and time.monotonic() >= call.deadline:
                return {"stopped": "deadline"}
        return {"value": 1}

    server.tools[name]["handler"] = handler
    server.tools[name]["stoppable"] = stoppable
    return started, release, saw_cancel


def in_thread(function, *args):
    holder: dict = {}
    thread = threading.Thread(target=lambda: holder.update(r=function(*args)), daemon=True)
    thread.start()
    return thread, holder


def wait_until(condition, timeout=10.0):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if condition():
            return True
        time.sleep(0.01)
    return condition()


class Lines:
    """A reader for serve(); each line may wait for an event first."""

    def __init__(self, steps):
        self.steps = steps

    def __iter__(self):
        for wait_for, message in self.steps:
            if wait_for is not None:
                assert wait_for.wait(10)
            yield (message if isinstance(message, str) else json.dumps(message)) + "\n"


class Output:
    def __init__(self, fail_after=None):
        self.lines, self.lock, self.fail_after = [], threading.Lock(), fail_after

    def write(self, text):
        with self.lock:
            if self.fail_after is not None and len(self.lines) >= self.fail_after:
                raise BrokenPipeError("client went away")
            self.lines.append(text)

    def flush(self):
        pass

    def responses(self):
        with self.lock:
            return [json.loads(line) for line in "".join(self.lines).splitlines()]


# Ids ------------------------------------------------------------------------------------


def test_malformed_ids_are_refused_and_the_server_keeps_going(workspace):
    # A list id used to raise TypeError in the reader and stop the server.
    bad = [[1], {"a": 1}, None, True, 1.5, "x" * 300]
    out = Output()
    steps = [(None, {"jsonrpc": "2.0", "id": 0, "method": "initialize", "params": {}})]
    steps += [(None, tool_call(identity)) for identity in bad]
    steps += [(None, cancel([1])), (None, {"jsonrpc": "2.0", "id": "ok", "method": "ping"})]
    Server(workspace).serve(Lines(steps), out)
    responses = out.responses()
    refused = [r for r in responses if r.get("error", {}).get("code") == -32600]
    assert len(refused) == len(bad) and all(r["id"] is None for r in refused)
    assert responses[-1] == {"jsonrpc": "2.0", "id": "ok", "result": {}}


def test_string_and_integer_ids_are_distinct_and_integral_floats_match_integers(workspace):
    server = ready(workspace)
    assert server.handle(tool_call("1"))["result"]["isError"] is False
    assert server.handle(tool_call(2.0))["result"]["isError"] is False


def test_a_running_id_cannot_be_reused(workspace):
    server = ready(workspace)
    started, release, _ = blocking(server)
    thread, first = in_thread(server.handle, tool_call(7))
    assert started.wait(5)
    duplicate = server.handle(tool_call(7))
    assert (
        duplicate["error"]["code"] == -32600 and "already in use" in duplicate["error"]["message"]
    )
    # The duplicate neither answered nor cancelled the running call.
    release.set()
    thread.join(5)
    assert first["r"]["result"]["structuredContent"]["result"] == {"value": 1}
    assert server.handle(tool_call(7))["result"]["isError"] is False  # free again
    assert server._requests == {} and server._slots == 0


# Limits ---------------------------------------------------------------------------------


def test_calls_beyond_the_limit_are_refused_then_accepted_again(workspace):
    server = ready(workspace, max_inflight=2)
    started, release, _ = blocking(server)
    threads = [in_thread(server.handle, tool_call(i)) for i in (1, 2)]
    assert wait_until(lambda: server._slots == 2)
    busy = server.handle(tool_call(3))["result"]
    assert busy["isError"] is True and "server busy" in busy["content"][0]["text"]
    release.set()
    for thread, _ in threads:
        thread.join(5)
    assert all(holder["r"]["result"]["isError"] is False for _, holder in threads)
    assert server.handle(tool_call(4))["result"]["isError"] is False
    assert server._slots == 0


def test_max_inflight_is_validated(workspace):
    for bad in (0, 65, 2.0, True):
        with pytest.raises(ValueError):
            Server(workspace, max_inflight=bad)


# Timeouts -------------------------------------------------------------------------------


def test_a_timed_out_analysis_is_labelled_unstopped_and_keeps_its_slot(workspace):
    server = ready(workspace, timeout_s=0.2, max_inflight=1)
    started, release, _ = blocking(server)
    response = server.handle(tool_call(1))["result"]
    assert response["isError"] is True
    assert response["structuredContent"] == {
        "status": "timed_out", "timeout_s": 0.2, "stoppable": False, "stopped": False,
    }  # fmt: skip
    assert "cannot be interrupted" in response["content"][0]["text"]
    # It is still running, so it still counts against the limit.
    busy = server.handle(tool_call(2))["result"]
    assert "already answered but cannot be interrupted" in busy["content"][0]["text"]
    release.set()
    assert wait_until(lambda: server._slots == 0)
    server.tools["list_traces"]["handler"] = lambda args: {"value": 2}
    assert server.handle(tool_call(3))["result"]["isError"] is False


def test_a_stoppable_call_reports_its_own_stop_at_the_deadline(workspace):
    # execute_candidate enforces the deadline itself and reports how it stopped
    # its process tree, so its own result is returned, not a generic timeout.
    server = ready(workspace, timeout_s=0.2)
    blocking(server, stoppable=True)
    response = server.handle(tool_call(1))["result"]
    assert response["isError"] is False
    assert response["structuredContent"]["result"] == {"stopped": "deadline"}
    assert wait_until(lambda: server._slots == 0)


def test_a_stoppable_call_that_overruns_its_grace_is_told_to_stop(workspace, monkeypatch):
    monkeypatch.setattr(mcp_server, "STOP_GRACE_S", 0.2)
    server = ready(workspace, timeout_s=0.2)
    started, release, saw_cancel = blocking(server, stoppable=False)
    server.tools["list_traces"]["stoppable"] = True  # claims to stop but ignores the deadline
    response = server.handle(tool_call(1))["result"]
    assert response["isError"] is True
    assert response["structuredContent"]["stoppable"] is True
    assert response["structuredContent"]["stopped"] is False
    assert "told to stop but had not stopped yet" in response["content"][0]["text"]
    release.set()
    assert wait_until(lambda: server._slots == 0)


# Cancellation ---------------------------------------------------------------------------


def test_cancellation_reaches_a_stoppable_handler_and_gets_no_response(workspace):
    server = ready(workspace)
    started, release, saw_cancel = blocking(server, stoppable=True)
    thread, holder = in_thread(server.handle, tool_call(5))
    assert started.wait(5)
    server.handle(cancel(5))
    thread.join(5)
    assert holder["r"] is None and saw_cancel.wait(5)
    assert wait_until(lambda: server._slots == 0) and server._requests == {}


def test_every_request_gets_at_most_one_response_when_cancellations_race(workspace):
    # Cancellations land before, during and after short calls; each request is
    # answered once or not at all, and nothing is left behind.
    server = Server(workspace, max_inflight=64)
    randomness = random.Random(433)  # nosec B311 - test timing only

    def handler(args):
        time.sleep(randomness.random() * 0.01)
        return {"value": 1}

    server.tools["list_traces"]["handler"] = handler
    steps = [(None, {"jsonrpc": "2.0", "id": 0, "method": "initialize", "params": {}})]
    for identity in range(1, 201):
        steps.append((None, tool_call(identity)))
        if identity % 2:
            steps.append((None, cancel(identity)))
    out = Output()
    server.serve(Lines(steps), out)
    responses = [r for r in out.responses() if r["id"] != 0]
    ids = [r["id"] for r in responses]
    assert len(ids) == len(set(ids))
    assert set(range(2, 201, 2)) <= set(ids)  # never cancelled, always answered
    for response in responses:
        # A result, or, when cancelled calls still hold slots, a busy refusal.
        result = response["result"]
        assert result["isError"] is False or "server busy" in result["content"][0]["text"]
    assert server._requests == {} and wait_until(lambda: server._slots == 0)


def test_a_broken_output_cancels_running_calls_and_stops_serving(workspace):
    server = Server(workspace)
    started, release, saw_cancel = blocking(server, stoppable=True)
    out = Output(fail_after=1)  # the initialize response is the last one written
    steps = [
        (None, {"jsonrpc": "2.0", "id": 0, "method": "initialize", "params": {}}),
        (None, tool_call(5)),
        (started, {"jsonrpc": "2.0", "id": 6, "method": "ping"}),  # this write fails
        (None, {"jsonrpc": "2.0", "id": 7, "method": "ping"}),
    ]
    began = time.monotonic()
    server.serve(Lines(steps), out)
    assert saw_cancel.wait(5) and time.monotonic() - began < 10
    assert [r["id"] for r in out.responses()] == [0]
    release.set()


# Live stdio against the installed command -------------------------------------------------


def _alive(pid: int) -> bool:
    if os.name == "nt":
        import ctypes

        kernel32 = ctypes.windll.kernel32  # type: ignore[attr-defined]
        handle = kernel32.OpenProcess(0x1000, False, pid)  # QUERY_LIMITED_INFORMATION
        if not handle:
            return False
        code = ctypes.c_ulong()
        kernel32.GetExitCodeProcess(handle, ctypes.byref(code))
        kernel32.CloseHandle(handle)
        return code.value == 259  # STILL_ACTIVE
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    try:  # a zombie that has not been reaped yet is not running
        with open(f"/proc/{pid}/stat", encoding="utf-8") as handle:
            return handle.read().split(") ")[-1][:1] != "Z"
    except OSError:
        return True


class LiveServer:
    def __init__(self, root, *extra):
        self.process = subprocess.Popen(  # nosec B603 - fixed test command
            [
                sys.executable,
                "-c",
                "from agentloop.entrypoint import app; app()",
                "mcp",
                "--root",
                str(root),
                "--allow-execution",
                *extra,
            ],  # fmt: skip
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            text=True,
            encoding="utf-8",
        )
        self.responses: queue.Queue = queue.Queue()
        threading.Thread(target=self._read, daemon=True).start()

    def _read(self):
        for line in self.process.stdout:
            self.responses.put(json.loads(line))

    def send(self, message):
        self.process.stdin.write(json.dumps(message) + "\n")
        self.process.stdin.flush()

    def collect(self, wanted, timeout):
        found, end = {}, time.monotonic() + timeout
        while not set(wanted) <= set(found) and time.monotonic() < end:
            try:
                response = self.responses.get(timeout=0.1)
            except queue.Empty:
                continue
            found.setdefault(response.get("id"), []).append(response)
        return found

    def close(self, timeout=60):
        self.process.stdin.close()
        return self.process.wait(timeout)


def _git_workspace(workspace):
    def git(*args):
        subprocess.run(["git", *args], cwd=workspace, check=True, capture_output=True)  # nosec

    git("init", "-q")
    git("config", "user.email", "t@example.invalid")
    git("config", "user.name", "T")
    git("config", "core.autocrlf", "false")
    git("add", ".")
    git("commit", "-q", "-m", "init")


def _validation_with_grandchild(pid_file):
    # The validation starts a child of its own that would outlive a plain
    # subprocess timeout, records the child's pid, then hangs.
    script = (
        "import subprocess, sys, time\n"
        "child = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(120)'])\n"
        f"open({str(pid_file)!r}, 'w').write(str(child.pid))\n"
        "time.sleep(120)\n"
    )
    return [sys.executable, "-c", script]


def _execute(identity, pid_file):
    request = {"file": "config.json", "pointer": "/model", "expected": "large", "value": "small"}
    return tool_call(identity, "execute_candidate", {
        "pass_id": "config.json_set", "request": request, "confirm": True,
        "validation": _validation_with_grandchild(pid_file),
    })  # fmt: skip


def _grandchild(pid_file, timeout=60):
    assert wait_until(lambda: pid_file.exists() and pid_file.read_text().strip(), timeout)
    return int(pid_file.read_text())


def _worktrees(workspace):
    listed = subprocess.run(  # nosec B603 - fixed git argv
        ["git", "worktree", "list", "--porcelain"], cwd=workspace, capture_output=True, text=True
    ).stdout
    return listed.count("worktree ")


@pytest.mark.skipif(shutil.which("git") is None, reason="git is required")
def test_live_cancellation_stops_the_validation_tree_and_keeps_serving(workspace, tmp_path):
    _git_workspace(workspace)
    pid_file = tmp_path / "grandchild.pid"
    server = LiveServer(workspace)
    try:
        server.send({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}})
        server.send({"jsonrpc": "2.0", "method": "notifications/initialized"})
        server.send(_execute(5, pid_file))
        grandchild = _grandchild(pid_file)
        assert _alive(grandchild)
        server.send(cancel(5))
        # New requests are answered while the cancelled call is stopping.
        sent = time.monotonic()
        server.send(tool_call(6, "trace_summary", {"path": "runs/trace.json"}))
        server.send({"jsonrpc": "2.0", "id": 7, "method": "ping"})
        found = server.collect({1, 6, 7}, timeout=30)
        assert {1, 6, 7} <= set(found) and time.monotonic() - sent < 30
        assert found[6][0]["result"]["isError"] is False
        # The grandchild, which a plain subprocess timeout would leave running, is gone,
        # and so is the temporary worktree.
        assert wait_until(lambda: not _alive(grandchild), 30)
        assert wait_until(lambda: _worktrees(workspace) == 1, 30)
        assert server.close() == 0
        late = server.collect({5}, timeout=1)
        assert 5 not in late and 5 not in found  # cancelled: never answered
    finally:
        if server.process.poll() is None:
            server.process.kill()


@pytest.mark.skipif(shutil.which("git") is None, reason="git is required")
def test_live_timeout_stops_the_validation_tree_and_says_so(workspace, tmp_path):
    _git_workspace(workspace)
    pid_file = tmp_path / "grandchild.pid"
    server = LiveServer(workspace, "--timeout", "8")
    try:
        server.send({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}})
        server.send(_execute(5, pid_file))
        grandchild = _grandchild(pid_file)
        found = server.collect({5}, timeout=60)
        result = found[5][0]["result"]
        assert result["isError"] is False  # the call itself finished: the tool stopped
        outcome = result["structuredContent"]["result"]
        assert outcome["status"] == "rejected" and "exceeded" in outcome["reason"]
        assert outcome["termination"]["process_tree_stopped"] is True
        assert outcome["original_checkout_unchanged"] is True
        assert wait_until(lambda: not _alive(grandchild), 30)
        assert server.close() == 0
    finally:
        if server.process.poll() is None:
            server.process.kill()
