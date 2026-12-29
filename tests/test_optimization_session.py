"""One resumable optimization session from host config to verdict (issue #437)."""

from __future__ import annotations

import json
import shutil
import subprocess
import sys
import threading
from types import SimpleNamespace

import pytest

from agentloop import optimization_session
from agentloop.experience_ledger import ExperienceScope, from_search_report
from agentloop.optimization_session import Session, SessionError, run_session
from agentloop.pass_proposals import (
    _observed_trial,
    cache_trial_scope,
    review_cache_history,
    review_cache_sizes,
)
from agentloop.scheduling_types import SCHEDULE_KEY
from agentloop.session_workflow import session_status
from agentloop.tracer import AgentTrace
from agentloop.transformations import TransformationError
from tests.session_fixture import (
    AGENT,
    RUNNER,
    VERIFY_STAGE,
    build,
    git,
    retrying,
    scheduling,
    verifying,
)

pytestmark = pytest.mark.skipif(shutil.which("git") is None, reason="git is required")


def cli(*args, cwd=None):
    return subprocess.run(  # nosec B603 - fixed test command
        [sys.executable, "-c", "from agentloop.entrypoint import app; app()", *args],
        capture_output=True, text=True, encoding="utf-8", timeout=600, cwd=cwd,
    )  # fmt: skip


@pytest.fixture(scope="module")
def finished(tmp_path_factory):
    """A complete session run through the installed command."""
    root = tmp_path_factory.mktemp("session")
    config = build(root)
    plan = cli("session", "plan", str(config), "--out", str(root / "out"), "--json")
    approval = json.loads(plan.stdout)["plan_id"]
    result = cli("session", "run", str(config), "--out", str(root / "out"), "--approve", approval)
    assert result.returncode == 0, result.stderr
    return root, result


def report(root):
    return json.loads((root / "out/report.json").read_text(encoding="utf-8"))


# End to end -----------------------------------------------------------------------------


def test_the_installed_command_takes_a_real_finding_to_a_verified_verdict(finished):
    root, result = finished
    assert "Verdict: recommend_for_review" in result.stdout
    assert "Nothing was applied." in result.stdout
    data = report(root)
    assert data["verdict"] == "recommend_for_review" and data["recommendation"] == ["c1"]
    binding = data["bindings"][0]
    assert binding["rule_id"] == "parallelize_tools"  # a real finding from the baseline
    assert binding["pass"] == "ast.memoize_pure_function" and binding["candidate"] == "c1"
    assert binding["tasks"] == ["t1", "t2", "t3"]
    assert "+@functools.lru_cache(maxsize=128)" in data["candidates"]["c1"]["diff"]
    acceptance = data["acceptance"]
    assert acceptance["verdict"] == "accepted"
    # Each input contains five calls to two distinct lookups. Only misses advance the clock.
    interval = acceptance["effect"]["interval"]
    assert interval["lower"] == interval["upper"] == 60.0
    assert acceptance["effect"]["interval"]["task_count"] == 6
    assert data["planned_attempts"]["held_out"] == 2 * 6 * 2
    assert data["candidates"]["c1"]["rollback"]
    markdown = (root / "out/report.md").read_text(encoding="utf-8")
    assert "git apply" in markdown and "git apply -R" in markdown


def test_the_baseline_checkout_is_never_changed(finished):
    root, _ = finished
    repo = root / "repo"
    assert report(root)["applied"] is False and report(root)["checkout_unchanged"] is True
    assert git(repo, "status", "--porcelain") == ""
    assert "functools" not in (repo / "app/agent.py").read_text(encoding="utf-8")
    worktrees = git(repo, "worktree", "list", "--porcelain").count("worktree ")
    assert worktrees == 1  # every temporary worktree was removed


def test_the_frozen_session_records_its_identities(finished):
    root, _ = finished
    frozen = json.loads((root / "out/session.json").read_text(encoding="utf-8"))["frozen"]
    assert frozen["source_revision"] == git(root / "repo", "rev-parse", "HEAD").strip()
    assert frozen["pass_versions"]["ast.memoize_pure_function"] == "2"
    assert frozen["reserve_held_out_attempts"] is True
    assert [item["id"] for item in frozen["manifest"]["held_out"]] == [f"h{i}" for i in range(1, 7)]
    for key in ("config_sha256", "workload_sha256", "runner_sha256", "manifest_sha256"):
        assert len(frozen[key]) == 64
    verified = cli("session", "verify", str(root / "out"))
    assert verified.returncode == 0 and json.loads(verified.stdout)["state"] == "reported"


def test_the_frozen_session_verdict_applies_only_to_the_tested_cache_size(finished):
    root, _ = finished
    session = Session.open(root / "out")
    frozen = session.data()["frozen"]
    accepted = report(root)
    candidate = json.loads((root / "out/candidates/c1.json").read_text(encoding="utf-8"))
    trace = AgentTrace.from_json(root / "out/baseline/t1.json")
    optimization_session._declare_effects(trace, frozen["config"]["effects"])
    review = review_cache_sizes(
        candidate["request"], allowed_maxsizes=[64], repo=root / "repo", trace=trace
    )
    reference = review["reference"]
    assert accepted["acceptance"]["verdict"] == "accepted"
    assert reference["maxsize"] == 128
    assert reference["candidate_receipt_sha256"] == accepted["candidates"]["c1"]["receipt_sha256"]
    assert review["alternatives"][0]["maxsize"] == 64
    assert (
        review["alternatives"][0]["candidate_receipt_sha256"]
        != reference["candidate_receipt_sha256"]
    )
    assert review["validation"]["quality_verified"] is None
    assert review["validation"]["latency_change_ms"] is None

    scope = cache_trial_scope(session)
    source = (session, session.data()["search_sha256"])
    history = review_cache_history(review, [source, source], scope=scope)
    assert [row["status"] for row in history["variants"]] == ["accepted", "untried"]
    assert len(history["variants"][0]["observations"]) == 1
    assert history["variants"][1]["observations"] == []
    assert history["next_trials"] == [
        {
            "maxsize": 64,
            "candidate_receipt_sha256": review["alternatives"][0]["candidate_receipt_sha256"],
            "reason": "near_verified_size",
        }
    ]
    assert history["limits"]["quality_of_new_variants"] is None
    stale = review_cache_history(review, [source], scope={**scope, "source_revision": "other"})
    assert stale["sessions"][0]["status"] == "incompatible_scope"
    assert stale["variants"][0]["status"] == "untried"


def test_cache_history_rejects_a_changed_search_even_when_session_inputs_verify(finished, tmp_path):
    root, _ = finished
    session = Session.open(root / "out")
    scope = cache_trial_scope(session)
    frozen = session.data()["frozen"]
    trace = AgentTrace.from_json(root / "out/baseline/t1.json")
    optimization_session._declare_effects(trace, frozen["config"]["effects"])
    candidate = session._candidates()["c1"]
    review = review_cache_sizes(
        candidate["request"], allowed_maxsizes=[64], repo=root / "repo", trace=trace
    )
    altered = tmp_path / "out"
    shutil.copytree(root / "out", altered)
    search_file = altered / "search.json"
    search = json.loads(search_file.read_bytes())
    search["attempts"][0]["evaluation_s"] += 1
    search_file.write_text(json.dumps(search), encoding="utf-8")
    with pytest.raises(TransformationError, match="changed after capture"):
        review_cache_history(
            review, [(Session(altered), session.data()["search_sha256"])], scope=scope
        )


@pytest.mark.parametrize(
    ("selected", "stop", "status"),
    [
        (["candidate"], None, "rejected"),
        (["candidate", "other"], None, "combined_evidence"),
        ([], "cancelled", "incomplete"),
        ([], None, "tuning_only"),
    ],
)
def test_cache_history_only_attributes_independent_single_variant_outcomes(selected, stop, status):
    search = {
        "attempts": [{"interventions": ["candidate"]}],
        "selected": selected,
        "stop_reason": stop,
        "decision": {"policy": "acceptance_contract"},
        "held_out": {
            "pairs": 6,
            "acceptance": {
                "verdict": "rejected",
                "effect": {"case_summary": {"mean": -42.0}},
                "primary": {"metric": "runtime_ms"},
            },
        },
    }
    evidence = _observed_trial(search, "candidate")
    assert evidence["status"] == status
    assert evidence["observed_gain_pct"] == (-42.0 if status == "rejected" else None)


# Tampering ------------------------------------------------------------------------------


@pytest.mark.parametrize("target", ["candidate", "journal", "dispatch", "config"])
def test_tampering_is_detected(finished, tmp_path, target):
    root, _ = finished
    copy = tmp_path / "out"
    shutil.copytree(root / "out", copy)
    if target == "candidate":
        path = copy / "candidates/c1.json"
        data = json.loads(path.read_text(encoding="utf-8"))
        data["diff"] = data["diff"].replace("maxsize=128", "maxsize=None")
        path.write_text(json.dumps(data), encoding="utf-8")
    elif target == "journal":
        path = copy / "journal.jsonl"
        lines = path.read_text(encoding="utf-8").splitlines()
        lines[3] = lines[3].replace('"quality":1.0', '"quality":0.5')
        path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    elif target == "dispatch":
        path = copy / "dispatch.json"
        data = json.loads(path.read_text(encoding="utf-8"))
        data["key"]["case"] = "changed"
        path.write_text(json.dumps(data), encoding="utf-8")
    else:
        path = copy / "session.json"
        data = json.loads(path.read_text(encoding="utf-8"))
        data["frozen"]["config"]["acceptance"]["min_improvement_pct"] = 0.0
        path.write_text(json.dumps(data), encoding="utf-8")
    with pytest.raises(SessionError, match="changed"):
        Session.open(copy)
    result = cli("session", "verify", str(copy))
    assert result.returncode == 2 and "changed" in result.stderr


# Resume ---------------------------------------------------------------------------------


def test_an_interrupted_session_resumes_without_rerunning_recorded_attempts(tmp_path, monkeypatch):
    config = build(tmp_path)
    out = tmp_path / "out"
    cancel = threading.Event()

    append = Session._append

    def stop_after_attempts(session, record, entries):
        append(session, record, entries)
        if len(entries) == 8:
            cancel.set()

    monkeypatch.setattr(Session, "_append", stop_after_attempts)
    first = run_session(config, out, cancel=cancel)
    assert first["status"] == "interrupted"
    before = (out / "journal.jsonl").read_text(encoding="utf-8").splitlines()
    assert len(before) >= 8
    traces_before = sorted(p.name for p in (out / "attempts").glob("*.json"))

    resumed = run_session(None, out, resume=True)
    assert resumed["verdict"] == "recommend_for_review"
    after = (out / "journal.jsonl").read_text(encoding="utf-8").splitlines()
    assert after[: len(before)] == before  # recorded attempts were replayed, not rerun
    assert len(after) == resumed["attempts"] == 30
    assert (
        sorted(p.name for p in (out / "attempts").glob("*.json"))[: len(traces_before)]
        == traces_before
    )


def test_older_session_replays_its_recorded_optional_combination(tmp_path, monkeypatch):
    config = build(tmp_path, budget={"max_attempts": 33})
    session = Session.create(config, tmp_path / "out")
    state = session.data()
    frozen = state["frozen"]
    del frozen["reserve_held_out_attempts"]
    del frozen["dispatch_accounting"]
    frozen["plan_id"] = optimization_session._sha(
        {key: frozen[key] for key in optimization_session.PLAN_FIELDS if key in frozen}
    )
    optimization_session._write_atomic(session.state_path, state)
    assert session.verify()["attempts"] == 0

    candidates = {
        name: {
            "status": "proposed",
            "receipt_sha256": name,
            "changes": [{"path": f"{name}.py"}],
        }
        for name in ("c1", "c2")
    }
    monkeypatch.setattr(session, "_candidates", lambda: candidates)
    dispatches = []
    cancellation = threading.Event()
    stopped = False

    def run_task(combo, task, *, cancel, **kwargs):
        nonlocal stopped
        dispatches.append((combo, task["id"]))
        if len(combo) == 2 and not stopped:
            stopped = True
            cancel.set()
        return {
            "status": "ok",
            "result": {"quality": 1, "runtime_ms": 100 - 30 * len(combo)},
        }

    workspace = SimpleNamespace(run_task=run_task)
    interrupted = session._search(workspace, cancellation)
    assert interrupted["stop_reason"] == "cancelled"
    previous = session._journal()
    assert previous[-1]["key"] == {"interventions": ["c1", "c2"], "case": "t1"}

    dispatched = len(dispatches)
    resumed = session._search(workspace, None)
    assert dispatches[dispatched] == (("c1", "c2"), "t2")
    assert session._journal()[: len(previous)] == previous
    assert resumed["stop_reason"] == "attempt_budget_exhausted"
    assert "reserve_held_out_attempts" not in resumed["specification"]


@pytest.mark.parametrize(
    ("interruption", "phase", "has_cost_limit"),
    [
        (KeyboardInterrupt, "held_out", False),
        (SystemExit, "held_out", True),
        (SystemExit, "combination", False),
    ],
)
def test_reserved_dispatch_is_never_retried_after_interruption(
    tmp_path, monkeypatch, interruption, phase, has_cost_limit
):
    limit = 36 if phase == "combination" else 30
    budget = {"max_attempts": limit}
    if has_cost_limit:
        budget["max_cost_usd"] = 1.0
    session = Session.create(build(tmp_path, budget=budget), tmp_path / "out")
    names = ("c1", "c2") if phase == "combination" else ("c1",)
    candidates = {
        name: {"receipt_sha256": name, "changes": [{"path": f"{name}.py"}]} for name in names
    }
    monkeypatch.setattr(
        session, "_candidates", lambda _folder=None: candidates if not _folder else {}
    )
    # verify() checks candidate integrity, so give the fake receipts valid hashes.
    for candidate in candidates.values():
        candidate["_session_sha256"] = optimization_session._sha(candidate)

    dispatches = []
    stop_index = 10 if phase == "combination" else 6

    def run_task(combo, task, **_kwargs):
        index = len(dispatches)
        key = {"interventions": list(combo), "case": task["id"]}
        dispatch = json.loads(session.dispatch_path.read_text(encoding="utf-8"))
        assert dispatch["index"] == index and dispatch["key"] == key
        dispatches.append(key)
        if index == stop_index:
            raise interruption
        return {
            "status": "ok",
            "result": {"quality": 1, "runtime_ms": 100 - 30 * len(combo), "cost_usd": 0.01},
        }

    workspace = SimpleNamespace(run_task=run_task)
    if interruption is SystemExit:
        with pytest.raises(SystemExit):
            session._search(workspace, None)
        assert len(session._journal()) == stop_index
    else:
        assert session._search(workspace, None)["stop_reason"] == "interrupted"
        assert len(session._journal()) == stop_index + 1
    assert session.verify()["attempts"] == len(dispatches) == stop_index + 1

    resumed = session._search(workspace, None)
    journal = session._journal()
    assert [row["key"] for row in journal] == dispatches
    assert journal[stop_index]["status"] == "interrupted"
    assert journal[stop_index]["result"]["cost_usd"] is None
    assert resumed["attempts"][stop_index]["phase"] == phase
    assert resumed["budget"]["attempts"]["used"] == len(dispatches)
    if has_cost_limit:
        assert resumed["stop_reason"] == "cost_unknown"
        assert resumed["budget"]["cost"]["upper_bound_usd"] is None
        assert len(dispatches) == stop_index + 1
    else:
        assert len(dispatches) == limit
    if phase == "held_out":
        assert resumed["decision"]["status"] in {"rejected", "indeterminate", "incomplete"}
    else:
        assert len(resumed["decision"]["recommendation"]) == 1


def test_a_second_writer_cannot_run_the_same_session(tmp_path):
    session = Session.create(build(tmp_path), tmp_path / "out")
    with optimization_session._session_lock(session.root):
        with pytest.raises(SessionError, match="session is already running"):
            session.run()
    assert session.verify()["attempts"] == 0


def test_native_cancelled_dispatch_still_counts_on_resume(tmp_path):
    calls = tmp_path / "runner-invocations.txt"
    runner = RUNNER.replace("import sys", "import sys\nimport time\nfrom pathlib import Path")
    runner = runner.replace(
        "with trace_agent",
        f"""calls = Path({str(calls)!r})
previous = calls.read_text().splitlines() if calls.exists() else []
with calls.open("a") as stream:
    stream.write(request["task_id"] + "\\n")
if request["task_id"] == "h1" and "h1" not in previous:
    time.sleep(30)
with trace_agent""",
    )
    config = build(
        tmp_path,
        files={"tracked_runner.py": runner},
        runner=["{python}", "tracked_runner.py"],
        budget={"max_attempts": 7},
    )
    out = tmp_path / "out"
    cancel = threading.Event()

    def stop_after_launch():
        while not cancel.wait(0.02):
            if calls.exists() and "h1" in calls.read_text().splitlines():
                cancel.set()

    observer = threading.Thread(target=stop_after_launch, daemon=True)
    observer.start()
    try:
        first = run_session(config, out, cancel=cancel)
    finally:
        cancel.set()
        observer.join(timeout=2)
    assert first["status"] == "interrupted"
    before = calls.read_text().splitlines()
    assert len(before) == 3 + 7  # initial diagnostic captures plus the search budget
    assert before[-1] == "h1"

    checkpoint = first["search_checkpoint"]
    assert session_status(out)["search_checkpoint"] == checkpoint
    assert not (out / "search.json").exists()
    path = out / checkpoint["path"]
    saved = path.read_bytes()
    search = json.loads(saved)
    cases = {
        case: ExperienceScope("project", "app", case, split, "synthetic")
        for split, field in (("tuning", "tuning_cases"), ("held_out", "held_out_cases"))
        for case in search["specification"][field]
    }
    rows = from_search_report(
        search,
        expected_sha256=checkpoint["sha256"],
        cases=cases,
        decision_scope=ExperienceScope("project", "app", "round", "held_out", "synthetic"),
    )
    by_slot = {row["source"]["slot"]: row for row in rows}
    assert by_slot["decision"]["outcome"]["status"] == "cancelled"
    assert by_slot["attempt-6"]["outcome"]["status"] == "cancelled"
    assert by_slot["attempt-6"]["measurements"]["reported_cost_usd"] is None

    resumed = run_session(None, out, resume=True)
    assert resumed["verdict"] == "incomplete"
    assert resumed["budget"]["attempts"] == {"limit": 7, "used": 7}
    assert calls.read_text().splitlines() == before
    assert path.read_bytes() == saved


def test_a_moved_source_revision_refuses_to_resume(tmp_path):
    config = build(tmp_path)
    Session.create(config, tmp_path / "out")
    repo = tmp_path / "repo"
    (repo / "app/agent.py").write_text(AGENT + "\n# edited\n", encoding="utf-8")
    git(repo, "commit", "-qam", "edit the agent")
    with pytest.raises(SessionError, match="moved from the frozen source revision"):
        run_session(None, tmp_path / "out", resume=True)


def test_a_session_directory_is_never_reused(tmp_path):
    config = build(tmp_path)
    Session.create(config, tmp_path / "out")
    with pytest.raises(SessionError, match="not empty"):
        Session.create(config, tmp_path / "out")


# Findings that don't become candidates ------------------------------------------------------


def test_spans_without_declared_effects_abstain_with_the_reason(tmp_path):
    result = run_session(build(tmp_path, effects={}), tmp_path / "out")
    assert result["verdict"] == "no_candidates" and result["recommendation"] == []
    reasons = " ".join(" ".join(b.get("reasons") or []) for b in result["bindings"])
    assert "effect 'none'" in reasons
    assert all(b["status"] == "abstained" for b in result["bindings"])


def test_a_pass_without_host_settings_abstains(tmp_path):
    result = run_session(build(tmp_path, passes={}), tmp_path / "out")
    assert result["verdict"] == "no_candidates"
    assert result["bindings"][0]["reasons"] == [
        "the config has no settings for ast.memoize_pure_function"
    ]


def test_findings_no_pass_applies_to_are_reported_unsupported(tmp_path, monkeypatch):
    from agentloop import findings

    real = findings.build_diagnosis

    def with_unsupported(trace, **kwargs):
        diagnosis = real(trace, **kwargs)
        extra = dict(
            diagnosis["findings"][0], rule_id="split_large_step", title="Split", finding_id="f-x"
        )
        diagnosis["findings"] = [*diagnosis["findings"], extra]
        return diagnosis

    monkeypatch.setattr(findings, "build_diagnosis", with_unsupported)
    result = run_session(build(tmp_path, budget={"max_attempts": 3}), tmp_path / "out")
    unsupported = [b for b in result["bindings"] if b["status"] == "unsupported"]
    assert unsupported and unsupported[0]["rule_id"] == "split_large_step"
    assert unsupported[0]["reasons"] == ["no registered pass applies to this finding"]


# Verdicts that must not recommend ---------------------------------------------------------


def test_budget_exhaustion_gives_an_incomplete_verdict(tmp_path):
    result = run_session(build(tmp_path, budget={"max_attempts": 6}), tmp_path / "out")
    assert result["verdict"] == "incomplete" and result["recommendation"] == []
    assert "attempt_budget_exhausted" in result["reason"]
    assert result["budget"]["attempts"]["used"] == 6


def test_wrong_answers_are_rejected_even_when_faster(tmp_path):
    wrong = AGENT.replace('"japan": "Tokyo"', '"japan": "Kyoto"')
    result = run_session(build(tmp_path, agent=wrong), tmp_path / "out")
    assert result["verdict"] == "rejected"
    assert "below the required 1" in result["reason"]


def test_configs_are_validated_before_anything_runs(tmp_path):
    good = json.loads(build(tmp_path).read_text(encoding="utf-8"))
    cases = [
        ({"schema": "other"}, "schema"),
        ({"surprise": 1}, "unknown config fields"),
        ({"runner": "python runner.py"}, "argv"),
        ({"held_out": ["t1"]}, "both a tuning and a held-out"),
        ({"tuning": ["nope"]}, "not in the workload"),
        ({"objective": "quality"}, "objective"),
        ({"acceptance": {"min_improvement_pct": -1}}, "acceptance"),
        ({"timeout_s": 0}, "timeout_s"),
    ]
    for change, fragment in cases:
        path = tmp_path / "bad.json"
        path.write_text(json.dumps({**good, **change}), encoding="utf-8")
        with pytest.raises(SessionError, match=fragment):
            optimization_session.load_config(path)
    assert not (tmp_path / "out").exists()


# Stage passes (issue #438) ------------------------------------------------------------------


def test_an_unneeded_verifier_is_detected_and_recommended_for_removal(tmp_path):
    result = run_session(verifying(tmp_path, needed=False), tmp_path / "out")
    assert result["verdict"] == "recommend_for_review" and result["recommendation"] == ["c1"]
    binding = next(b for b in result["bindings"] if b["status"] == "proposed")
    assert binding["rule_id"] == "unchanged_output"
    assert binding["pass"] == "stage.skip_unchanged_check"
    candidate = result["candidates"]["c1"]
    assert '"verify": false' in candidate["diff"]
    assert candidate["evidence"]["predicted_savings"]["basis"] == "estimate"
    assert candidate["evidence"]["validation_obligations"]
    assert result["acceptance"]["verdict"] == "accepted"
    markdown = (tmp_path / "out/report.md").read_text(encoding="utf-8")
    assert "Predicted savings (estimate, not measured)" in markdown


def test_a_verifier_needed_only_on_held_out_tasks_is_detected_but_rejected(tmp_path):
    # Detection: on every tuning task the verifier returned its draft unchanged.
    result = run_session(verifying(tmp_path, needed=True), tmp_path / "out")
    assert any(b["status"] == "proposed" for b in result["bindings"])
    # Safe removal: held-out quality drops, so equal digests and a large speedup don't count.
    assert result["verdict"] == "rejected" and result["recommendation"] == []
    assert "below the required 1" in result["reason"]
    assert result["acceptance"]["effect"]["interval"]["lower"] == pytest.approx(100 * 50 / 51)


def test_a_stage_the_config_does_not_declare_abstains(tmp_path):
    other = {**VERIFY_STAGE, "span_name": "polish_answer"}
    config = verifying(tmp_path, needed=False, passes={"stage.skip_unchanged_check": [other]})
    result = run_session(config, tmp_path / "out")
    assert result["verdict"] == "no_candidates"
    assert result["bindings"][0]["reasons"] == [
        "the config declares no stage.skip_unchanged_check stage for the finding's calls"
    ]


# Scheduling and retry plans (issue #439) ----------------------------------------------------


def test_declared_independent_lookups_run_concurrently_and_match_the_simulation(tmp_path):
    out = tmp_path / "out"
    result = run_session(scheduling(tmp_path, racy=False), out)
    assert result["verdict"] == "recommend_for_review" and result["recommendation"] == ["c1"]
    binding = next(b for b in result["bindings"] if b["status"] == "proposed")
    assert (binding["rule_id"], binding["pass"]) == (
        "parallelize_tools",
        "schedule.concurrent_tools",
    )
    assert '"max_concurrency": 5' in result["candidates"]["c1"]["diff"]
    (check,) = result["prediction_check"]
    # Five 40 ms service rounds become one on the fixture clock.
    assert check["simulated_gain_pct"] == 80
    assert check["measured_interval_pct"] == [80, 80]
    assert check["simulation_inside_interval"] is True
    assert result["acceptance"]["pairs"] == 12
    # Independently check the real scheduler, including every held-out attempt.
    for line in (out / "journal.jsonl").read_text(encoding="utf-8").splitlines():
        attempt = json.loads(line)
        trace = AgentTrace.from_json(out / attempt["trace_file"])
        (schedule,) = trace.metadata[SCHEDULE_KEY]["records"].values()
        assert schedule["status"] == "completed"
        assert schedule["peak_running"] == (5 if attempt["key"]["interventions"] else 1)
        assert attempt["result"]["quality"] == 1
    markdown = (out / "report.md").read_text(encoding="utf-8")
    assert "## Simulation versus measurement" in markdown


def test_a_faster_agent_that_answers_wrong_under_concurrency_is_rejected(tmp_path):
    # Same frozen tasks; the tool hides shared state behind a read-only declaration.
    result = run_session(scheduling(tmp_path, racy=True), tmp_path / "out")
    assert any(b["status"] == "proposed" for b in result["bindings"])
    assert result["verdict"] in {"no_improvement", "rejected"}
    assert result["recommendation"] == []
    search = json.loads((tmp_path / "out/search.json").read_text(encoding="utf-8"))
    candidates = [row for row in search["attempts"] if row["interventions"]]
    assert candidates
    for row in candidates:
        assert row["status"] == "ok"
        assert row["metrics"]["runtime_ms"] == 40
        assert row["metrics"]["quality"] == 0


def test_retry_limits_are_shadow_proposals_replayed_but_never_searched(tmp_path):
    result = run_session(retrying(tmp_path), tmp_path / "out")
    assert result["verdict"] == "no_candidates" and result["candidates"] == {}
    binding = next(b for b in result["bindings"] if b.get("pass") == "retry.shadow_limits")
    assert binding["status"] == "shadow" and binding["candidate"] == "s1"
    shadow = result["shadow_proposals"]["s1"]
    assert shadow["evidence"]["limits"]["max_retries_per_step"] == 2
    assert '"mode": "shadow"' in shadow["diff"]
    assert [r["stopped"] for r in shadow["replay"]] == [False, False, False]
    assert shadow["would_stop_a_completed_run"] is False
    assert "host's decision" in shadow["enforcement"]
    assert Session.open(tmp_path / "out").verify()["state"] == "reported"
    path = tmp_path / "out/shadow/s1.json"
    path.write_text(
        path.read_text(encoding="utf-8").replace('"shadow"', '"enforce"'), encoding="utf-8"
    )
    with pytest.raises(SessionError, match="changed"):
        Session.open(tmp_path / "out")
