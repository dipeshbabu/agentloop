"""The second fresh benchmark's design: what differs from December 2026, and nothing else."""

from __future__ import annotations

import json
import os
from pathlib import Path

import pytest

from examples.optimization_benchmark_v04 import run as v04
from examples.optimization_benchmark_v04_second import run as second

ROOT = Path(__file__).resolve().parents[1]
EVIDENCE = ROOT / "research/optimization-benchmark-2026-12b"


CHANGED = ("SEED", "BUDGET", "ACCEPTANCE", "HERE", "_prior_ids", "write_new")


@pytest.fixture
def configured(monkeypatch):
    # configure() edits December's harness module; restore every setting afterwards.
    december = {name: getattr(v04, name) for name in CHANGED}
    for name, value in december.items():
        monkeypatch.setattr(v04, name, value)
    second.configure()
    v04.december = december  # type: ignore[attr-defined]
    yield v04
    del v04.december


def test_only_the_declared_settings_differ(configured):
    december = configured.december
    assert configured.SEED == second.SEED != december["SEED"]
    without_seed = {k: v for k, v in configured.ACCEPTANCE.items() if k != "seed"}
    assert without_seed == {k: v for k, v in december["ACCEPTANCE"].items() if k != "seed"}
    assert configured.ACCEPTANCE["seed"] == second.SEED
    assert configured.HERE == second.HERE
    for name in ("DEFAULTS", "ABLATIONS", "STEP_RULES", "PASSES", "HARMFUL", "SIZES"):
        assert getattr(configured, name) is getattr(v04, name)  # shared, not redefined
    tuning, held = configured.SIZES["tuning"], configured.SIZES["held_out"]
    least = tuning + 2 * held * configured.REPETITIONS
    assert configured.BUDGET["max_attempts"] >= least  # December's 40 didn't cover 68


def test_the_budget_covers_what_the_plan_needs():
    least = v04.SIZES["tuning"] + 2 * v04.SIZES["held_out"] * v04.REPETITIONS
    assert least == 68 and second.BUDGET["max_attempts"] >= least
    assert v04.BUDGET["max_attempts"] == 40  # December's setting is unchanged


def test_every_earlier_task_is_excluded():
    spent = second.spent_tasks()
    for path in second.SPENT:
        for family in json.loads(path.read_text(encoding="utf-8"))["splits"].values():
            for split in family.values():
                assert set(split) <= spent
    assert len(spent) >= 300


def test_the_agents_differ_only_in_reporting_token_usage():
    for name in ("agent.py", "runner.py"):
        old = (v04.HERE / "agent_repo" / name).read_text(encoding="utf-8").splitlines()
        new = (second.HERE / "agent_repo" / name).read_text(encoding="utf-8").splitlines()
        assert old == new, name
    old = (v04.HERE / "scorers.py").read_text(encoding="utf-8").splitlines()
    assert old == (second.HERE / "scorers.py").read_text(encoding="utf-8").splitlines()
    model = (second.HERE / "agent_repo" / "bench_model.py").read_text(encoding="utf-8")
    assert "record_model_usage(" in model


def test_tasks_never_reuse_earlier_benchmarks(configured):
    sources = os.environ.get("AGENTLOOP_BENCHMARK_SOURCES")
    if not sources:
        pytest.skip("set AGENTLOOP_BENCHMARK_SOURCES to the public dataset files")
    tasks = configured.build_tasks(Path(sources))
    ids = [task["id"] for items in tasks.values() for task in items]
    assert not set(ids) & second.spent_tasks() and len(ids) == len(set(ids))


def test_the_published_results_recompute_from_the_saved_evidence(tmp_path, configured, monkeypatch):
    if not (EVIDENCE / "results.json").exists():
        pytest.skip("no published evidence")
    import shutil
    import zipfile

    from examples.optimization_benchmark_v04 import report

    # report.py binds these when first imported, which may be before configure() ran.
    monkeypatch.setattr(report, "SEED", configured.SEED)
    monkeypatch.setattr(report, "ACCEPTANCE", configured.ACCEPTANCE)

    for archive in sorted(EVIDENCE.glob("traces-*.zip")):
        with zipfile.ZipFile(archive) as opened:
            opened.extractall(tmp_path)
    shutil.copytree(EVIDENCE / "evaluation", tmp_path / "evaluation", dirs_exist_ok=True)
    shutil.copy(EVIDENCE / "protocol.json", tmp_path / "protocol.json")
    recomputed = json.loads(json.dumps(report.report(tmp_path)))
    published = json.loads((EVIDENCE / "results.json").read_text(encoding="utf-8"))
    assert recomputed == published
