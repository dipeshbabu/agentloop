import json
from collections import Counter

from agentloop.experiment_types import fingerprint
from scripts.benchmark_offline_policy import run_benchmark


def test_prospective_policies_share_budget_and_keep_quality_and_overlap_separate(tmp_path):
    directory = tmp_path / "benchmark"
    report = run_benchmark(directory, repetitions=2)
    plan = json.loads((directory / "prospective-plan.json").read_bytes())
    attempts = json.loads((directory / "attempts.json").read_bytes())

    assert report["plan_sha256"] == fingerprint(plan)
    assert report["attempts_sha256"] == fingerprint(attempts)
    assert len(attempts) == report["attempts_per_policy"] == plan["budget_attempts_per_policy"]
    assert Counter(name for row in attempts for name in row["order"]) == {
        "incumbent": 24,
        "candidate": 24,
        "wrong_answer": 24,
    }
    assert all(row["incumbent"]["checks"]["independent_ranking"] for row in attempts)
    assert all(row["candidate"]["checks"]["independent_ranking"] for row in attempts)
    assert all(not row["wrong_answer"]["checks"]["independent_ranking"] for row in attempts)
    assert report["prospective"]["wrong_answer"]["verdict"] == "rejected"

    logged = report["incumbent_log_evaluation"]
    assert logged["status"] == "unsupported"
    assert logged["estimate"] is None
    assert set(logged["unsupported_cases"].values()) == {"no_overlap"}
    assert len(logged["unsupported_cases"]) == 12
    assert all(not row["promotion_evidence"] for row in report["fixture_replay"].values())
    assert report["observed_cost_usd"] is None
