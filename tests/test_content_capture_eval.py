"""The fresh content capture evaluation stays reproducible (issue #440)."""

from __future__ import annotations

import json
from pathlib import Path

from scripts.content_capture_eval import run_eval

SAVED = Path(__file__).resolve().parents[1] / "examples/content_capture_eval.json"


def test_the_saved_evaluation_reproduces_exactly_apart_from_timing():
    saved = json.loads(SAVED.read_text(encoding="utf-8"))
    saved.pop("overhead")
    fresh = run_eval(with_overhead=False)
    # Span ids in abstention reasons are random per run.
    for result in (saved, fresh):
        for row in result["cases"]:
            row["candidate_reasons"] = [
                r.split(" (evt_")[0].split(" evt_")[0] for r in row["candidate_reasons"]
            ]
    assert fresh == saved


def test_removal_is_recommended_only_with_a_candidate_and_held_out_agreement():
    result = run_eval(with_overhead=False)
    for row in result["cases"]:
        assert row["recommended_removal"] == (
            row["candidate"] == "proposed" and row["held_out_safe_to_remove"]
        )
        if row["recommended_removal"]:
            assert row["label"] == "redundant"
    assert result["removal"]["false_positive"] == 0
    # Detection alone flags necessary steps; that's why it never decides on its own.
    assert result["detection"]["false_positive"] > 0
    assert result["detection"]["abstained"] == 1
