"""Cache semantics and the candidate execution boundary (issue #436)."""

from __future__ import annotations

import os
import shutil
import sys
from pathlib import Path

import pytest

from agentloop import transformations
from agentloop.execution_ir import EFFECTS_KEY
from agentloop.tracer import trace_agent
from agentloop.transformations import (
    MEMOIZE,
    TransformationError,
    default_registry,
    execute_candidate,
    propose,
    validation_environment,
)
from tests.test_mcp_cancellation import _alive, wait_until
from tests.test_transformations import CACHE, OK, PURE, git, load

pytestmark = pytest.mark.skipif(shutil.which("git") is None, reason="git is required")

FUNCTIONS = '''"""Functions to cache."""

from __future__ import annotations

from agentloop.decorators import traceable

CALLS = []
RATE = 2


@traceable(capture_source=True)
def area(side):
    CALLS.append(side)
    if side < 0:
        raise ValueError("negative side")
    return side * side


@traceable(capture_source=True)
def total(items: list[int]):
    return sum(items)


@traceable(capture_source=True)
def tags(name) -> dict:
    return {"name": name}


@traceable(capture_source=True)
def pair(name):
    return [name, name]


@traceable(capture_source=True)
def priced(amount):
    global RATE
    return amount * RATE


class Shape:
    @traceable(capture_source=True)
    def size(self, side):
        return side
'''


@pytest.fixture
def repo(tmp_path):
    root = tmp_path / "repo"
    (root / "agent").mkdir(parents=True)
    (root / "agent/shapes.py").write_text(FUNCTIONS, encoding="utf-8", newline="\n")
    (root / "config.json").write_text('{\n  "model": "large"\n}\n', encoding="utf-8", newline="\n")
    git(root, "init", "-q")
    git(root, "config", "user.email", "test@example.invalid")
    git(root, "config", "user.name", "Test")
    git(root, "config", "core.autocrlf", "false")
    git(root, "add", ".")
    git(root, "commit", "-q", "-m", "init")
    return root


def traced(repo, function, *args):
    module = load(repo / "agent/shapes.py")
    target = module.Shape().size if function == "size" else getattr(module, function)
    with trace_agent("t") as trace:
        target(*args)
    trace.events[0].metadata[EFFECTS_KEY] = PURE
    return trace, trace.events[0].event_id


def memoize(repo, function, *args, **request):
    trace, span = traced(repo, function, *args)
    return propose(
        default_registry(), MEMOIZE.pass_id, {"span_id": span, **(request or CACHE)},
        repo=repo, trace=trace,
    )  # fmt: skip


def reasons(candidate):
    assert candidate["status"] == "abstained", candidate
    return " | ".join(candidate["reasons"])


# Cache semantics ------------------------------------------------------------------------


def test_the_cache_contract_must_be_declared(repo):
    missing = reasons(memoize(repo, "area", 3, span_only=True))
    for fragment in ("declare the cache", "arguments: 'hashable'", "returns: 'immutable'"):
        assert fragment in missing


@pytest.mark.parametrize(
    "cache, fragment",
    [
        ({"maxsize": 0, "scope": "process", "freshness": "static"}, "maxsize"),
        ({"maxsize": None, "scope": "process", "freshness": "static"}, "unbounded"),
        ({"maxsize": 10, "scope": "process", "freshness": "ttl"}, "go stale"),
        ({"maxsize": 10, "scope": "tenant", "freshness": "static"}, "request-local reuse"),
        ({"maxsize": 10, "scope": "everywhere", "freshness": "static"}, "every caller and tenant"),
    ],
)
def test_unbounded_stale_or_shared_caches_abstain(repo, cache, fragment):
    request = {**CACHE, "cache": cache}
    assert fragment in reasons(memoize(repo, "area", 3, **request))


def test_unhashable_inputs_abstain_whatever_is_declared(repo):
    assert "unhashable" in reasons(memoize(repo, "total", [1, 2]))


def test_mutable_returns_abstain_whatever_is_declared(repo):
    assert "which is mutable" in reasons(memoize(repo, "tags", "a"))
    assert "new mutable object" in reasons(memoize(repo, "pair", "a"))


def test_global_state_means_results_can_go_stale(repo):
    assert "global or nonlocal" in reasons(memoize(repo, "priced", 3))


def test_unsupported_callables_abstain(repo):
    assert "module-level" in reasons(memoize(repo, "size", 3))


def test_the_bounded_cache_holds_its_limit_and_never_caches_exceptions(repo, tmp_path):
    request = {**CACHE, "cache": {"maxsize": 4, "scope": "process", "freshness": "static"}}
    candidate = memoize(repo, "area", 3, **request)
    assert candidate["status"] == "proposed", candidate["reasons"]
    assert candidate["pass"]["version"] == "2"
    assert candidate["evidence"]["cache"]["maxsize"] == 4
    changed = tmp_path / "changed.py"
    changed.write_text(candidate["_after"]["agent/shapes.py"], encoding="utf-8")
    module = load(changed)
    cached = module.area.__wrapped__ if hasattr(module.area, "__wrapped__") else module.area
    with trace_agent("exercise"):
        for side in range(100):  # growth: never more than maxsize entries
            module.area(side)
        assert cached.cache_info().currsize == 4
        module.CALLS.clear()
        module.area(99), module.area(99)  # the most recent entry is served from the cache
        assert module.CALLS == []
        for _ in range(2):  # exception path: a failing call runs again every time
            with pytest.raises(ValueError):
                module.area(-1)
        assert module.CALLS == [-1, -1]


# Execution boundary ---------------------------------------------------------------------


def json_candidate(repo):
    request = {"file": "config.json", "pointer": "/model", "expected": "large", "value": "small"}
    candidate = propose(default_registry(), "config.json_set", request, repo=repo)
    assert candidate["status"] == "proposed"
    return candidate


def run(repo, validation, **options):
    return execute_candidate(
        json_candidate(repo), repo=repo, validation=validation, allow_execution=True, **options
    )


def test_passing_validation_is_not_a_verified_improvement(repo):
    result = run(repo, OK)
    assert result["status"] == "accepted" and result["validation_passed"] is True
    assert result["verified_improvement"] is False
    assert result["verification"].startswith("validation_only")
    assert result["runner"]["kind"] == "trusted_host"
    assert "not a security boundary" in result["runner"]["isolation"]
    assert result["cleanup"]["complete"] is True and result["original_head_unchanged"] is True
    failed = run(repo, [sys.executable, "-c", "raise SystemExit(2)"])
    assert failed["status"] == "rejected" and failed["validation_passed"] is False


def test_credentials_are_not_passed_to_validation_by_default(repo, monkeypatch):
    monkeypatch.setenv("AGENTLOOP_TEST_SECRET", "s3cret")
    probe = [sys.executable, "-c",
             "import os, sys; sys.exit(0 if 'AGENTLOOP_TEST_SECRET' in os.environ else 7)"]  # fmt: skip
    hidden = run(repo, probe)
    assert hidden["status"] == "rejected" and hidden["exit_code"] == 7
    assert "AGENTLOOP_TEST_SECRET" not in hidden["runner"]["environment"]["names"]
    assert "s3cret" not in repr(hidden)
    passed = run(repo, probe, env={"AGENTLOOP_TEST_SECRET": "given"})
    assert passed["status"] == "accepted"
    assert run(repo, probe, inherit_env=True)["status"] == "accepted"
    assert "PATH" in {name.upper() for name in validation_environment()}
    with pytest.raises(TransformationError):
        validation_environment({"A": 1})  # type: ignore[dict-item]


def test_untrusted_candidates_need_an_external_isolation_provider(repo):
    with pytest.raises(TransformationError, match="isolation provider"):
        run(repo, OK, untrusted=True)


class FakeSandbox:
    name = "fake-sandbox"

    def __init__(self, outcome=None, fail=False):
        self.calls, self.outcome, self.fail = [], outcome, fail

    def describe(self):
        return {"isolation": "test double; provides none"}

    def run(self, argv, *, workspace, env, timeout, cancel):
        self.calls.append({"argv": list(argv), "workspace": Path(workspace), "env": dict(env)})
        if self.fail:
            raise RuntimeError("sandbox unavailable")
        return self.outcome or {"outcome": "exited", "exit_code": 0, "output_tail": "ok"}


def test_an_isolation_provider_runs_validation_instead_of_the_host(repo):
    sandbox = FakeSandbox()
    marker = repo.parent / "host-ran"
    validation = [sys.executable, "-c", f"open({str(marker)!r}, 'w').write('x')"]
    result = run(repo, validation, isolation=sandbox, untrusted=True)
    assert result["status"] == "accepted" and not marker.exists()  # the host never ran it
    assert result["runner"] == {
        "kind": "external", "name": "fake-sandbox",
        "isolation": {"isolation": "test double; provides none"},
        "environment": result["runner"]["environment"],
    }  # fmt: skip
    call = sandbox.calls[0]
    assert call["argv"] == validation and call["workspace"].name == "checkout"


def test_a_failing_or_malformed_provider_is_an_error_not_a_pass(repo):
    assert run(repo, OK, isolation=FakeSandbox(fail=True))["status"] == "error"
    bad = FakeSandbox(outcome={"outcome": "exited", "exit_code": "0"})
    assert run(repo, OK, isolation=bad)["status"] == "error"
    weird = FakeSandbox(outcome={"outcome": "maybe"})
    assert run(repo, OK, isolation=weird)["validation_passed"] is False


def test_timeout_stops_the_validation_tree(repo, tmp_path):
    pid_file = tmp_path / "pid"
    validation = [sys.executable, "-c",
                  "import subprocess, sys, time\n"
                  "child = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(120)'])\n"
                  f"open({str(pid_file)!r}, 'w').write(str(child.pid))\n"
                  "time.sleep(120)\n"]  # fmt: skip
    result = run(repo, validation, timeout=3)
    assert result["status"] == "rejected" and "exceeded" in result["reason"]
    assert result["termination"]["process_tree_stopped"] is True
    grandchild = int(pid_file.read_text())
    assert wait_until(lambda: not _alive(grandchild), 15)
    assert result["cleanup"]["complete"] is True


def test_a_checkout_changed_during_validation_invalidates_the_result(repo):
    target = repo / "config.json"
    touch = [sys.executable, "-c", f"open({str(target)!r}, 'a').write(' ')"]
    result = run(repo, touch)
    assert result["status"] == "invalid" and result["validation_passed"] is False
    assert "files changed" in result["reason"]
    git(repo, "checkout", "--", "config.json")
    commit = [sys.executable, "-c",
              "import subprocess\n"
              f"subprocess.run(['git', '-C', {str(repo)!r}, 'commit', '-q', '--allow-empty', '-m', 'x'])\n"]  # fmt: skip
    moved = run(repo, commit)
    assert moved["status"] == "invalid" and "HEAD moved" in moved["reason"]


def test_a_stale_receipt_is_rejected_without_running_validation(repo):
    candidate = json_candidate(repo)
    (repo / "config.json").write_text('{\n  "model": "medium"\n}\n', encoding="utf-8")
    git(repo, "commit", "-qam", "change the value")
    marker = repo.parent / "ran"
    result = execute_candidate(candidate, repo=repo, allow_execution=True,
                               validation=[sys.executable, "-c", f"open({str(marker)!r}, 'w')"])  # fmt: skip
    assert result["status"] == "rejected" and "differs from the proposed" in result["reason"]
    assert not marker.exists() and result["validation_passed"] is False


def test_a_cleanup_failure_is_reported(repo, monkeypatch):
    real_git = transformations._git

    def failing_git(args, cwd, timeout=60):
        if args[:2] == ["worktree", "remove"]:
            return real_git(["rev-parse", "--verify", "no-such-ref"], cwd)  # exits non-zero
        return real_git(args, cwd, timeout)

    monkeypatch.setattr(transformations, "_git", failing_git)
    monkeypatch.setattr(transformations.shutil, "rmtree", lambda *a, **k: None)
    result = run(repo, OK)
    cleanup = result["cleanup"]
    assert cleanup["complete"] is False and cleanup["worktree_removed"] is False
    assert cleanup["worktree_remove_exit_code"] != 0 and result["rolled_back"] is False
    monkeypatch.undo()
    for line in git(repo, "worktree", "list", "--porcelain").splitlines():
        if line.startswith("worktree ") and Path(line[9:]).resolve() != repo.resolve():
            git(repo, "worktree", "remove", "--force", line[9:])
            shutil.rmtree(Path(line[9:]).parent, ignore_errors=True)


def test_execution_stays_opt_in_and_never_applies(repo):
    with pytest.raises(TransformationError, match="opt-in"):
        execute_candidate(json_candidate(repo), repo=repo, validation=OK)
    result = run(repo, OK)
    assert result["status"] == "accepted"
    assert '"large"' in (repo / "config.json").read_text(encoding="utf-8")  # not applied
    assert os.path.exists(repo / ".git") and git(repo, "status", "--porcelain") == ""
