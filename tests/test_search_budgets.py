"""Budget enforcement and accounting in the optimization search (issue #434)."""

from __future__ import annotations

import json
import sys
import threading
import time

import pytest

from agentloop.acceptance import AcceptanceContract
from agentloop.optimization_search import (
    AllocationEstimate,
    AttemptFailedError,
    Evaluator,
    Intervention,
    Objective,
    SearchBudget,
    SearchError,
    SearchSpec,
    process_evaluator,
    run_search,
)


def spec(budget, **overrides):
    values = {
        "interventions": [Intervention("reuse"), Intervention("parallel")],
        "tuning_cases": ["t1", "t2"],
        "held_out_cases": ["h1", "h2"],
        "objectives": [Objective("runtime_ms", "min")],
        "budget": budget,
        "seed": 1,
    }
    values.update(overrides)
    return SearchSpec(**values)


def good(combo, case, cost=0.1):
    return {"quality": 0.9, "runtime_ms": 1000.0 - 100 * len(combo), "cost_usd": cost}


class FakeClock:
    def __init__(self):
        self.now = 0.0

    def __call__(self):
        return self.now


def test_adaptive_allocation_retains_expensive_failure_and_protects_verification():
    search = spec(
        SearchBudget(max_attempts=13, max_cost_usd=14),
        acceptance=AcceptanceContract(5, min_quality=0.9, min_tasks=2, repetitions=2),
    )

    def evaluate(combo, case, context):
        if combo == ("parallel",):
            raise AttemptFailedError("unsuccessful candidate", cost_usd=1.0)
        return good(combo, case, cost=0.2)

    evaluator = Evaluator(evaluate, max_attempt_cost_usd=1)
    static = run_search(search, evaluator)
    clock = FakeClock()

    def timed_evaluate(combo, case, context):
        clock.now += 0.02
        return evaluate(combo, case, context)

    adaptive = run_search(
        search,
        Evaluator(timed_evaluate, max_attempt_cost_usd=1),
        clock=clock,
        allocation_estimates={
            "parallel": AllocationEstimate(0.9, (30, 70), 0.1, 0.2),
            "reuse": AllocationEstimate(0.75, (10, 30), 0.12, 0.1),
        },
    )
    assert len(static["attempts"]) == len(adaptive["attempts"]) == 13
    assert static["decision"]["status"] == "incomplete"
    assert adaptive["decision"]["status"] == "recommend_for_review"
    assert adaptive["held_out"]["acceptance"]["verdict"] == "accepted"
    assert adaptive["held_out"]["pairs"] == 4
    assert adaptive["attempts"][2]["status"] == "failed"
    assert adaptive["attempts"][2]["cost_usd"] == 1
    assert adaptive["budget"]["cost"]["measured_usd"] == 3.4
    assert static["budget"]["cost"]["measured_usd"] == 4.2
    assert adaptive["allocation"]["reserved_held_out_cost_usd"] == 8
    assert adaptive["allocation"]["latency_break_even"] == {
        "search_elapsed_ms": 260,
        "mean_paired_savings_ms": 100,
        "estimated_future_runs": 3,
    }
    assert adaptive["allocation"]["decisions"][0] == {
        "interventions": ["parallel"],
        "phase": "single",
        "status": "stopped",
        "reason": "tuning_execution_failed",
        "attempts": 1,
        "planned_attempts": 2,
    }


@pytest.mark.parametrize(
    ("budget", "bound", "reason"),
    [
        (SearchBudget(max_attempts=11), None, "reserved_held_out_attempts"),
        (SearchBudget(max_cost_usd=11.9), 1, "reserved_held_out_cost"),
        (SearchBudget(max_cost_usd=30), None, "unbounded_held_out_cost"),
    ],
)
def test_adaptive_allocation_leaves_budget_unspent_when_no_trial_fits(budget, bound, reason):
    search = spec(budget, acceptance=AcceptanceContract(5, min_tasks=2, repetitions=2))

    def unexpected(*args):
        pytest.fail("the evaluator ran without capacity for tuning and verification")

    report = run_search(
        search, Evaluator(unexpected, max_attempt_cost_usd=bound), allocation_estimates={}
    )
    assert report["attempts"] == []
    assert report["stop_reason"] == reason
    assert report["decision"]["status"] == "incomplete"


def test_adaptive_allocation_uses_all_prespecified_tuning_cases_despite_noisy_runtime():
    search = spec(SearchBudget(max_attempts=20), acceptance=AcceptanceContract(5, min_tasks=2))

    def evaluate(combo, case):
        result = good(combo, case)
        if combo and case in {"t1", "t2"}:
            result["runtime_ms"] = 1200 if case == "t1" else 700
        return result

    report = run_search(
        search,
        evaluate,
        allocation_estimates={"parallel": AllocationEstimate(0, (-5, 5), 0.1)},
    )
    assert [row["case"] for row in report["attempts"] if row["phase"] == "single"] == ["t1", "t2"]
    assert report["allocation"]["decisions"][0]["reason"] == "nonpositive_prior"
    assert report["held_out"]["acceptance"]["verdict"] == "accepted"


def test_adaptive_eligibility_preserves_missing_objective_and_cancellation():
    search = spec(SearchBudget(max_attempts=20), acceptance=AcceptanceContract(5, min_tasks=2))
    stop = threading.Event()

    def evaluate(combo, case):
        if combo == ("parallel",):
            return {"quality": 0.9}
        if combo == ("reuse",):
            stop.set()
        return good(combo, case)

    report = run_search(search, evaluate, cancel=stop, allocation_estimates={})
    assert report["stop_reason"] == "cancelled"
    assert report["held_out"]["acceptance"] is None
    assert report["allocation"]["decisions"][0]["reason"] == "missing_tuning_objective"
    assert report["allocation"]["decisions"][1]["status"] == "interrupted"
    assert report["attempts"][-1]["status"] == "interrupted"


@pytest.mark.parametrize("metric", ["runtime_ms", "cost_usd"])
def test_negative_resource_measurements_cannot_verify_a_candidate(metric):
    search = spec(
        SearchBudget(max_attempts=40),
        interventions=[Intervention("reuse")],
        objectives=[Objective(metric, "min")],
        acceptance=AcceptanceContract(5, min_tasks=2, repetitions=2),
    )

    def evaluate(combo, case):
        result = good(combo, case, cost=0.05 if combo else 0.1)
        if combo and case.startswith("h"):
            result[metric] = -1
        return result

    report = run_search(search, evaluate, allocation_estimates={})
    assert report["held_out"]["acceptance"]["verdict"] == "indeterminate"
    assert report["allocation"]["latency_break_even"] is None


@pytest.mark.parametrize("value", [float("inf"), float("nan"), True])
def test_cost_cap_requires_a_finite_currency_amount(value):
    with pytest.raises(SearchError, match="finite and positive"):
        SearchBudget(max_cost_usd=value)


def test_adaptive_allocation_cannot_extend_the_host_action_set_or_drop_verification():
    estimate = AllocationEstimate(0.5, (-5, 20), 1)
    search = spec(SearchBudget(), acceptance=AcceptanceContract(5, min_tasks=2))
    with pytest.raises(SearchError, match="eligible interventions"):
        run_search(search, good, allocation_estimates={"outside": estimate})
    with pytest.raises(SearchError, match="held-out reservation"):
        run_search(spec(SearchBudget()), good, allocation_estimates={"reuse": estimate})


def test_one_slow_cooperative_attempt_overshoots_and_says_so():
    clock = FakeClock()

    def slow(combo, case):
        clock.now += 50.0  # a single attempt takes half the budget
        return good(combo, case)

    report = run_search(spec(SearchBudget(max_elapsed_s=60)), slow, clock=clock)
    assert report["stop_reason"] == "time_budget_exhausted"
    assert len(report["attempts"]) == 2
    time_budget = report["budget"]["time"]
    assert time_budget["enforcement"] == "checked_between_attempts"
    assert time_budget["hard_limit"] is False and time_budget["overshoot_s"] == 40.0
    assert report["decision"]["status"] == "incomplete"


def test_an_evaluator_that_enforces_the_deadline_gets_it_and_makes_the_limit_hard():
    clock = FakeClock()
    seen = []

    def run(combo, case, context):
        seen.append(context.deadline)
        clock.now = min(clock.now + 50.0, context.deadline)  # stops at the deadline
        return good(combo, case)

    evaluator = Evaluator(run=run, enforces_deadline=True)
    report = run_search(spec(SearchBudget(max_elapsed_s=60)), evaluator, clock=clock)
    assert set(seen) == {60.0}
    time_budget = report["budget"]["time"]
    assert time_budget["hard_limit"] is True and time_budget["overshoot_s"] == 0.0
    assert report["stop_reason"] == "time_budget_exhausted"


def test_an_evaluator_that_claims_deadlines_but_runs_late_is_reported_soft():
    clock = FakeClock()

    def run(combo, case, context):
        clock.now += 90.0
        return good(combo, case)

    report = run_search(
        spec(SearchBudget(max_elapsed_s=60)),
        Evaluator(run=run, enforces_deadline=True),
        clock=clock,
    )
    assert report["attempts"][0]["late_s"] == 30.0
    assert report["budget"]["time"]["hard_limit"] is False
    assert report["budget"]["time"]["late_attempts"] == 1


def test_the_final_attempt_can_overshoot_a_cooperative_cost_limit():
    report = run_search(
        spec(SearchBudget(max_cost_usd=1.0)), lambda combo, case: good(combo, case, cost=0.4)
    )
    cost = report["budget"]["cost"]
    assert report["stop_reason"] == "cost_budget_exhausted"
    assert cost["measured_usd"] == 1.2 and cost["overshoot_usd"] == 0.2
    assert cost["enforcement"] == "checked_between_attempts" and cost["hard_limit"] is False


def test_a_declared_bound_reserves_cost_before_dispatch():
    calls = []

    def run(combo, case, context):
        calls.append(context.cost_remaining_usd)
        return good(combo, case, cost=0.4)

    evaluator = Evaluator(run=run, max_attempt_cost_usd=0.4)
    report = run_search(spec(SearchBudget(max_cost_usd=1.0)), evaluator)
    assert report["stop_reason"] == "cost_budget_insufficient_for_next_attempt"
    assert calls == [1.0, 0.6]  # a third attempt could have cost 1.2 in total
    cost = report["budget"]["cost"]
    assert cost["hard_limit"] is True and cost["overshoot_usd"] == 0.0
    assert cost["enforcement"] == "reserved_per_attempt_bound"


def test_a_budget_too_small_for_one_attempt_dispatches_nothing():
    evaluator = Evaluator(run=lambda c, k, ctx: good(c, k), max_attempt_cost_usd=2.0)
    report = run_search(spec(SearchBudget(max_cost_usd=1.0)), evaluator)
    assert report["attempts"] == []
    assert report["stop_reason"] == "cost_budget_insufficient_for_next_attempt"
    assert report["decision"]["status"] == "incomplete"


def test_an_attempt_over_its_declared_bound_makes_the_cost_limit_soft():
    evaluator = Evaluator(run=lambda c, k, ctx: good(c, k, cost=0.5), max_attempt_cost_usd=0.1)
    report = run_search(spec(SearchBudget(max_cost_usd=10.0)), evaluator)
    assert report["attempts"][0]["cost_bound_exceeded"] is True
    assert report["budget"]["cost"]["hard_limit"] is False
    assert report["budget"]["cost"]["attempts_over_bound"] == len(report["attempts"])


def test_failed_billed_requests_and_partial_usage_are_counted():
    outcomes = iter(
        [
            AttemptFailedError("provider returned 500 after billing", cost_usd=0.3),
            {"status": "error", "reason": "stopped half way", "cost_usd": 0.05},
        ]
    )

    def evaluate(combo, case):
        outcome = next(outcomes, None)
        if isinstance(outcome, Exception):
            raise outcome
        return outcome or good(combo, case, cost=0.1)

    report = run_search(spec(SearchBudget(max_cost_usd=100.0)), evaluate)
    first, second = report["attempts"][:2]
    assert first["status"] == "failed" and first["cost_usd"] == 0.3
    assert second["status"] == "error" and second["cost_usd"] == 0.05
    total = sum(a["cost_usd"] for a in report["attempts"])
    assert report["budget"]["cost"]["measured_usd"] == pytest.approx(total)


def test_a_failure_of_unknown_cost_is_not_counted_as_zero():
    def evaluate(combo, case):
        raise ConnectionError("lost the response")

    stopped = run_search(spec(SearchBudget(max_cost_usd=1.0)), evaluate)
    assert stopped["stop_reason"] == "cost_unknown" and len(stopped["attempts"]) == 1
    assert stopped["attempts"][0]["cost_usd"] is None
    assert stopped["budget"]["cost"]["upper_bound_usd"] is None  # cannot be bounded

    def run(combo, case, context):
        raise ConnectionError("lost the response")

    bounded = run_search(
        spec(SearchBudget(max_cost_usd=1.0)), Evaluator(run=run, max_attempt_cost_usd=0.3)
    )
    # Counted at the declared bound: three attempts reserve 0.9, a fourth won't fit.
    assert [a["cost_upper_bound_usd"] for a in bounded["attempts"]] == [0.3, 0.3, 0.3]
    assert bounded["budget"]["cost"]["upper_bound_usd"] == 0.9
    assert bounded["budget"]["cost"]["unknown_cost_attempts"] == 3
    assert bounded["stop_reason"] == "cost_budget_insufficient_for_next_attempt"


def test_unknown_pricing_on_a_successful_attempt_uses_the_bound_or_stops():
    unpriced = lambda c, k, ctx: {"quality": 0.9, "runtime_ms": 900.0}  # noqa: E731
    bounded = run_search(
        spec(SearchBudget(max_cost_usd=100.0)), Evaluator(run=unpriced, max_attempt_cost_usd=0.01)
    )
    assert bounded["stop_reason"] is None
    assert bounded["budget"]["cost"]["measured_usd"] == 0.0
    assert bounded["budget"]["cost"]["upper_bound_usd"] > 0
    stopped = run_search(spec(SearchBudget(max_cost_usd=100.0)), Evaluator(run=unpriced))
    assert stopped["stop_reason"] == "cost_unknown"


def test_cancellation_mid_attempt_keeps_the_attempt_and_its_cost_and_stops():
    cancel = threading.Event()
    calls = []

    def run(combo, case, context):
        calls.append(case)
        if len(calls) == 3:
            context.cancel.set()  # the caller cancels while this attempt runs
            assert context.cancel is cancel
            return good(combo, case, cost=0.2)
        return good(combo, case)

    report = run_search(spec(SearchBudget(max_cost_usd=10.0)), Evaluator(run=run), cancel=cancel)
    last = report["attempts"][-1]
    assert last["status"] == "interrupted" and "metrics" not in last and last["cost_usd"] == 0.2
    assert report["stop_reason"] == "cancelled" and len(calls) == 3  # never retried
    assert report["decision"]["status"] == "incomplete"
    assert report["budget"]["cost"]["measured_usd"] == pytest.approx(0.4)


def test_the_report_states_planned_attempts_and_a_complete_search_has_no_stop():
    report = run_search(spec(SearchBudget()), good)
    assert report["planned_attempts"] == {
        "baseline": 2, "single": 4, "combination_at_most": 2, "held_out": 4,
    }  # fmt: skip
    assert report["budget"]["stop_reason"] is None and report["budget"]["cost"] is None
    assert report["schema"] == "agentloop.optimization_search/v2"
    assert report["decision"]["status"] == "recommend_for_review"


@pytest.mark.parametrize(("limit", "combination_attempts"), [(14, 0), (15, 0), (16, 2)])
def test_optional_combinations_reserve_every_frozen_held_out_pair(limit, combination_attempts):
    contract = AcceptanceContract(5, min_quality=0.8, min_tasks=2, repetitions=2)
    report = run_search(spec(SearchBudget(max_attempts=limit), acceptance=contract), good)

    phases = [attempt["phase"] for attempt in report["attempts"]]
    assert report["stop_reason"] is None
    assert (
        phases
        == ["baseline"] * 2
        + ["single"] * 4
        + ["combination"] * combination_attempts
        + ["held_out"] * 8
    )
    assert report["specification"]["reserve_held_out_attempts"] is True
    assert report["planned_attempts"]["held_out"] == 8
    assert report["held_out"]["pairs"] == 4
    assert report["decision"]["status"] == "recommend_for_review"
    if combination_attempts:
        assert "skipped_combination" not in report
    else:
        assert report["skipped_combination"] == {
            "interventions": ["parallel", "reuse"],
            "reason": "reserved_held_out_attempts",
        }


def test_combination_upper_bound_includes_rejected_optional_combinations():
    search = spec(
        SearchBudget(),
        interventions=[Intervention(name) for name in ("first", "second", "third")],
        max_combination_size=2,
    )
    report = run_search(search, lambda combo, case: good(combo[:1], case))
    combination_attempts = [row for row in report["attempts"] if row["phase"] == "combination"]
    assert len(combination_attempts) == report["planned_attempts"]["combination_at_most"] == 4


def test_reserving_attempts_keeps_held_out_rejection_and_cancellation():
    contract = AcceptanceContract(5, min_quality=0.8, min_tasks=2, repetitions=2)
    search = spec(SearchBudget(max_attempts=14), acceptance=contract)

    def wrong(combo, case):
        metrics = good(combo, case)
        if combo and case.startswith("h"):
            metrics["quality"] = 0
        return metrics

    rejected = run_search(search, wrong)
    assert rejected["held_out"]["pairs"] == 4
    assert rejected["decision"]["status"] == "rejected"

    cancel = threading.Event()

    def stop_in_holdout(combo, case):
        if case.startswith("h"):
            cancel.set()
        return good(combo, case)

    interrupted = run_search(search, stop_in_holdout, cancel=cancel)
    assert interrupted["stop_reason"] == "cancelled"
    assert interrupted["decision"]["status"] == "incomplete"
    assert interrupted["held_out"]["pairs"] == 0
    assert interrupted["attempts"][-1]["status"] == "interrupted"
    assert interrupted["attempts"][-1]["phase"] == "held_out"


def test_evaluator_declarations_are_validated():
    for bad in ({"run": None}, {"run": good, "enforces_deadline": 1},
                {"run": good, "max_attempt_cost_usd": -1}, {"run": good, "max_attempt_cost_usd": True},
                {"run": good, "max_attempt_cost_usd": float("inf")}):  # fmt: skip
        with pytest.raises(SearchError):
            Evaluator(**bad)
    with pytest.raises(SearchError):
        run_search(spec(SearchBudget()), "not callable")  # type: ignore[arg-type]


# A real subprocess evaluator ------------------------------------------------------------


def _script(tmp_path, body):
    path = tmp_path / "evaluate.py"
    path.write_text(body, encoding="utf-8")
    return lambda combo, case: [sys.executable, str(path), ",".join(combo) or "-", case]


def test_process_evaluator_reads_the_json_result_line(tmp_path):
    command = _script(tmp_path, (
        "import json, sys\n"
        "combo = [] if sys.argv[1] == '-' else sys.argv[1].split(',')\n"
        "print('log line')\n"
        "print(json.dumps({'quality': 0.9, 'runtime_ms': 1000 - 100 * len(combo), 'cost_usd': 0.01}))\n"
    ))  # fmt: skip
    report = run_search(
        spec(SearchBudget(max_cost_usd=5.0)), process_evaluator(command, cwd=str(tmp_path))
    )
    assert report["stop_reason"] is None
    assert all(
        a["status"] == "ok" and a["receipt"]["outcome"] == "exited" for a in report["attempts"]
    )
    assert report["budget"]["time"]["enforcement"] == "evaluator_deadline"
    assert report["decision"]["status"] == "recommend_for_review"


def test_process_evaluator_stops_a_hung_command_at_the_budget_deadline(tmp_path):
    command = _script(tmp_path, "import time\ntime.sleep(120)\n")
    began = time.monotonic()
    report = run_search(
        spec(SearchBudget(max_elapsed_s=2)), process_evaluator(command, cwd=str(tmp_path))
    )
    assert time.monotonic() - began < 30
    first = report["attempts"][0]
    assert first["status"] == "error" and first["reason"] == "command timed_out"
    assert first["receipt"]["termination"]["process_tree_stopped"] is True
    assert report["stop_reason"] == "time_budget_exhausted"
    time_budget = report["budget"]["time"]
    # Stopping a tree takes time: about 0.2 s on an idle machine, but seconds under
    # load. The limit is reported as hard only when no attempt finished later than
    # the tolerance, so check that the report says so, not that the host was idle.
    assert time_budget["hard_limit"] is (time_budget["late_attempts"] == 0)
    assert time_budget["overshoot_s"] < 25


def test_process_evaluator_reports_bad_output_and_failed_commands(tmp_path):
    no_json = _script(tmp_path, "print('no result here')\n")
    report = run_search(
        spec(SearchBudget(max_attempts=1)), process_evaluator(no_json, cwd=str(tmp_path))
    )
    assert report["attempts"][0]["reason"] == "the command printed no JSON result"
    failing = _script(
        tmp_path,
        "import json\nprint(json.dumps({'quality': 1, 'cost_usd': 0.2}))\nraise SystemExit(4)\n",
    )
    report = run_search(spec(SearchBudget(max_attempts=1, max_cost_usd=1)),
                        process_evaluator(failing, cwd=str(tmp_path)))  # fmt: skip
    first = report["attempts"][0]
    assert first["status"] == "error" and "code 4" in first["reason"] and first["cost_usd"] == 0.2
    missing = lambda combo, case: [str(tmp_path / "no-such-program")]  # noqa: E731
    report = run_search(
        spec(SearchBudget(max_attempts=1)), process_evaluator(missing, cwd=str(tmp_path))
    )
    assert report["attempts"][0]["status"] == "failed" and report["attempts"][0]["cost_usd"] == 0.0


def test_reports_stay_reproducible_and_json_serializable():
    first = run_search(spec(SearchBudget(max_cost_usd=10.0)), good)
    second = run_search(spec(SearchBudget(max_cost_usd=10.0)), good)
    assert first["report_sha256"] == second["report_sha256"]
    json.dumps(first)
