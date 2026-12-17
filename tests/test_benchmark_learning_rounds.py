import json

from agentloop.experiment_types import fingerprint
from scripts import benchmark_learning_rounds as benchmark


def test_chronological_benchmark_retains_the_drift_failure_and_fresh_learning(
    monkeypatch, tmp_path
):
    def measure(action, task):
        correct = action != "unranked" and not (action == "fast_partial" and task["count"] > 4)
        duration = {"sort": 100, "heap": 40, "fast_partial": 30, "unranked": 1}[action]
        return {
            "status": "ok",
            "metrics": {"runtime_ms": duration, "quality": float(correct)},
            "checks": {"independent_ranking": correct},
        }

    monkeypatch.setattr(benchmark, "_execute", measure)
    directory = tmp_path / "chronological"
    report = benchmark.run_benchmark(directory, repetitions=2)
    plan = json.loads((directory / "plan.json").read_bytes())
    assert report["plan_sha256"] == fingerprint(plan)
    early, shift, later = report["rounds"]
    assert [row["round"] for row in report["rounds"]] == ["early", "shift", "later"]
    assert early["outcomes"]["adaptive"]["action"] == "fast_partial"
    assert early["outcomes"]["adaptive"]["verified"]
    assert shift["outcomes"]["adaptive"]["action"] == "fast_partial"
    assert shift["outcomes"]["adaptive"]["acceptance"]["verdict"] == "rejected"
    assert later["outcomes"]["adaptive"]["action"] == "heap"
    assert later["outcomes"]["adaptive"]["verified"]
    assert not later["outcomes"]["static"]["verified"]
    assert report["cost_usd"] is None
    holdout = set()
    for row in report["rounds"]:
        assert not row["outcomes"]["noop"]["verified"]
        assert row["outcomes"]["harmful"]["quality_failures"] == 8
        assert all(arm["measured_attempts"] == 8 for arm in row["outcomes"].values())
        cases = set(plan["evaluation"][row["round"]])
        assert not cases.intersection(holdout)
        holdout.update(cases)
        assert (directory / "rounds-evidence" / row["round"] / "attempts.json").exists()
