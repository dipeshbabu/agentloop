"""Pilot record version 2 and the cohort report (issue #444)."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from agentloop.pilot_records import (
    PILOT_SCHEMA_V2,
    RecordError,
    main,
    pilot_cohort_report,
    validate_pilot_record,
)
from tests.test_pilot_records import pilot

ROOT = Path(__file__).resolve().parents[1]
AI_PILOT = ROOT / "research/optimization-benchmark-2026-11/pilot/pilot-record.json"
TEMPLATE = ROOT / "examples/human_pilot/pilot-record.template.json"
STATUS = ROOT / "research/human-pilots/status.json"


def human(participant="h01", **overrides):
    record = pilot(participant, schema=PILOT_SCHEMA_V2)
    record.update({
        "participant_kind": "independent_developer",
        "retention_permission": True,
        "application_owner": "participant",
        "installation": "fresh_package",
        "workflow": "session",
        "quality_checks": {"owner_defined": True, "frozen_before_candidate": True,
                           "held_out_separate": True},
        "verified_outcome": "verified_improvement",
        "savings": {"basis": "measured", "runtime_pct": 18.5, "cost_pct": None},
        "continued_use": "unknown",
        "setup_failures": [{"step": "install", "detail": "missing optional extra"}],
        "assistance": [{"step": "first_trace", "source": "documentation", "detail": "read the quickstart"}],
    })  # fmt: skip
    record.update(overrides)
    return record


def test_a_version_2_record_is_valid_and_version_1_still_is():
    assert validate_pilot_record(human())["minutes_to_outcome"] == 60
    assert validate_pilot_record(pilot())["schema"] == "agentloop.pilot_record/v1"
    assert validate_pilot_record(json.loads(AI_PILOT.read_text(encoding="utf-8")))


@pytest.mark.parametrize(
    ("overrides", "fragment"),
    [
        ({"participant_kind": None}, "participant_kind is required"),
        ({"participant_kind": "friend"}, "participant_kind must be"),
        ({"retention_permission": False}, "retention_permission"),
        ({"application_owner": "someone"}, "application_owner"),
        ({"quality_checks": {"owner_defined": True}}, "quality_checks"),
        ({"savings": {"basis": "guessed"}}, "basis"),
        ({"savings": {"basis": "unknown", "runtime_pct": 10}}, "unknown savings"),
        (
            {
                "savings": {"basis": "measured"},
                "verified_outcome": "not_reached",
                "outcome": "abandoned",
                "abandoned_at": "first_trace",
            },
            "measured savings",
        ),  # fmt: skip
        ({"verified_outcome": "rejected_by_checks"}, "accepted outcome needs"),
        (
            {
                "quality_checks": {
                    "owner_defined": True,
                    "frozen_before_candidate": False,
                    "held_out_separate": True,
                }
            },
            "frozen, held-out",
        ),  # fmt: skip
        ({"outcome": "rejected"}, "rejected outcome needs"),
        ({"outcome": "abandoned", "outcome_at": None}, "abandoned_at"),
        ({"assistance": ["asked a friend"]}, "assistance items"),
        ({"assistance": [{"step": "x", "source": "friend", "detail": "d"}]}, "source"),
        ({"setup_failures": None}, "setup_failures must be a list"),
        ({"setup_failures": [{"step": "has space", "detail": "d"}]}, "setup failure step"),
        ({"failed_steps": ["mailed dev@example.com"]}, "email addresses or links"),
        ({"setup_failures": [{"step": "install", "detail": "see https://internal/wiki"}]}, "links"),
        ({"participant_kind": "maintainer"}, "independent developers' own apps"),
        ({"username": "ada"}, "personal"),
        (
            {"setup_failures": [{"step": "install", "detail": "log", "phone": "5550110"}]},
            "personal",
        ),
        ({"savings": {"basis": "measured", "runtime_pct": float("nan")}}, "finite number"),
        ({"effort_minutes": float("inf")}, "finite non-negative"),
        ({"notes": ("unexpected tuple",)}, "finite JSON"),
        ({"notes": [float("inf")]}, "finite JSON"),
        ({"outcome_at": "2026-12-01T10:20:00+00:00"}, "before a recorded pilot milestone"),
        (
            {
                "outcome": "in_progress",
                "verified_outcome": "not_reached",
                "savings": {"basis": "unknown"},
            },
            "in-progress pilot cannot have outcome_at",
        ),
        ({"participant": "h01\n"}, "short identifier"),
        ({"schema": {}}, "schema must be"),
    ],
)
def test_invalid_version_2_records_are_refused(overrides, fragment):
    with pytest.raises(RecordError, match=fragment):
        validate_pilot_record(human(**overrides))


def test_kinds_are_never_pooled_and_the_gap_is_stated():
    ai = json.loads(AI_PILOT.read_text(encoding="utf-8"))
    report = pilot_cohort_report([ai, pilot("old")])
    assert report["by_kind"] == {"ai_coding_agent": 1, "unspecified": 1}
    assert report["independent"]["participants"] == 0
    assert report["goal"] == {"externally_owned_application_completed": False, "status": "open"}
    assert "No independent developer" in report["gap"]
    assert report["categories"]["ai_coding_agent"]["acceptance_rate"]["accepted"] == 1


def test_independent_outcomes_effort_failures_and_unknown_savings_are_reported():
    records = [
        human("h01"),
        human(
            "h02",
            outcome="rejected",
            verified_outcome="rejected_by_checks",
            savings={"basis": "measured", "runtime_pct": -4.0, "cost_pct": None},
        ),  # fmt: skip
        human(
            "h03",
            outcome="abandoned",
            outcome_at=None,
            abandoned_at="first_trace",
            verified_outcome="not_reached",
            savings={"basis": "unknown"},
            first_useful_finding_at=None,
        ),  # fmt: skip
        human(
            "h04",
            application_owner="public_dataset",
            outcome="in_progress",
            outcome_at=None,
            verified_outcome="no_candidate",
            savings={"basis": "estimated", "runtime_pct": 30},
        ),  # fmt: skip
        human("m01", participant_kind="maintainer", application_owner="maintainer"),
    ]
    report = pilot_cohort_report(records)
    independent = report["independent"]
    assert report["by_kind"] == {"independent_developer": 4, "maintainer": 1}
    assert independent["externally_owned"] == 3 and independent["completed_workflow"] == 2
    assert independent["verified_outcomes"]["verified_improvement"] == 1
    assert independent["savings_basis"] == {"measured": 2, "estimated": 1, "unknown": 1}
    assert independent["measured_runtime_pct"] == [18.5, -4.0]  # a slowdown is kept
    assert independent["friction_by_step"]["first_trace"] == 4
    assert independent["friction_by_step"]["install"] == 4
    assert report["goal"]["status"] == "met" and "gap" not in report
    assert report["categories"]["independent_developer"]["outcomes"]["abandoned"] == 1
    assert report["categories"]["maintainer"]["participants"] == 1


@pytest.mark.parametrize(
    "overrides",
    [
        {
            "quality_checks": {
                "owner_defined": True,
                "frozen_before_candidate": False,
                "held_out_separate": True,
            }
        },  # fmt: skip
        {
            "quality_checks": {
                "owner_defined": True,
                "frozen_before_candidate": True,
                "held_out_separate": False,
            }
        },  # fmt: skip
        {"workflow": "findings_only"},
        {"installation": "existing_environment"},
        {"first_valid_trace_at": None},
        {"verified_outcome": "no_candidate"},
    ],
)
def test_an_incomplete_observation_cannot_complete_the_workflow(overrides):
    record = human(
        outcome="rejected", verified_outcome="rejected_by_checks", savings={"basis": "unknown"}
    )
    record.update(overrides)
    report = pilot_cohort_report([record])
    assert report["independent"]["completed_workflow"] == 0 and report["goal"]["status"] == "open"
    assert report["categories"]["independent_developer"]["outcomes"]["rejected"] == 1


def test_a_version_1_record_does_not_establish_independence():
    report = pilot_cohort_report([pilot(participant_kind="independent_developer")])
    assert report["by_kind"] == {"unspecified": 1}
    assert report["independent"]["participants"] == 0
    assert report["goal"]["status"] == "open"


def test_deeply_nested_private_evidence_is_rejected():
    detail = "https://internal.example"
    for _ in range(10):
        detail = [detail]
    with pytest.raises(RecordError, match="nesting depth"):
        validate_pilot_record(human(note=detail))


def test_the_template_is_a_valid_record_once_filled():
    template = json.loads(TEMPLATE.read_text(encoding="utf-8"))
    assert template["schema"] == PILOT_SCHEMA_V2
    validate_pilot_record(template)


def test_the_published_status_recomputes():
    status = json.loads(STATUS.read_text(encoding="utf-8"))
    ai = json.loads(AI_PILOT.read_text(encoding="utf-8"))
    assert pilot_cohort_report([ai]) == status
    assert status["independent"]["participants"] == 0 and status["goal"]["status"] == "open"


def test_the_command_line(tmp_path, capsys):
    path = tmp_path / "h01.json"
    path.write_text(json.dumps(human()), encoding="utf-8")
    assert main(["check", str(path)]) == 0
    assert main(["report", str(path)]) == 0
    assert '"status": "met"' in capsys.readouterr().out
    path.write_text(json.dumps(human(retention_permission=False)), encoding="utf-8")
    assert main(["check", str(path)]) == 1
    assert "retention_permission" in capsys.readouterr().out


def test_the_command_line_rejects_duplicate_json_fields(tmp_path, capsys):
    path = tmp_path / "duplicate.json"
    encoded = json.dumps(human()).replace(
        '"retention_permission": true',
        '"retention_permission": false, "retention_permission": true',
    )
    path.write_text(encoded, encoding="utf-8")
    assert main(["check", str(path)]) == 1
    assert "duplicate" in capsys.readouterr().out
