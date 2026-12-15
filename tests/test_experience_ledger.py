import json
import threading
from copy import deepcopy
from dataclasses import replace

import pytest

from agentloop.acceptance import AcceptanceContract
from agentloop.experience_ledger import (
    MAX_RECORDS,
    ExperienceError,
    ExperienceScope,
    build_snapshot,
    export_snapshot,
    from_search_report,
    from_stored_intervention,
    import_snapshot,
    read_snapshot,
    source_digest,
)
from agentloop.optimization_search import (
    Intervention,
    Objective,
    SearchBudget,
    SearchSpec,
    run_search,
)


def scopes():
    context = ExperienceScope("p1", "repo_assistant", "t", "tuning", "synthetic")
    held = replace(context, task_group_id="h", split="held_out")
    decision = replace(held, task_group_id="decision")
    return {"t/private-prompt": context, "h1": held, "h2": held}, decision


def run(*, mode="accepted", quality=1.0):
    stop = threading.Event()
    spec = SearchSpec(
        interventions=[Intervention("reuse"), Intervention("second/candidate")],
        tuning_cases=["t/private-prompt"],
        held_out_cases=["h1", "h2"],
        objectives=[Objective("runtime_ms", "min")],
        budget=SearchBudget(max_attempts=2 if mode == "budget" else 30),
        acceptance=AcceptanceContract(10, min_quality=1.0, min_tasks=2, repetitions=2),
    )

    def evaluate(combo, case):
        if mode == "cancelled" and combo:
            stop.set()
        if mode == "failed" and combo:
            raise RuntimeError("private tool error")
        gain = 50 if "reuse" in combo and mode != "no_op" else 0
        return {
            "runtime_ms": 100 - gain,
            "quality": 0.5 if mode == "rejected" and combo and case.startswith("h") else quality,
            "cost_usd": 0.125 if mode == "reported_price" else None,
            "receipt": {"prompt": "private instructions"},
        }

    return run_search(spec, evaluate, cancel=stop)


def project(report, *, assigned=None):
    cases, decision = scopes() if assigned is None else assigned
    return from_search_report(
        report, expected_sha256=source_digest(report), cases=cases, decision_scope=decision
    )


def test_verified_acceptance_retains_linked_measured_effect_and_unknown_cost(tmp_path):
    report = run()
    assert report["decision"]["status"] == "recommend_for_review"
    records = project(report)
    decision = records[-1]
    assert decision["outcome"] == {
        "status": "accepted",
        "gates_passed": True,
        "quality_passed": True,
        "effect_passed": True,
        "gain_metric": "runtime_ms",
        "interval_pct": [50, 50],
    }
    assert decision["measurements"]["gain_pct"] == 50
    assert all(item["measurements"]["observed_cost_usd"] is None for item in records)
    assert all(item["selection"]["propensity"] is None for item in records)
    assert decision["source"]["sha256"] == source_digest(report)
    assert decision["source"]["receipt_id"] == report["report_sha256"]
    assert "t/private-prompt" not in json.dumps(records)
    assert "private instructions" not in json.dumps(records)
    snapshot = build_snapshot("p1", records)
    assert build_snapshot("p1", [*reversed(records), records[0]]) == snapshot
    target = export_snapshot(tmp_path, snapshot, project_id="p1")
    assert target.parent.name == "p1"
    assert export_snapshot(tmp_path, snapshot, project_id="p1") == target
    assert read_snapshot(tmp_path, snapshot["snapshot_sha256"], project_id="p1") == snapshot
    assert import_snapshot(json.loads(target.read_bytes()), project_id="p1") == snapshot


@pytest.mark.parametrize(
    ("mode", "decision", "attempt"),
    [
        ("rejected", "rejected", "observed"),
        ("no_op", "no_op", "observed"),
        ("failed", "no_op", "failed"),
        ("cancelled", "cancelled", "cancelled"),
        ("budget", "incomplete", "skipped"),
    ],
)
def test_retains_unsuccessful_and_untried_outcomes(mode, decision, attempt):
    report = run(mode=mode)
    records = project(report)
    assert records[-1]["outcome"]["status"] == decision
    assert attempt in {row["outcome"]["status"] for row in records[:-1]}
    for row in records:
        if row["outcome"]["status"] == "skipped":
            assert all(value is None for value in row["measurements"].values())
            assert row["selection"]["selected"] == []
    assert "private tool error" not in json.dumps(records)


def test_full_source_digest_validation_covers_effort_omitted_by_native_digest():
    report = run()
    known = source_digest(report)
    report["attempts"][0]["evaluation_s"] = 999
    cases, decision = scopes()
    with pytest.raises(ExperienceError, match="complete digest"):
        from_search_report(report, expected_sha256=known, cases=cases, decision_scope=decision)


def test_search_reported_prices_do_not_become_observed_billing():
    records = project(run(mode="reported_price"))
    attempts = [row for row in records if row["selection"]["phase"] != "decision"]
    assert attempts
    assert all(row["measurements"]["reported_cost_usd"] == 0.125 for row in attempts)
    assert all(row["measurements"]["observed_cost_usd"] is None for row in attempts)


@pytest.mark.parametrize("quality", [-3.5, 4.0])
def test_search_keeps_quality_on_the_original_scorer_scale(quality):
    records = project(run(quality=quality))
    observed = [row for row in records if row["outcome"]["status"] == "observed"]
    assert observed
    assert all(row["measurements"]["quality"] == quality for row in observed)


def test_scope_conflicts_and_leakage_are_rejected(tmp_path):
    report = run()
    cases, decision = scopes()
    cases["h1"] = replace(cases["h1"], task_group_id=cases["t/private-prompt"].task_group_id)
    with pytest.raises(ExperienceError, match="multiple declared splits"):
        project(report, assigned=(cases, decision))
    cases["h1"] = replace(cases["h1"], project_id="p2")
    with pytest.raises(ExperienceError, match="scope disagrees"):
        project(report, assigned=(cases, decision))
    records = project(report)
    with pytest.raises(ExperienceError, match="outside the requested project"):
        build_snapshot("p2", records)
    snapshot = build_snapshot("p1", records)
    with pytest.raises(ExperienceError, match="unexpected project"):
        export_snapshot(tmp_path, snapshot, project_id="p2")


def test_snapshot_tampering_schema_and_invalid_values_are_rejected(tmp_path):
    records = project(run())
    snapshot = build_snapshot("p1", records)
    path = export_snapshot(tmp_path, snapshot, project_id="p1")
    corrupted = deepcopy(snapshot)
    corrupted["records"][0]["measurements"]["runtime_ms"] = 4
    path.write_text(json.dumps(corrupted), encoding="utf-8")
    with pytest.raises(ExperienceError, match="digest"):
        read_snapshot(tmp_path, snapshot["snapshot_sha256"], project_id="p1")
    with pytest.raises(ExperienceError, match="conflicting content"):
        build_snapshot(
            "p1",
            [
                records[0],
                {
                    **records[0],
                    "measurements": {
                        **records[0]["measurements"],
                        "runtime_ms": 6,
                    },
                },
            ],
        )
    with pytest.raises(ExperienceError, match="record schema"):
        build_snapshot("p1", [{**records[0], "schema": "future"}])
    with pytest.raises(ExperienceError, match="invalid value"):
        build_snapshot(
            "p1",
            [
                {
                    **records[0],
                    "measurements": {
                        **records[0]["measurements"],
                        "quality": float("nan"),
                    },
                }
            ],
        )


@pytest.mark.parametrize("field", ["source digest", "application", "evidence kind"])
def test_snapshot_requires_one_provenance_binding_per_native_receipt(field):
    first, second, *_ = project(run())
    assert first["source"]["receipt_id"] == second["source"]["receipt_id"]
    assert first["experience_id"] != second["experience_id"]
    if field == "source digest":
        second["source"]["sha256"] = "0" * 64
    elif field == "application":
        second["scope"]["application_id"] = "different-app"
    else:
        second["scope"]["evidence_kind"] = "developer_controlled"
    with pytest.raises(ExperienceError, match="conflicting provenance"):
        build_snapshot("p1", [first, second])


@pytest.mark.parametrize(
    "split,quality", [("tuning", True), ("held_out", False), ("held_out", None)]
)
def test_snapshot_acceptance_requires_held_out_quality_evidence(split, quality):
    decision = project(run())[-1]
    assert decision["outcome"]["status"] == "accepted"
    decision["scope"]["split"] = split
    decision["outcome"]["quality_passed"] = quality
    with pytest.raises(ExperienceError, match="verified held-out decision"):
        build_snapshot("p1", [decision])


@pytest.mark.parametrize("interval", [[0, 50], [-5, 50]])
def test_snapshot_acceptance_requires_a_positive_effect_bound(interval):
    decision = project(run())[-1]
    decision["outcome"]["interval_pct"] = interval
    with pytest.raises(ExperienceError, match="verified held-out decision"):
        build_snapshot("p1", [decision])


def test_equal_source_records_do_not_share_mutable_fields():
    first, second, *_ = project(run())
    assert first["selection"]["eligible"] == second["selection"]["eligible"]
    first["selection"]["eligible"].clear()
    first["versions"]["source"] = "other-revision"
    assert second["selection"]["eligible"]
    assert second["versions"]["source"] is None


def test_read_snapshot_rejects_duplicate_fields_before_digest_validation(tmp_path):
    snapshot = build_snapshot("p1", project(run()))
    path = export_snapshot(tmp_path, snapshot, project_id="p1")
    original = json.dumps(snapshot)
    path.write_text('{"project_id":"different-project",' + original[1:], encoding="utf-8")
    with pytest.raises(ExperienceError, match="duplicate"):
        read_snapshot(tmp_path, snapshot["snapshot_sha256"], project_id="p1")


def test_legacy_adapter_preserves_project_and_estimate_provenance(tmp_path):
    import copy

    from agentloop.entrypoint import _quickstart_trace
    from agentloop.findings import build_diagnosis
    from agentloop.interventions import build_intervention
    from agentloop.store import SQLiteTraceStore

    baseline = _quickstart_trace()
    candidate = copy.deepcopy(baseline)
    candidate.run_id = "candidate-run"
    for event in candidate.events:
        event.run_id = candidate.run_id
    diagnosis = build_diagnosis(baseline)
    record = build_intervention(
        baseline,
        candidate,
        target_finding_ids=[diagnosis["findings"][0]["finding_id"]],
        intervention_type="test",
        diagnosis=diagnosis,
    )
    db = SQLiteTraceStore(str(tmp_path / "traces.db"))
    db.save_trace(baseline, project_id="p1")
    db.save_trace(candidate, project_id="p1")
    db.save_diagnosis(diagnosis, project_id="p1")
    db.save_intervention(record, project_id="p1")
    scope, _ = scopes()
    row = from_stored_intervention(db, record.intervention_id, scope["t/private-prompt"])
    assert row["source"]["sha256"] == source_digest(record.to_dict())
    assert row["outcome"]["status"] == "observed"
    assert row["measurements"]["observed_cost_usd"] is None
    assert row["measurements"]["estimated_cost_usd"] is not None
    with pytest.raises(ExperienceError, match="requested project"):
        from_stored_intervention(
            db, record.intervention_id, replace(scope["t/private-prompt"], project_id="p2")
        )


def test_snapshot_storage_at_declared_volume(tmp_path):
    tuning = [f"case-{index}" for index in range(MAX_RECORDS // 2 - 1)]
    spec = SearchSpec(
        interventions=[Intervention("same")],
        tuning_cases=tuning,
        held_out_cases=["held"],
        objectives=[Objective("runtime_ms", "min")],
        budget=SearchBudget(max_attempts=MAX_RECORDS - 1),
    )
    native = run_search(
        spec, lambda action, _case: {"quality": 1.0, "runtime_ms": 50 if action else 100}
    )
    scope = ExperienceScope("p1", "app1", "group_t", "tuning", "synthetic")
    held = replace(scope, task_group_id="group_h", split="held_out")
    cases = dict.fromkeys(tuning, scope) | {"held": held}
    records = from_search_report(
        native, expected_sha256=source_digest(native), cases=cases, decision_scope=held
    )
    assert len(records) == MAX_RECORDS
    assert records[-1]["outcome"]["status"] == "incomplete"
    manifest = build_snapshot("p1", records)
    path = export_snapshot(tmp_path, manifest, project_id="p1")
    assert path.stat().st_size < 16 * 1024 * 1024
    assert read_snapshot(tmp_path, path.stem, project_id="p1") == manifest
    with pytest.raises(ExperienceError, match="record limit"):
        build_snapshot("p1", [*records, records[0]])
