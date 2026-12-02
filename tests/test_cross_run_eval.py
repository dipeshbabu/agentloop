"""The cross-run evaluation's frozen design and published results (issue #443)."""

from __future__ import annotations

import json
import os
import shutil
import zipfile
from pathlib import Path

import pytest

from agentloop.cross_run import DEFAULTS, ROLES
from examples.cross_run_eval import run
from examples.optimization_benchmark_v04 import run as v04

EVIDENCE = Path(__file__).resolve().parents[1] / "research/cross-run-2026-12"


def test_the_frozen_design_is_consistent():
    for (workload, ablation), (role, rule) in run.STEPS.items():
        assert workload in run.WORKLOADS and ablation in v04.ABLATIONS[workload]
        assert role in run.ROLES[workload].values() and role in ROLES
        assert rule in {"unchanged_output", "repeated_result"}
    for workload in run.WORKLOADS:
        assert {a for w, a in run.STEPS if w == workload} == set(v04.ABLATIONS[workload])
    assert not set(run.SIZES) - {"discovery", "confirmation"}


def test_tasks_never_reuse_either_earlier_benchmark():
    sources = os.environ.get("AGENTLOOP_BENCHMARK_SOURCES")
    if not sources:
        pytest.skip("set AGENTLOOP_BENCHMARK_SOURCES to the public dataset files")
    tasks = run.build_tasks(Path(sources))
    ids = [task["id"] for items in tasks.values() for task in items]
    assert not set(ids) & run._used() and len(ids) == len(set(ids))
    for items in tasks.values():
        assert {t["features"]["size"] for t in items} == {"short", "long"}


def test_the_published_results_recompute_from_the_saved_evidence(tmp_path):
    if not (EVIDENCE / "results.json").exists():
        pytest.skip("no published evidence")
    with zipfile.ZipFile(EVIDENCE / "traces.zip") as archive:
        archive.extractall(tmp_path)
    shutil.copytree(EVIDENCE / "evaluation", tmp_path / "evaluation", dirs_exist_ok=True)
    for name in ("protocol.json", "features.json"):
        shutil.copy(EVIDENCE / name, tmp_path / name)
    recomputed = json.loads(json.dumps(run.report(tmp_path)))
    published = json.loads((EVIDENCE / "results.json").read_text(encoding="utf-8"))
    for value in (recomputed, published):
        value.pop("overhead")
        value.pop("cross_run_sha256")
    assert recomputed == published
    protocol = json.loads((EVIDENCE / "protocol.json").read_text(encoding="utf-8"))
    assert protocol["cross_run_defaults"] == DEFAULTS  # thresholds unchanged since freezing
    for step in published["steps"]:
        assert step["label"] in {"removable", "needed", "no_gain"}
