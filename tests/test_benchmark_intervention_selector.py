import json

from agentloop.experiment_types import fingerprint
from scripts import benchmark_intervention_selector as benchmark
from scripts import benchmark_offline_policy as retrieval


def test_selector_benchmark_freezes_disjoint_tasks_and_matches_trial_budgets(tmp_path):
    directory = tmp_path / "selector"
    report = benchmark.run_benchmark(directory, repetitions=2)

    def read(name):
        return json.loads((directory / name).read_bytes())

    plan = read("plan.json")
    selection = read("selection.json")
    calibration = read("calibration.json")
    assert plan["fit_workload"].keys().isdisjoint(plan["evaluation_workload"])
    assert report["plan_sha256"] == fingerprint(plan)
    assert report["selection_sha256"] == fingerprint(selection)
    assert calibration["estimates"]["unranked"]["quality_failures"] == 5
    for name, row in report["comparison"].items():
        assert row["attempt_budget"] == 1
        assert row["trials_dispatched"] + row["abstained_trials"] == row["attempt_budget"]
        assert row["selected"] != "unranked"
        assert selection[name]["remaining_attempts"] == row["attempt_budget"]
        assert row["quality_failures"] == 0
    static = report["comparison"]["static"]
    assert static["selected"] == "sort"
    assert static["verified_improvement_rate"] == 0
    assert static["attempts_to_first_verified"] is None


def test_calibrated_trial_abstains_when_measured_gains_are_zero(monkeypatch, tmp_path):
    def measure(action, case):
        correct = action != "unranked"
        return {
            "status": "ok",
            "metrics": {"runtime_ms": 10.0, "quality": float(correct)},
            "checks": {"independent_ranking": correct},
        }

    monkeypatch.setattr(retrieval, "_measure", measure)
    report = benchmark.run_benchmark(tmp_path / "zero-gain", repetitions=2)
    row = report["comparison"]["calibrated_net_value"]
    assert row["selection_reason"] == "no_supported_gain"
    assert row["trials_dispatched"] == 0
    assert row["abstained_trials"] == 1
    assert row["acceptance"] is None
