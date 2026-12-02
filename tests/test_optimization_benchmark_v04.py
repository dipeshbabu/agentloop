"""The December 2026 benchmark's analysis on synthetic evidence (issue #442).

The benchmark itself needs local models and public datasets; these tests check
the parts that decide what is reported: labels, comparisons, controls and how
a recommendation becomes a configuration.
"""

from __future__ import annotations

import pytest

from examples.optimization_benchmark_v04 import report, run


def attempt(quality, runtime):
    return {"status": "ok", "quality": quality, "runtime_ms": runtime}


def runs(tasks, quality, runtime, jitter=0.0):
    return {t: [attempt(quality(t), runtime * (1 + jitter)), attempt(quality(t), runtime * (1 - jitter))]
            for t in tasks}  # fmt: skip


TASKS = [f"t{i}" for i in range(8)]


def test_a_paired_comparison_counts_worse_tasks_and_bounds_the_saving():
    base = report._per_task(runs(TASKS, lambda t: 1.0, 1000))
    faster = report._per_task(runs(TASKS, lambda t: 1.0, 600))
    wrong = report._per_task(runs(TASKS, lambda t: 0.0 if t == "t3" else 1.0, 600))
    good = report.compare(base, faster)
    assert good["tasks_worse"] == 0 and good["mean_saving_pct"] == 40.0
    assert good["saving_interval_pct"] == [40.0, 40.0]
    assert report.compare(base, wrong)["tasks_worse"] == 1


def test_an_identical_configuration_is_never_accepted_as_an_improvement():
    noisy = {t: [attempt(1.0, 1000), attempt(1.0, 1000 * (0.7 if i % 2 else 1.3))]
             for i, t in enumerate(TASKS)}  # fmt: skip
    control = report._aa_control(noisy)
    assert control["accepted_a_no_op"] is False
    assert control["quality_identical"] is True
    assert control["max_abs_difference_pct"] == 30.0


def test_a_verified_recommendation_becomes_its_configuration():
    diff = ('--- a/agent.json\n+++ b/agent.json\n@@ -1,4 +1,4 @@\n   "extraction": {\n'
            '-    "check": true,\n+    "check": false,\n')  # fmt: skip
    review = {"verified_improvement": True, "recommendation": ["c1"],
              "candidates": {"c1": {"diff": diff}}}  # fmt: skip
    applied = run._apply("extraction", review, None)
    assert applied == {**run.DEFAULTS["extraction"], "check": False}
    assert (
        run._apply("extraction", {**review, "verified_improvement": False}, None)
        == run.DEFAULTS["extraction"]
    )


def test_the_frozen_design_is_consistent():
    for workload in run.WORKLOADS:
        for ablation, change in run.ABLATIONS[workload].items():
            assert set(change) <= set(run.DEFAULTS[workload])
            assert (workload, ablation) in run.STEP_RULES
    for mapping in run.HEURISTIC_MAPPING.values():
        for workload, change in mapping.items():
            if workload != "*":
                assert set(change) <= set(run.DEFAULTS[workload])
    from agentloop.transformations import default_registry

    registry = {c["id"] for c in default_registry().contracts()}
    for passes in run.PASSES.values():
        assert set(passes) <= registry
    assert run.ACCEPTANCE["max_quality_drop"] == 0.0  # no task may get worse


def test_tasks_never_reuse_the_november_benchmark(tmp_path):
    sources = pytest.importorskip("os").environ.get("AGENTLOOP_BENCHMARK_SOURCES")
    if not sources:
        pytest.skip("set AGENTLOOP_BENCHMARK_SOURCES to the public dataset files")
    from pathlib import Path

    tasks = run.build_tasks(Path(sources))
    prior = run._prior_ids()
    ids = [task["id"] for items in tasks.values() for task in items]
    assert not set(ids) & prior
    assert len(ids) == len(set(ids))


def test_the_published_results_recompute_from_the_saved_evidence(tmp_path):
    import json
    import shutil
    import zipfile
    from pathlib import Path

    evidence = Path(__file__).resolve().parents[1] / "research/optimization-benchmark-2026-12"
    with zipfile.ZipFile(evidence / "traces-evaluation.zip") as archive:
        archive.extractall(tmp_path)
    shutil.copytree(evidence / "evaluation", tmp_path / "evaluation", dirs_exist_ok=True)
    shutil.copy(evidence / "protocol.json", tmp_path / "protocol.json")
    recomputed = report.report(tmp_path)
    published = json.loads((evidence / "results.json").read_text(encoding="utf-8"))
    assert json.loads(json.dumps(recomputed)) == published
    assert published["verified_new_optimizations"] == []  # reported, not forced
    for workload in published["workloads"].values():
        assert not workload["negative_controls"]["identical_configuration"]["accepted_a_no_op"]
