"""Regression checks for CI smoke services that select their own ports."""

import http.client
from contextlib import nullcontext
from types import SimpleNamespace

import pytest

from scripts import ci_loopback


@pytest.mark.parametrize("banner", ["INFO: Uvicorn running", "srv  main: listening"])
def test_waits_for_a_complete_local_address_and_healthy_worker(tmp_path, monkeypatch, banner):
    log = tmp_path / "server.log"
    log.write_text(
        f"{banner} on http://other.invalid:4321\n{banner} on http://127.0.0.1:39",
        encoding="utf-8",
    )
    probes = []
    statuses = iter([503, 200])

    def advance(delay):
        if not probes:
            with log.open("a", encoding="utf-8") as stream:
                stream.write("380 (ready)\n")

    class Probe:
        def __init__(self, host, port, timeout):
            probes.append((host, port))

        def request(self, method, path):
            assert (method, path) == ("GET", "/health")

        def getresponse(self):
            return nullcontext(SimpleNamespace(status=next(statuses)))

        def close(self):
            pass

    ticks = iter(range(12))
    monkeypatch.setattr(
        ci_loopback, "time", SimpleNamespace(monotonic=ticks.__next__, sleep=advance)
    )
    monkeypatch.setattr(http.client, "HTTPConnection", Probe)
    child = SimpleNamespace(poll=lambda: None)
    assert ci_loopback.wait_for_loopback(child, log, timeout=10) == 39380
    assert probes == [("127.0.0.1", 39380), ("127.0.0.1", 39380)]


def test_exited_child_and_missing_or_invalid_address_fail_closed(tmp_path):
    log = tmp_path / "server.log"
    log.write_text("listening on http://127.0.0.1:70000\n", encoding="utf-8")
    with pytest.raises(RuntimeError, match="exited before readiness"):
        ci_loopback.wait_for_loopback(SimpleNamespace(poll=lambda: 1), log, timeout=10)
    child = SimpleNamespace(poll=lambda: None)
    with pytest.raises(RuntimeError, match="invalid port"):
        ci_loopback.wait_for_loopback(child, log, timeout=10)
    log.write_text("", encoding="utf-8")
    with pytest.raises(RuntimeError, match="deadline"):
        ci_loopback.wait_for_loopback(child, log, timeout=0)
