"""Run a host-approved command and stop its whole process tree on demand.

``subprocess.run(timeout=...)`` kills only the direct child. A validation
command such as a test runner or a script starts children of its own; those
survive the timeout, and on POSIX they keep the output pipe open, so the call
can block long past its deadline. ``run_process_tree`` instead:

* starts the command in its own process group (POSIX session; on Windows the
  tree is found from the parent with ``taskkill /T``),
* writes output to a temporary file, so a surviving descendant can never block
  the caller on a pipe,
* polls for completion, a cancellation event and the deadline, and
* on timeout or cancellation stops the tree and reports whether it is gone.

It never uses a shell. It is not a sandbox: the command runs with the caller's
permissions, and only on hosts that explicitly approved it.

Limitations, stated in every result as ``termination.method``:

* POSIX: the process group is signalled (SIGTERM, then SIGKILL after a grace
  period) and checked until no member remains. A descendant that starts its
  own session (``setsid``) leaves the group and is not stopped.
* Windows: ``taskkill /T /F`` stops the parent and the descendants it can
  still find from the parent. A descendant whose parent already exited is no
  longer in that tree and is not stopped.
"""

from __future__ import annotations

import os
import shutil
import signal
import subprocess  # nosec B404 - host-approved argv only, never a shell
import sys
import tempfile
import threading
import time
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

# POSIX-only, looked up so the module type-checks and imports on Windows too.
_KILLPG: Any = getattr(os, "killpg", None)
_SIGKILL: Any = getattr(signal, "SIGKILL", None)

POLL_S = 0.05
GRACE_S = 2.0
OUTPUT_TAIL = 2000


def run_process_tree(
    argv: Sequence[str],
    *,
    cwd: str | os.PathLike[str],
    timeout: float,
    cancel: threading.Event | None = None,
    env: Mapping[str, str] | None = None,
    stdin_text: str | None = None,
) -> dict[str, Any]:
    """Run ``argv`` until it exits, ``timeout`` seconds pass, or ``cancel`` is set.

    ``env`` is the command's whole environment; ``None`` inherits this
    process's environment. ``stdin_text`` is given to the command as its
    standard input; without it, the input is empty.

    Returns ``outcome`` (``exited``, ``timed_out``, ``cancelled`` or
    ``failed_to_start``), ``exit_code`` when it exited, ``output_tail`` and,
    when it was stopped, ``termination``: the method used and whether every
    process the method can see is gone (``process_tree_stopped``).
    """
    if isinstance(argv, str) or not argv or not all(isinstance(a, str) and a for a in argv):
        raise ValueError("argv must be a non-empty list of strings")
    if not 0 < timeout <= 3600:
        raise ValueError("timeout must be between 0 and 3600 seconds")
    deadline = time.monotonic() + timeout
    with tempfile.TemporaryFile() as output, tempfile.TemporaryFile() as given:
        if stdin_text is not None:
            # A file, like the output: the command can't block us on a pipe.
            given.write(stdin_text.encode("utf-8"))
            given.seek(0)
        options: dict[str, Any] = {}
        if sys.platform != "win32":
            options["start_new_session"] = True
        try:
            process = subprocess.Popen(  # nosec B603 - host-approved argv, no shell
                list(argv),
                cwd=Path(cwd),
                stdin=subprocess.DEVNULL if stdin_text is None else given,
                stdout=output,
                stderr=subprocess.STDOUT,
                env=None if env is None else dict(env),
                **options,
            )
        except OSError as error:
            return {"outcome": "failed_to_start", "error": type(error).__name__}
        stop_reason = None
        try:
            while True:
                try:
                    process.wait(timeout=POLL_S)
                    break
                except subprocess.TimeoutExpired:
                    if cancel is not None and cancel.is_set():
                        stop_reason = "cancelled"
                        break
                    if time.monotonic() >= deadline:
                        stop_reason = "timed_out"
                        break
        except BaseException:
            # Ctrl+C or any other interruption of the caller: the command runs in
            # its own session on POSIX, so the terminal's interrupt never reaches
            # it. Stop its tree before letting the interruption through.
            _stop_tree(process)
            raise
        result: dict[str, Any]
        if stop_reason is None:
            result = {"outcome": "exited", "exit_code": process.returncode}
            if sys.platform != "win32":
                # Descendants left behind by a command that already exited.
                _signal_group(process.pid, _SIGKILL)
        else:
            result = {"outcome": stop_reason, "termination": _stop_tree(process)}
        output.seek(0)
        tail = output.read()[-OUTPUT_TAIL * 4 :].decode("utf-8", errors="replace")
        result["output_tail"] = tail[-OUTPUT_TAIL:]
        return result


def _stop_tree(process: subprocess.Popen[bytes]) -> dict[str, Any]:
    stop = _stop_tree_windows if os.name == "nt" else _stop_tree_posix
    return stop(process)


def _signal_group(pgid: int, sig: int) -> bool:
    """Signal a process group; False when no member exists any more."""
    try:
        _KILLPG(pgid, sig)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def _stop_tree_posix(process: subprocess.Popen[bytes]) -> dict[str, Any]:
    pgid = process.pid  # start_new_session makes the child its group leader
    _signal_group(pgid, signal.SIGTERM)
    end = time.monotonic() + GRACE_S
    while time.monotonic() < end and _group_alive(process, pgid):
        time.sleep(POLL_S)
    if _group_alive(process, pgid):
        _signal_group(pgid, _SIGKILL)
        end = time.monotonic() + GRACE_S
        while time.monotonic() < end and _group_alive(process, pgid):
            time.sleep(POLL_S)
    stopped = not _group_alive(process, pgid)
    return {"method": "process_group_signal", "process_tree_stopped": stopped}


def _group_alive(process: subprocess.Popen[bytes], pgid: int) -> bool:
    process.poll()  # reap our own child so it does not count as a member
    return _signal_group(pgid, 0)


def _stop_tree_windows(process: subprocess.Popen[bytes]) -> dict[str, Any]:
    taskkill = shutil.which("taskkill") or os.path.join(
        os.environ.get("SystemRoot", r"C:\Windows"), "System32", "taskkill.exe"
    )
    killed = None
    # taskkill stops children before their parent. A parent that exits on its own
    # once its child is gone (a launcher, say) makes taskkill exit 255 with "no
    # running instance" although nothing is left. A second pass settles it: it
    # exits 0 when it stopped something still running and 128 when nothing is.
    for _attempt in range(2):
        try:
            killed = subprocess.run(  # nosec B603 - fixed system tool, no shell
                [taskkill, "/T", "/F", "/PID", str(process.pid)],
                stdin=subprocess.DEVNULL,
                capture_output=True,
                timeout=30,
                check=False,
            ).returncode
        except (OSError, subprocess.TimeoutExpired):
            process.kill()
            break
        if killed in (0, 128):
            break
    try:
        process.wait(timeout=GRACE_S)
    except subprocess.TimeoutExpired:
        process.kill()
        try:
            process.wait(timeout=GRACE_S)
        except subprocess.TimeoutExpired:
            pass
    # taskkill exits 0 when it stopped the tree and 128 when nothing was left.
    stopped = process.poll() is not None and killed in (0, 128)
    return {"method": "taskkill_tree", "process_tree_stopped": stopped}


__all__ = ["run_process_tree"]
