"""Evaluate content capture on fresh agents: detection, safe removal and overhead (issue #440).

Each case is a small agent written for this evaluation, instrumented only with
``@traceable`` and ``@capture_content``. Every case has one step under test
and a label fixed by construction, before anything ran:

* ``redundant``: switching the step off changes no answer on any task;
* ``necessary``: switching it off changes an answer on some task, or the step
  is declared required.

Each case has tuning tasks and held-out tasks. Three stages are reported
separately, because equal digests alone are never enough:

1. **Detection:** the content rules run on the tuning traces.
2. **Candidate:** the matching stage pass (``stage.skip_unchanged_check`` or
   ``stage.skip_redundant_retrieval``) checks the same traces and either
   proposes switching the step off or abstains.
3. **Held-out quality:** the held-out tasks run with the step on and off, and
   removal is safe only if every answer is unchanged.

A step is recommended for removal only when the pass proposes it and the
held-out check agrees.

Usage: ``python scripts/content_capture_eval.py [--out examples/content_capture_eval.json]``
"""

from __future__ import annotations

import argparse
import json
import sys
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from agentloop import traceable  # noqa: E402
from agentloop.content_capture import (  # noqa: E402
    CapturePolicy,
    capture_content,
    content_capture,
    coverage,
)
from agentloop.findings import build_diagnosis  # noqa: E402
from agentloop.tracer import trace_agent  # noqa: E402

SCHEMA = "agentloop.content_capture_eval/v1"

CAPITALS = {
    "france": "Paris", "japan": "Tokyo", "peru": "Lima", "kenya": "Nairobi",
    "chile": "Santiago", "egypt": "Cairo", "india": "New Delhi", "spain": "Madrid",
    "brazil": "Brasília", "canada": "Ottawa", "ghana": "Accra", "nepal": "Kathmandu",
}  # fmt: skip
TUNING = ["france", "japan", "peru", "kenya"]
HELD_OUT = ["chile", "egypt", "india", "spain", "brazil", "canada", "ghana", "nepal"]
PASSAGES = {country: [f"{country}-p{i}" for i in range(3)] for country in CAPITALS}


@dataclass
class Case:
    case_id: str
    label: str  # "redundant" or "necessary"
    step: str  # the span name under test
    rule: str  # the content rule that should or shouldn't flag it
    description: str
    run_task: Callable[[str, bool], Any]  # (country, step_on) -> answer
    expected: Callable[[str], Any]
    policy: CapturePolicy | None = field(default_factory=CapturePolicy)


# Steps ----------------------------------------------------------------------------------


def checker(name: str, fixes: dict[str, str], required: bool = False):
    @traceable(kind="model", name=name)
    @capture_content(role="check", input="draft", required=required)
    def check(draft, country):
        return fixes.get(country, draft)

    return check


def rewriter(name: str, rewrite: Callable[[str], str]):
    @traceable(kind="model", name=name)
    @capture_content(role="rewrite", input="draft")
    def polish(draft):
        return rewrite(draft)

    return polish


@traceable(kind="tool", name="retrieve")
@capture_content(role="retrieve", input="query")
def retrieve(query, extra=()):
    country = query.split()[0]
    return [*PASSAGES[country][:2], *extra]


@traceable(kind="model", name="rephrase")
@capture_content(role="rephrase", input="query")
def rephrase(query):
    return query + " capital city"


def task_span(country, body):
    return traceable(kind="tool", name=f"task:{country}")(body)()


# Cases ----------------------------------------------------------------------------------


def draft_answer(country, wrong=()):
    return "Mumbai" if country in wrong else CAPITALS[country]


def check_case(case_id, label, description, *, fixes_on, wrong, required=False):
    check = checker("verify_answer", fixes_on, required=required)

    def run_task(country, step_on):
        def body():
            draft = draft_answer(country, wrong)
            return check(draft, country) if step_on else draft

        return task_span(country, body)

    return Case(case_id, label, "verify_answer", "unchanged_output", description, run_task,
                lambda country: CAPITALS[country])  # fmt: skip


def retrieval_case(case_id, label, description, *, new_on=(), policy=None):
    def run_task(country, step_on):
        def body():
            query = f"{country} capital"
            found = set(retrieve(query))
            if step_on:
                extra = [PASSAGES[country][2]] if country in new_on else []
                found |= set(retrieve(rephrase(query), extra=extra))
            return sorted(found)

        return task_span(country, body)

    def expected(country):
        return sorted(PASSAGES[country][: 3 if country in new_on else 2])

    case = Case(case_id, label, "retrieve", "repeated_result", description, run_task, expected)
    if policy is not None:
        case.policy = policy
    return case


def cases() -> list[Case]:
    polish_noop = rewriter("polish", lambda draft: draft)
    polish_used = rewriter("polish", lambda draft: draft.replace("New Delhi", "New Delhi, India"))

    def rewrite_case(case_id, label, description, step):
        def run_task(country, step_on):
            return task_span(
                country, lambda: step(CAPITALS[country]) if step_on else CAPITALS[country]
            )

        def expected(country):
            return (
                "New Delhi, India"
                if label == "necessary" and country == "india"
                else CAPITALS[country]
            )

        return Case(case_id, label, "polish", "unchanged_output", description, run_task, expected)

    return [
        check_case("check-never-changes", "redundant",
                   "A verifier that never changes a draft; drafts are always right.",
                   fixes_on={}, wrong=()),
        check_case("check-fixes-held-out-only", "necessary",
                   "A verifier that fixes drafts only for held-out countries.",
                   fixes_on={"india": "New Delhi"}, wrong=("india",)),
        check_case("check-fixes-tuning", "necessary",
                   "A verifier that fixes a tuning draft.",
                   fixes_on={"peru": "Lima"}, wrong=("peru",)),
        check_case("check-required", "necessary",
                   "A compliance check declared required; it never changes a draft.",
                   fixes_on={}, wrong=(), required=True),
        rewrite_case("rewrite-never-changes", "redundant",
                     "A polish step that returns its draft unchanged.", polish_noop),
        rewrite_case("rewrite-changes-held-out", "necessary",
                     "A polish step that changes only a held-out answer.", polish_used),
        retrieval_case("retrieve-second-round-adds-nothing", "redundant",
                       "A rephrased second retrieval that returns only passages already found."),
        retrieval_case("retrieve-second-round-adds-held-out", "necessary",
                       "A second retrieval that finds a new passage only for held-out countries.",
                       new_on=("chile", "ghana")),
        retrieval_case("retrieve-second-round-adds-tuning", "necessary",
                       "A second retrieval that finds a new passage for a tuning country.",
                       new_on=("japan",)),
        retrieval_case("retrieve-not-captured", "redundant",
                       "The redundant second retrieval, with capture switched off.",
                       policy=CapturePolicy(roles=frozenset({"check"}))),
    ]  # fmt: skip


# Running --------------------------------------------------------------------------------


def _trace(case: Case, countries: list[str], step_on: bool, capture: bool):
    answers = {}
    with trace_agent(case.case_id) as trace:
        if capture and case.policy is not None:
            with content_capture(case.policy):
                for country in countries:
                    answers[country] = case.run_task(country, step_on)
        else:
            for country in countries:
                answers[country] = case.run_task(country, step_on)
    return trace, answers


SWITCH = {"file": "agent.json", "pointer": "/step", "from": True, "to": False}
DECLARED = {"effect": "none", "required": False, "compliance": False, "allow_skip": True,
            "switch": SWITCH}  # fmt: skip


def _candidate(case: Case, trace: Any) -> tuple[str, list[str]]:
    """The stage pass's own verdict on the tuning trace, through the public registry."""
    import tempfile

    from agentloop.transformations import default_registry, propose

    if case.rule == "unchanged_output":
        pass_id = "stage.skip_unchanged_check"  # nosec B105 - a pass id, not a password
        request = {**DECLARED, "span_name": case.step, "role": "verifier",
                   "when_skipped": "pass_input_through"}  # fmt: skip
    else:
        pass_id = "stage.skip_redundant_retrieval"  # nosec B105 - a pass id, not a password
        request = {**DECLARED, "span_name": case.step, "role": "retriever", "effect": "read",
                   "rounds": "later", "freshness": "static", "also_skips": ["rephrase"]}  # fmt: skip
    with tempfile.TemporaryDirectory() as repo:
        (Path(repo) / "agent.json").write_text('{"step": true}\n', encoding="utf-8")
        candidate = propose(default_registry(), pass_id, request, repo=repo, trace=trace)
    return candidate["status"], candidate.get("reasons", [])


def evaluate(case: Case) -> dict[str, Any]:
    trace, _ = _trace(case, TUNING, True, capture=True)
    covered = coverage(trace) or {"captured": 0, "skipped": {}}
    steps = [e for e in trace.events if e.name == case.step]
    fingerprinted = sum(1 for e in steps if "agentloop.content" in (e.metadata or {}))
    flagged = any(finding["rule_id"] == case.rule for finding in build_diagnosis(trace)["findings"])
    if flagged:
        detection = "flagged"
    elif fingerprinted < len(steps) or not steps:
        detection = "abstained"  # evidence is missing, so nothing is concluded
    else:
        detection = "not_flagged"
    status, reasons = _candidate(case, trace)
    _, kept = _trace(case, HELD_OUT, True, capture=False)
    _, removed = _trace(case, HELD_OUT, False, capture=False)
    safe = all(removed[c] == kept[c] == case.expected(c) for c in HELD_OUT)
    recommended = status == "proposed" and safe
    return {
        "case": case.case_id,
        "label": case.label,
        "description": case.description,
        "rule": case.rule,
        "detection": detection,
        "candidate": status,
        "candidate_reasons": reasons[:3],
        "held_out_safe_to_remove": safe,
        "recommended_removal": recommended,
        "fingerprinted_steps": fingerprinted,
        "steps": len(steps),
        "captured": covered["captured"],
        "skipped": {k: v for k, v in covered.get("skipped", {}).items() if v},
    }


def _rates(rows, predicted_key, predicted_value):
    positive = [r for r in rows if r["label"] == "redundant"]
    predicted = [r for r in rows if r[predicted_key] == predicted_value]
    hits = [r for r in predicted if r["label"] == "redundant"]
    return {
        "predicted_positive": len(predicted),
        "true_positive": len(hits),
        "false_positive": len(predicted) - len(hits),
        "precision": round(len(hits) / len(predicted), 3) if predicted else None,
        "recall": round(len(hits) / len(positive), 3) if positive else None,
    }


def overhead(repeats: int = 30) -> dict[str, Any]:
    case = next(c for c in cases() if c.case_id == "retrieve-second-round-adds-nothing")
    countries = TUNING + HELD_OUT

    def timed(capture):
        start = time.perf_counter()
        for _ in range(repeats):
            _trace(case, countries, True, capture)
        return (time.perf_counter() - start) / repeats

    timed(True)
    off = min(timed(False) for _ in range(5))
    on = min(timed(True) for _ in range(5))
    steps = 3 * len(countries)  # two retrievals and a rephrase per task
    return {
        "basis": "measured on this machine; varies by machine",
        "run_ms_without_capture": round(off * 1000, 3),
        "run_ms_with_capture": round(on * 1000, 3),
        "per_captured_step_us": round((on - off) / steps * 1e6, 1),
    }


def run_eval(*, with_overhead: bool = True) -> dict[str, Any]:
    rows = [evaluate(case) for case in cases()]
    result = {
        "schema": SCHEMA,
        "tuning_tasks": TUNING,
        "held_out_tasks": HELD_OUT,
        "cases": rows,
        "detection": {
            **_rates(rows, "detection", "flagged"),
            "abstained": sum(1 for r in rows if r["detection"] == "abstained"),
        },
        "candidates": _rates(rows, "candidate", "proposed"),
        "removal": _rates(rows, "recommended_removal", True),
    }
    if with_overhead:
        result["overhead"] = overhead()
    return result


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--out", type=Path)
    args = parser.parse_args(argv)
    result = run_eval()
    text = json.dumps(result, indent=2, ensure_ascii=False) + "\n"
    if args.out:
        args.out.write_text(text, encoding="utf-8", newline="\n")
    print(text, end="")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
