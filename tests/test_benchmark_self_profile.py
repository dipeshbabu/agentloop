"""Exercise the self-profile evidence contract without wall-time thresholds."""

from __future__ import annotations

import hashlib
import json

import pytest

from scripts import benchmark_self_profile as profile


@pytest.fixture
def pinned_source(monkeypatch):
    monkeypatch.setattr(
        profile, "_verify_source", lambda revision: {"agentloop/entrypoint.py": "0" * 64}
    )
    return "0" * 40


def test_profiles_paired_modes_and_retains_frozen_fixtures(tmp_path, pinned_source):
    out = tmp_path / "self-profile"
    report = profile.run(
        out, source_revision=pinned_source, sizes=(8, 9), repetitions=2, memory=True
    )
    manifest = json.loads((out / "protocol.json").read_bytes())
    assert manifest["source_revision"] == pinned_source
    assert manifest["contract"]["min_tasks"] == 4
    proposal = (out / "proposal.diff").read_bytes()
    assert hashlib.sha256(proposal).hexdigest() == manifest["proposal_sha256"]
    assert b"build_diagnosis(trace, sort_by=sort_by, report=report)" in proposal
    assert manifest["cost_usd"] is None
    assert len(report["attempts"]) == len(manifest["planned_attempts"]) == 8
    for fixture in manifest["fixtures"]:
        data = (out / fixture["trace"]).read_bytes()
        assert hashlib.sha256(data).hexdigest() == fixture["sha256"]
    for first, second in zip(report["attempts"][::2], report["attempts"][1::2], strict=True):
        assert first["case"] == second["case"]
        assert first["order"] == second["order"][::-1]
        for row in (first, second):
            for arm in row["measurements"].values():
                assert all(arm["checks"].values())
                assert arm["metrics"]["quality"] == 1
                assert arm["status"] == "ok"
            trace = json.loads((out / row["measurements"]["instrumented"]["profile"]).read_bytes())
            assert {event["name"] for event in trace["events"]} >= {
                "ingest_trace",
                "build_execution_ir",
                "timing_sensitivity",
                "render_html",
            }
    assert report["control_qualified"]
    assert report["profile_overhead_ms"]["count"] == 8
    assert len(report["memory_attempts"]) == 4
    assert (
        report["memory_attempts"][0]["measurements"]["reuse_report"]["metrics"]["peak_traced_bytes"]
        > 0
    )
    with pytest.raises(FileExistsError):
        profile.run(out, source_revision=pinned_source, sizes=(8, 9), repetitions=2)


def test_keeps_failed_attempts_and_rejects_mismatched_reports(tmp_path, pinned_source, monkeypatch):
    pipeline = profile._pipeline

    def altered(source, mode):
        if mode == "instrumented":
            raise RuntimeError("owned profile failure")
        packet, html = pipeline(source, mode)
        if mode == "reuse_report":
            packet["analysis"]["report"]["analysis_complete"] = 1
            html += "changed"
        return packet, html

    monkeypatch.setattr(profile, "_pipeline", altered)
    out = tmp_path / "failure"
    report = profile.run(out, source_revision=pinned_source, sizes=(8, 9), repetitions=2)
    candidate = report["attempts"][0]["measurements"]["reuse_report"]
    assert candidate["checks"]["analysis"] is False
    assert candidate["checks"]["html"] is False
    failed = report["attempts"][0]["measurements"]["instrumented"]
    assert failed["status"] == "failed" and failed["error_type"] == "RuntimeError"
    assert (out / failed["profile"]).is_file()
    assert report["profile_overhead_ms"]["missing_count"] == 8
    assert not report["verified"]
    assert report["decisions"]["reuse_report"]["verdict"] == "rejected"


def test_profiles_exact_recorded_bytes(tmp_path, pinned_source):
    paths = [tmp_path / f"case-{size}.json" for size in (8, 9)]
    for size, path in zip((8, 9), paths, strict=True):
        trace = profile._trace_fixture("serial", size)
        path.write_bytes(json.dumps(trace.to_dict(), indent=2).encode("utf-8"))

    out = tmp_path / "recorded-profile"
    report = profile.run(out, source_revision=pinned_source, traces=paths, repetitions=2)
    protocol = json.loads((out / "protocol.json").read_bytes())
    assert report["input_kind"] == protocol["input_kind"] == "recorded"
    assert protocol["contract"]["min_tasks"] == 2
    assert len(report["attempts"]) == 4
    for fixture, original in zip(protocol["fixtures"], paths, strict=True):
        assert (out / fixture["trace"]).read_bytes() == original.read_bytes()
    for row in report["attempts"]:
        assert all(arm["metrics"]["quality"] == 1 for arm in row["measurements"].values())
        capture = json.loads((out / row["measurements"]["instrumented"]["profile"]).read_bytes())
        assert capture["metadata"]["synthetic"] is False
    with pytest.raises(ValueError, match="distinct contents"):
        list(profile._fixture_inputs((), [paths[0], paths[0]]))


def test_revision_worker_profiles_real_storage_and_search_bookkeeping(tmp_path):
    trace_path = tmp_path / "trace.json"
    trace = profile._trace_fixture("serial", 8)
    trace_path.write_text(json.dumps(trace.to_dict()), encoding="utf-8")
    result = profile._revision_attempt(
        tmp_path,
        "attempt.json",
        profile._ROOT,
        trace_path,
        worker=profile._ROOT / "scripts" / "self_profile_revision_worker.py",
        instrumented=True,
        memory=True,
    )
    assert result["status"] == "ok"
    assert all(result["contract"].values())
    assert result["metrics"]["peak_python_allocations_bytes"] > 0
    stages = {event["name"] for event in result["profile"]["events"]}
    assert {"store_trace", "read_trace", "search_bookkeeping", "analyze_trace"} <= stages
    assert json.loads((tmp_path / "attempt.json").read_bytes())["hashes"] == result["hashes"]


@pytest.mark.parametrize(
    "wrong_output,same_revision", [(False, False), (True, False), (False, True)]
)
def test_revision_comparison_requires_equivalent_output_and_a_qualified_noop(
    tmp_path, monkeypatch, wrong_output, same_revision
):
    candidate_checkout = tmp_path / "candidate"
    seen = []

    def fake_attempt(root, relative, checkout, source, *, worker, instrumented=False, memory=False):
        seen.append(relative)
        candidate = checkout == candidate_checkout
        return {
            "status": "ok",
            "metrics": {"elapsed_ms": 5 if candidate else 11 if instrumented else 10},
            "hashes": {"analysis": "wrong" if wrong_output and candidate else "same"},
            "contract": {"complete_analysis": True},
        }

    monkeypatch.setattr(profile, "_revision_attempt", fake_attempt)
    monkeypatch.setattr(
        profile, "_verify_revision_checkout", lambda path, commit: {"runtime": commit}
    )
    report = profile.run_revision_comparison(
        tmp_path / "comparison",
        source_revision="a" * 40,
        candidate_checkout=candidate_checkout,
        candidate_revision=("a" if same_revision else "b") * 40,
        sizes=(8, 9),
        repetitions=2,
    )
    assert all(name.startswith("references/") for name in seen[:4])
    assert len(report["pairs"]) == 8
    assert report["decisions"]["noop"]["verdict"] == "rejected"
    assert report["decisions"]["candidate"]["verdict"] == (
        "rejected" if wrong_output else "accepted"
    )
    assert report["verified"] is (not wrong_output and not same_revision)
    assert report["instrumentation_overhead_ms"]["mean"] == 1
