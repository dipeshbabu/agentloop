from pathlib import Path

import pytest

from agentloop.experiment_types import fingerprint
from scripts.benchmark_cross_domain import _trace_sample
from scripts.cross_domain_workloads import FAMILIES, PARTITIONS, cases, dispatch, inputs, tool_graph


def test_frozen_workload_partitions_are_distinct_and_bounded():
    rows = cases()
    assert len(rows) == len(FAMILIES) * sum(PARTITIONS.values())
    assert len({row.name for row in rows}) == len(rows)
    for family in FAMILIES:
        grouped = [row for row in rows if row.family == family]
        assert len({fingerprint(row.payload) for row in grouped}) == len(grouped)
        assert {partition: sum(row.partition == partition for row in grouped)
                for partition in PARTITIONS} == PARTITIONS  # fmt: skip
    repository = [row for row in rows if row.family == "repository"]
    tuning = {
        symbol
        for row in repository
        if row.partition != "held_out"
        for symbol in row.payload["queries"]
    }
    held = {
        symbol
        for row in repository
        if row.partition == "held_out"
        for symbol in row.payload["queries"]
    }
    assert tuning.isdisjoint(held)


@pytest.mark.parametrize("family", ["repository", "retrieval", "classifier", "stateful"])
def test_local_variants_preserve_independent_fixture_outputs_and_reject_faults(family):
    sources, corpus = inputs(Path(__file__).resolve().parents[1])
    row = next(case for case in cases() if case.family == family and case.partition == "held_out")
    for variant in ("baseline", "cached", "indexed", "manual", "static"):
        output, evidence = dispatch(row, variant, sources, corpus, None)
        assert output == row.expected
        assert evidence is None or evidence["status"] == "passed"
    wrong = _trace_sample(row, "harmful", (sources, corpus, None), instrument=False)
    assert not all(wrong["checks"].values())
    if family == "stateful":
        assert wrong["metrics"]["quality"] == 1
        assert wrong["workflow"]["checks"]["effect:write"]["witness"]["count"] == 2
    assert wrong["cost_usd"] is None and wrong["tokens"] is None


def test_optional_langgraph_tool_workload_uses_real_graph_and_scoped_reads():
    pytest.importorskip("langgraph")
    row = next(
        case for case in cases() if case.family == "tool_graph" and case.partition == "held_out"
    )
    graph = tool_graph()
    for variant in ("baseline", "cached", "indexed"):
        assert graph(row, variant) == row.expected
    assert graph(row, "harmful") != row.expected
