"""Task-conditioned cross-run evidence (issue #443)."""

from __future__ import annotations

import json

import pytest

from agentloop import JudgeIdentity, JudgmentAnswer, LocalCallbackJudge, record_content
from agentloop.conditioned_calibration import fit
from agentloop.content_fingerprints import CONTENT_KEY
from agentloop.cross_run import (
    ABSTENTIONS,
    CrossRunError,
    analyze_cohorts,
    attach_measurements,
    calibration_observations,
    cross_run_markdown,
    evaluate_findings,
    execution_signature,
    task_key,
    wilson_interval,
)
from agentloop.semantic_waste import evaluate_semantic_waste
from agentloop.tracer import trace_agent, trace_model_call, trace_tool_call
from tests.test_semantic_waste import investigation, trace_fixture

ROLES = {"verify": "check"}


def checked(draft, revised, *, required=False, secret=None):
    with trace_agent("agent") as trace:
        with trace_model_call("answer", model="m", input_tokens=5, output_tokens=2):
            pass
        with trace_model_call("verify", model="m", input_tokens=5, output_tokens=2):
            assert record_content(input=draft, output=revised, required=required)
    trace.metadata["output"] = secret or revised
    return trace


def signature(task, changed, *, workload="w", roles=ROLES, **options):
    trace = checked("draft", "fixed" if changed else "draft")
    return execution_signature(trace, roles=roles, task_id=task, workload=workload, **options)


def cohort(changes, total, **options):
    return [signature(f"t{i}", i < changes, **options) for i in range(total)]


def role(analysis, name="check", index=0):
    return next(r for r in analysis["cohorts"][index]["roles"] if r["role"] == name)


# Signatures ------------------------------------------------------------------------------


def test_a_signature_keeps_roles_structure_and_measurements_but_no_content():
    secret = "Patient 4471 has condition X"
    trace = checked(secret, secret, secret=secret)
    record = trace.events[-1].metadata[CONTENT_KEY]
    value = execution_signature(trace, roles=ROLES, task_id="task-4471", workload="triage",
                                features={"size": "long", "tables": 2, "urgent": True})  # fmt: skip
    assert value["roles"]["check"]["outcome"] == "no_change"
    assert value["structure"]["model_calls"] == 2
    assert value["structure"]["role_sequence"] == ["check"]
    assert value["cohort"] == {
        "workload": "triage",
        "model": "m",
        "framework": "unknown",
        "version": "unknown",
    }
    text = json.dumps(value)
    # Words and the whole task id, not a bare number: hex digests and timestamps can
    # contain "4471" by chance.
    for leaked in (
        secret,
        "Patient",
        "condition X",
        "task-4471",
        record["scope"],
        record["input"]["digest"],
        trace.events[-1].event_id,
        trace.run_id,
    ):
        assert leaked not in text
    assert value["task"] == task_key("task-4471")


@pytest.mark.parametrize("bad", [{"note": "a sentence with spaces"}, {"x": "y" * 65}, {"bad key": 1},
                                 {"nan": float("nan")}, {"nested": {"a": 1}}])  # fmt: skip
def test_features_are_short_labels_never_prose(bad):
    with pytest.raises(CrossRunError):
        signature("t", False, features=bad)


def test_role_declarations_are_validated():
    trace = checked("a", "a")
    for roles in (
        {},
        {"verify": "judge"},
        {"": "check"},
        {"a\nb": "check"},
        {"verify": {"role": "check", "required": "yes"}},
        {"verify": {"x": 1}},
    ):
        with pytest.raises(CrossRunError):
            execution_signature(trace, roles=roles, task_id="t", workload="w")


def test_equal_outputs_in_different_runs_are_never_compared():
    # Two tasks return the same text with a different meaning. Each trace's own record
    # decides its outcome; nothing comparable across traces reaches the signature.
    first = execution_signature(
        checked("is it safe?", "yes"), roles=ROLES, task_id="a", workload="w"
    )
    second = execution_signature(
        checked("is it late?", "yes"), roles=ROLES, task_id="b", workload="w"
    )
    third = execution_signature(checked("yes", "yes"), roles=ROLES, task_id="c", workload="w")
    assert [s["roles"]["check"]["outcome"] for s in (first, second, third)] == [
        "changed",
        "changed",
        "no_change",
    ]
    assert first["roles"] == {**second["roles"], "check": {**second["roles"]["check"],
                                                           "duration_ms": first["roles"]["check"]["duration_ms"],
                                                           "time_share": first["roles"]["check"]["time_share"]}}  # fmt: skip


def test_missing_failed_and_partial_records_are_unknown():
    with trace_agent("agent") as trace:
        with trace_model_call("verify", model="m"):
            pass
    assert (
        execution_signature(trace, roles=ROLES, task_id="t", workload="w")["roles"]["check"][
            "outcome"
        ]
        == "unknown"
    )
    with trace_agent("agent") as trace:
        with trace_model_call("verify", model="m"):
            record_content(input="a", output="a")
        with trace_model_call("verify", model="m"):
            pass
    assert (
        execution_signature(trace, roles=ROLES, task_id="t", workload="w")["roles"]["check"][
            "outcome"
        ]
        == "unknown"
    )
    with trace_agent("agent") as trace:
        with trace_model_call("other", model="m"):
            pass
    assert (
        execution_signature(trace, roles=ROLES, task_id="t", workload="w")["roles"]["check"][
            "outcome"
        ]
        == "absent"
    )


def _retrieval(second):
    with trace_agent("agent") as trace:
        with trace_tool_call("retrieve"):
            record_content(input="q1", output=["p1", "p2"])
        with trace_tool_call("retrieve"):
            record_content(input="q2", output=second)
    return execution_signature(trace, roles={"retrieve": "retrieve"}, task_id="t", workload="w")


def test_a_later_retrieval_is_compared_with_what_earlier_ones_returned():
    assert _retrieval(["p2", "p1"])["roles"]["retrieve"]["outcome"] == "no_change"
    assert _retrieval(["p3"])["roles"]["retrieve"]["outcome"] == "changed"
    with trace_agent("agent") as trace:
        with trace_tool_call("retrieve"):
            record_content(input="q1", output=["p1"])
    single = execution_signature(trace, roles={"retrieve": "retrieve"}, task_id="t", workload="w")
    assert single["roles"]["retrieve"]["outcome"] == "absent"


# Cohorts and findings ---------------------------------------------------------------------


def test_wilson_interval():
    assert wilson_interval(0, 0) is None
    assert wilson_interval(0, 16) == [0.0, 0.193608]
    low, high = wilson_interval(5, 16)
    assert 0.14 < low < 0.15 and 0.55 < high < 0.56


def test_a_role_that_never_changes_across_enough_tasks_is_a_hypothesis_not_an_authorization():
    analysis = analyze_cohorts(cohort(0, 16))
    row = role(analysis)
    assert row["status"] == "supported" and row["tasks"] == 16 and row["change_interval"][1] < 0.25
    (finding,) = analysis["findings"]
    assert finding["evidence_kind"] == "observed_equality"
    assert finding["finding"] == "stage_rarely_changes_output"
    assert finding["authorizes"] == [] and analysis["authorizes"] == []
    assert finding["next_step"] == "paired_intervention"
    assert finding["measured_effect"] is None and finding["outcome"] == "unmeasured"
    assert finding["estimate"]["basis"] == "estimate"


def test_a_role_that_sometimes_changes_output_is_not_flagged():
    row = role(analyze_cohorts(cohort(5, 16)))
    assert row["status"] == "changes_output" and row["changed"] == 5


def test_sparse_cohorts_abstain():
    analysis = analyze_cohorts(cohort(0, 5))
    assert role(analysis)["status"] == "sparse"
    assert analysis["findings"] == [] and analysis["abstentions"] == {"sparse": 1}


def test_repetitions_count_once_and_any_changed_repetition_counts():
    rows = cohort(0, 16) + [signature("t0", True)]
    row = role(analyze_cohorts(rows))
    assert row["tasks"] == 16 and row["changed"] == 1


def test_required_verification_is_never_a_finding():
    declared = analyze_cohorts(cohort(0, 20, roles={"verify": {"role": "check", "required": True}}))
    assert role(declared)["status"] == "required" and declared["findings"] == []
    recorded = [execution_signature(checked("d", "d", required=True), roles=ROLES, task_id=f"t{i}", workload="w")
                for i in range(20)]  # fmt: skip
    assert role(analyze_cohorts(recorded))["status"] == "required"


def test_poor_capture_coverage_abstains():
    rows = cohort(0, 12)
    for i in range(4):
        with trace_agent("agent") as trace:
            with trace_model_call("verify", model="m"):
                pass
        rows.append(execution_signature(trace, roles=ROLES, task_id=f"u{i}", workload="w"))
    assert role(analyze_cohorts(rows))["status"] == "insufficient_coverage"


def test_failed_runs_are_counted_but_not_used():
    rows = cohort(0, 16)
    rows[0] = {**rows[0], "status": "failed"}
    analysis = analyze_cohorts(rows)
    assert analysis["cohorts"][0]["failed_runs"] == 1 and role(analysis)["tasks"] == 15


def test_cohorts_are_stratified_and_incompatible_declarations_abstain():
    rows = cohort(0, 16, model="a") + cohort(16, 16, model="b")
    analysis = analyze_cohorts(rows)
    assert [c["cohort"]["model"] for c in analysis["cohorts"]] == ["a", "b"]
    assert [role(analysis, index=i)["status"] for i in (0, 1)] == ["supported", "changes_output"]
    pooled = analyze_cohorts(rows, strata=("workload",))
    assert pooled["cohorts"][0]["pooled_over"] == {"model": ["a", "b"]}
    mixed = cohort(0, 8) + cohort(0, 8, roles={"verify": "check", "answer": "rewrite"})
    result = analyze_cohorts(mixed)
    assert result["cohorts"][0]["status"] == "incompatible" and result["findings"] == []
    assert result["abstentions"] == {"incompatible": 1}
    with pytest.raises(CrossRunError):
        analyze_cohorts(rows, strata=("model",))


def test_heterogeneous_tasks_yield_only_the_condition_that_holds():
    short = [signature(f"s{i}", False, features={"size": "short"}) for i in range(30)]
    long = [signature(f"l{i}", i < 3, features={"size": "long"}) for i in range(12)]
    analysis = analyze_cohorts(short + long, condition_on=("size",))
    row = role(analysis)
    assert row["change_interval"][1] <= 0.25  # pooled, it would pass
    assert row["status"] == "heterogeneous"
    (finding,) = analysis["findings"]
    assert finding["condition"] == {"size": "short"} and finding["tasks"] == 30
    # A role that fails pooled can still hold for one kind of task.
    mostly = short[:12] + [signature(f"m{i}", True, features={"size": "long"}) for i in range(12)]
    result = analyze_cohorts(mostly, condition_on=("size",))
    assert role(result)["status"] == "changes_output"
    assert [f["condition"] for f in result["findings"]] == [{"size": "short"}]


def test_sparse_conditions_are_listed_as_unchecked():
    rows = cohort(0, 16, features={"size": "short"}) + [
        signature("x", False, features={"size": "long"})
    ]
    row = role(analyze_cohorts(rows, condition_on=("size",)))
    assert row["status"] == "supported"
    assert row["unchecked_conditions"] == [{"feature": "size", "value": "long", "status": "sparse"}]


def test_drift_toward_changes_abstains():
    rows = cohort(0, 30)
    for i, row in enumerate(rows):
        row["observed_at"] = f"2026-12-01T00:00:{i:02d}+00:00"
    recent = [signature(f"n{i}", i < 3) for i in range(10)]
    for i, row in enumerate(recent):
        row["observed_at"] = f"2026-12-02T00:00:{i:02d}+00:00"
    stable = role(analyze_cohorts(rows))
    assert stable["drift"]["drifted"] is False and stable["status"] == "supported"
    # 3 changes in 40 tasks pass pooled, but all came in the latest quarter.
    drifting = analyze_cohorts(rows + recent)
    row = role(drifting)
    assert row["change_interval"][1] <= 0.25
    assert row["drift"]["recent_change_rate"] == 0.3 and row["drift"]["drifted"] is True
    assert row["status"] == "drifted"
    assert drifting["findings"] == [] and drifting["abstentions"] == {"drifted": 1}
    assert role(analyze_cohorts(rows[:5]))["drift"] is None  # too few tasks to tell


# Judged evidence --------------------------------------------------------------------------


def _judged(task, answers):
    trace = trace_fixture()
    judges = [LocalCallbackJudge(JudgeIdentity.configured(f"j{i}", "1", {}),
                                 lambda item, value=value, **options: JudgmentAnswer(value))
              for i, value in enumerate(answers)]  # fmt: skip
    evaluate_semantic_waste(trace, [investigation("low_contribution")], judges=judges, enabled=True)
    return execution_signature(trace, roles={"same operation": "check"}, task_id=task,
                               workload="w", judgments=True)  # fmt: skip


def test_judged_contribution_is_kept_apart_from_observed_equality():
    rows = [_judged(f"t{i}", [True]) for i in range(12)]
    analysis = analyze_cohorts(rows)
    row = role(analysis)
    assert row["status"] == "no_evidence"  # no fingerprints, so no observed equality
    assert row["judged"]["low_contribution"]["status"] == "supported"
    (finding,) = analysis["findings"]
    assert finding["evidence_kind"] == "judged_contribution"
    assert finding["finding"] == "judged_low_contribution"
    assert finding["authorizes"] == [] and finding["change_rate"] is None
    without = analyze_cohorts([{k: v for k, v in r.items() if k != "judgments"} for r in rows])
    assert without["findings"] == []


def test_judge_disagreement_abstains():
    rows = [_judged(f"t{i}", [True]) for i in range(10)] + [
        _judged(f"d{i}", [True, False]) for i in range(2)
    ]
    analysis = analyze_cohorts(rows)
    judged = role(analysis)["judged"]["low_contribution"]
    assert judged["disagreement"] == 2 and judged["status"] == "disagreement"
    assert analysis["findings"] == []


# Measurements and evaluation --------------------------------------------------------------


def _measurement(keys, worse=0, interval=(5.0, 9.0)):
    return {"cohort": {"workload": "w"}, "role": "check", "task_keys": keys, "tasks": len(keys),
            "tasks_worse": worse, "tasks_better": 0, "saving_pct": 7.0,
            "saving_interval_pct": list(interval), "source": "ablation"}  # fmt: skip


def test_measured_effects_are_attached_and_still_authorize_nothing():
    analysis = analyze_cohorts(cohort(0, 16))
    fresh = [task_key(f"h{i}") for i in range(8)]
    for measurement, outcome in ((_measurement(fresh), "confirmed"),
                                 (_measurement(fresh, worse=1), "harmful"),
                                 (_measurement(fresh, interval=(-3.0, 0.0)), "no_gain"),
                                 (_measurement(fresh, interval=(-3.0, 4.0)), "inconclusive")):  # fmt: skip
        result = attach_measurements(analysis, [measurement])
        (finding,) = result["findings"]
        assert finding["outcome"] == outcome and finding["authorizes"] == []
        assert finding["measured_effect"]["evidence_kind"] == "measured_effect"
    assert analysis["findings"][0]["outcome"] == "unmeasured"  # the input is unchanged


def test_measurements_and_labels_on_discovery_tasks_leak():
    analysis = analyze_cohorts(cohort(0, 16))
    discovery = [task_key("t0"), task_key("h1")]
    leaked = attach_measurements(analysis, [_measurement(discovery)])
    assert leaked["findings"][0]["outcome"] == "leaked"
    label = {
        "cohort": {"workload": "w"},
        "role": "check",
        "label": "removable",
        "task_keys": discovery,
    }
    assert evaluate_findings(analysis, [label])["status"] == "leaked"
    with pytest.raises(CrossRunError):
        evaluate_findings(analysis, [{**label, "task_keys": []}])


def test_evaluation_against_independent_labels():
    analysis = analyze_cohorts(
        cohort(0, 16, workload="a") + cohort(5, 16, workload="b") + cohort(0, 4, workload="c")
    )
    held = [task_key(f"h{i}") for i in range(16)]
    labels = [{"cohort": {"workload": w}, "role": "check", "label": label, "task_keys": held}
              for w, label in (("a", "removable"), ("b", "needed"), ("c", "removable"))]  # fmt: skip
    result = evaluate_findings(analysis, labels)
    assert (result["true_positive"], result["false_positive"], result["false_negative"]) == (
        1,
        0,
        1,
    )
    assert result["precision"] == 1.0 and result["recall"] == 0.5 and result["abstained"] == 1
    assert [s["abstained"] for s in result["steps"]] == [None, None, "sparse"]
    assert set(ABSTENTIONS) >= {"sparse", "drifted", "heterogeneous", "disagreement"}


def test_calibration_rows_come_only_from_measured_findings_and_nothing_is_fitted():
    analysis = analyze_cohorts(cohort(0, 16, workload="a") + cohort(0, 16, workload="b"))
    assert calibration_observations(analysis) == []
    measured = attach_measurements(
        analysis, [{**_measurement([task_key("h")]), "cohort": {"workload": "a"}}]
    )
    rows = calibration_observations(measured)
    assert len(rows) == 1 and rows[0]["measured"] == 7.0 and rows[0]["measured_basis"] == "observed"
    assert rows[0]["task_cluster"] == "a:check" and rows[0]["success"] is True
    assert fit(rows, min_rows=2)["active"] is False


def test_markdown_lists_cohorts_and_says_nothing_is_authorized():
    text = cross_run_markdown(analyze_cohorts(cohort(0, 16) + cohort(0, 4, workload="x")))
    assert "None authorizes a change" in text
    assert "| w/m/unknown/unknown | check | supported | 16 | 0 |" in text
    assert "| x/m/unknown/unknown | check | sparse |" in text


def test_settings_are_validated():
    rows = cohort(0, 2)
    for options in (
        {"min_tasks": 1},
        {"max_change_rate": 2},
        {"max_drift": True},
        {"condition_on": ["bad key"]},
    ):
        with pytest.raises(CrossRunError):
            analyze_cohorts(rows, **options)
    with pytest.raises(CrossRunError):
        analyze_cohorts([{"schema": "other"}])
    with pytest.raises(CrossRunError):
        analyze_cohorts("not a list")  # type: ignore[arg-type]
