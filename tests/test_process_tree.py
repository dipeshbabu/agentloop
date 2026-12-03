"""Stopping a validation command's whole process tree (issue #433)."""

from __future__ import annotations

import sys
import threading
import time

import pytest

from agentloop.process_tree import run_process_tree
from tests.test_mcp_cancellation import _alive, wait_until


def _spawns_grandchild(pid_file, *, then="hang"):
    tail = "time.sleep(120)" if then == "hang" else "print('parent done', flush=True)"
    return [
        sys.executable,
        "-c",
        "import subprocess, sys, time\n"
        "child = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(120)'])\n"
        f"open({str(pid_file)!r}, 'w').write(str(child.pid))\n"
        "print('started', flush=True)\n" + tail + "\n",
    ]


def _grandchild(pid_file):
    assert wait_until(lambda: pid_file.exists() and pid_file.read_text().strip(), 30)
    return int(pid_file.read_text())


def test_timeout_stops_the_whole_tree(tmp_path):
    pid_file = tmp_path / "pid"
    began = time.monotonic()
    result = run_process_tree(_spawns_grandchild(pid_file), cwd=tmp_path, timeout=3)
    assert result["outcome"] == "timed_out" and time.monotonic() - began < 20
    assert result["termination"]["process_tree_stopped"] is True
    assert "started" in result["output_tail"]
    assert wait_until(lambda: not _alive(_grandchild(pid_file)), 15)


def test_cancellation_stops_the_whole_tree(tmp_path):
    pid_file = tmp_path / "pid"
    cancel = threading.Event()
    watcher = threading.Thread(target=lambda: (_grandchild(pid_file), cancel.set()), daemon=True)
    watcher.start()
    result = run_process_tree(_spawns_grandchild(pid_file), cwd=tmp_path, timeout=60, cancel=cancel)
    assert result["outcome"] == "cancelled"
    assert result["termination"]["process_tree_stopped"] is True
    assert wait_until(lambda: not _alive(_grandchild(pid_file)), 15)


def test_an_interrupted_caller_stops_the_whole_tree(tmp_path):
    import _thread

    pid_file = tmp_path / "pid"
    # Ctrl+C reaches only the caller: the command runs in its own session on POSIX.
    watcher = threading.Thread(
        target=lambda: (_grandchild(pid_file), _thread.interrupt_main()), daemon=True
    )
    watcher.start()
    with pytest.raises(KeyboardInterrupt):
        run_process_tree(_spawns_grandchild(pid_file), cwd=tmp_path, timeout=60)
    assert wait_until(lambda: not _alive(_grandchild(pid_file)), 15)


def test_a_leftover_child_cannot_block_the_result(tmp_path):
    # The parent exits at once but its child keeps running with the parent's
    # output. A pipe would stay open until the child exits; a file does not.
    pid_file = tmp_path / "pid"
    began = time.monotonic()
    result = run_process_tree(_spawns_grandchild(pid_file, then="exit"), cwd=tmp_path, timeout=60)
    assert result["outcome"] == "exited" and result["exit_code"] == 0
    assert time.monotonic() - began < 30
    assert "parent done" in result["output_tail"]
    grandchild = _grandchild(pid_file)
    if sys.platform != "win32":
        # POSIX: the process group is cleared after the command exits.
        assert wait_until(lambda: not _alive(grandchild), 15)
    else:  # Windows cannot find a child once its parent is gone (documented)
        import subprocess

        subprocess.run(["taskkill", "/F", "/PID", str(grandchild)], capture_output=True)


def test_exit_codes_output_and_start_failures(tmp_path):
    result = run_process_tree(
        [sys.executable, "-c", "print('hello'); raise SystemExit(3)"], cwd=tmp_path, timeout=60
    )
    assert result["outcome"] == "exited" and result["exit_code"] == 3
    assert "hello" in result["output_tail"] and "termination" not in result
    missing = run_process_tree([str(tmp_path / "no-such-program")], cwd=tmp_path, timeout=5)
    assert missing["outcome"] == "failed_to_start"


def test_long_output_keeps_only_the_tail(tmp_path):
    result = run_process_tree(
        [sys.executable, "-c", "print('x' * 100000 + 'END')"], cwd=tmp_path, timeout=60
    )
    assert result["output_tail"].rstrip().endswith("END") and len(result["output_tail"]) <= 2000


@pytest.mark.parametrize(
    "argv, timeout",
    [("python -c 1", 1), ([], 1), (["", "x"], 1), ([sys.executable], 0), ([sys.executable], 3601)],
)
def test_arguments_are_validated(tmp_path, argv, timeout):
    with pytest.raises(ValueError):
        run_process_tree(argv, cwd=tmp_path, timeout=timeout)
