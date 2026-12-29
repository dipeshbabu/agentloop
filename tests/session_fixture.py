"""A minimally instrumented agent and session config for optimization-session tests.

Each task repeats a pure lookup. The generated runner uses a synthetic
clock so the cache and verifier fixtures charge only work actually executed.
"""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

import agentloop

# Imported only inside a fresh fixture process. Redirect the tracer's clock
# locally so subprocess deadlines and the session budget still use real time.
FIXTURE_CLOCK = '''"""A deterministic service clock for the test agent."""
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

from agentloop import tracer

_start = datetime.now(timezone.utc)
_elapsed_ms = 0


def advance(milliseconds):
    global _elapsed_ms
    trace = tracer.current_trace()
    trace.metadata.update(synthetic=True, timing_basis="fixture_clock")
    _elapsed_ms += milliseconds


tracer.time = SimpleNamespace(perf_counter=lambda: _elapsed_ms / 1000)
tracer.utc_now_iso = lambda: (_start + timedelta(milliseconds=_elapsed_ms)).isoformat()
'''

AGENT = '''"""Answers questions about capitals."""

from agentloop.decorators import traceable
from fixture_clock import advance

CAPITALS = {
    "france": "Paris", "japan": "Tokyo", "peru": "Lima", "kenya": "Nairobi",
    "chile": "Santiago", "egypt": "Cairo", "india": "New Delhi", "spain": "Madrid",
}


@traceable(capture_source=True)
def lookup(country):
    advance(40)
    return CAPITALS[country]


def answer(countries):
    return ", ".join(lookup(country) for country in countries)
'''

RUNNER = '''"""Guided runner protocol: a JSON request on stdin, a trace at trace_path."""

import json
import sys

sys.path.insert(0, "app")

import agent  # noqa: E402

from agentloop.tracer import trace_agent  # noqa: E402

request = json.loads(sys.stdin.readline())
with trace_agent("capitals") as trace:
    trace.metadata["output"] = agent.answer(request["input"])
trace.export_json(request["trace_path"])
'''

QUESTIONS = {
    "t1": ["france", "france", "japan", "france", "japan"],
    "t2": ["peru", "peru", "peru", "kenya", "kenya"],
    "t3": ["chile", "egypt", "chile", "egypt", "chile"],
    "h1": ["india", "india", "spain", "india", "spain"],
    "h2": ["france", "peru", "france", "peru", "france"],
    "h3": ["japan", "japan", "japan", "japan", "kenya"],
    "h4": ["spain", "chile", "spain", "chile", "spain"],
    "h5": ["egypt", "egypt", "india", "india", "egypt"],
    "h6": ["kenya", "france", "kenya", "france", "kenya"],
}
CAPITALS = {
    "france": "Paris", "japan": "Tokyo", "peru": "Lima", "kenya": "Nairobi",
    "chile": "Santiago", "egypt": "Cairo", "india": "New Delhi", "spain": "Madrid",
}  # fmt: skip


def git(repo: Path, *args: str) -> str:
    return subprocess.run(  # nosec B603 B607 - fixed git argv in tests
        ["git", *args], cwd=repo, check=True, capture_output=True, text=True
    ).stdout


VERIFYING_AGENT = '''"""Drafts an answer from a table, then checks it with a slow verifier stage."""

import json
import pathlib

from agentloop.content_fingerprints import record_content
from agentloop.tracer import trace_model_call
from fixture_clock import advance

STAGES = json.loads((pathlib.Path(__file__).parent / "agent.json").read_text())["stages"]
TRUTH = {
    "france": "Paris", "japan": "Tokyo", "peru": "Lima", "kenya": "Nairobi",
    "chile": "Santiago", "egypt": "Cairo", "india": "New Delhi", "spain": "Madrid",
}
DRAFTS = dict(TRUTH)  # DRAFT_ERRORS


def verify(draft, countries):
    with trace_model_call("verify_answer", model="checker"):
        advance(50)
        checked = ", ".join(TRUTH[country] for country in countries)
        record_content(input=draft, output=checked)
    return checked


def answer(countries):
    advance(1)
    draft = ", ".join(DRAFTS[country] for country in countries)
    return verify(draft, countries) if STAGES["verify"] else draft
'''

VERIFY_STAGE = {
    "span_name": "verify_answer",
    "switch": {"file": "app/agent.json", "pointer": "/stages/verify", "from": True, "to": False},
    "role": "verifier",
    "effect": "none",
    "required": False,
    "compliance": False,
    "allow_skip": True,
    "when_skipped": "pass_input_through",
}


def verifying(root: Path, *, needed: bool, **config_overrides) -> Path:
    """A session over the verifying agent; ``needed`` makes drafts wrong on held-out tasks only."""
    agent = VERIFYING_AGENT
    if needed:  # India appears only in held-out tasks h1 and h5
        agent = agent.replace("# DRAFT_ERRORS", '\nDRAFTS["india"] = "Mumbai"')
    config = {"effects": {}, "passes": {"stage.skip_unchanged_check": [VERIFY_STAGE]},
              **config_overrides}  # fmt: skip
    files = {"app/agent.json": json.dumps({"stages": {"verify": True}}, indent=2) + "\n"}
    return build(root, agent=agent, files=files, **config)


SCHEDULING_AGENT = '''"""Run real scheduler callbacks against a synthetic fixed-latency service."""

import json
import pathlib
from datetime import datetime, timedelta
from threading import Barrier

from agentloop.harness import Harness, HarnessConfig
from agentloop.scheduling_types import ScheduleConfig, ToolCall
from agentloop.tool_scheduling import ToolScheduler, scheduling_policy
from agentloop.tracer import current_trace, record_tool_call

SETTINGS = json.loads((pathlib.Path(__file__).parent / "agent.json").read_text())["tools"]
CAPITALS = {
    "france": "Paris", "japan": "Tokyo", "peru": "Lima", "kenya": "Nairobi",
    "chile": "Santiago", "egypt": "Cairo", "india": "New Delhi", "spain": "Madrid",
}
DECLARED = {"depends_on": [], "parallel_safe": True, "agentloop.effects": {"effect": "read", "reads": ["capitals"]}}
SERVICE_MS = 40


def answer(countries):
    config = ScheduleConfig("tools", "1", "tools", max_concurrency=SETTINGS["max_concurrency"])
    run = Harness(HarnessConfig(mode="enforce", policies=(scheduling_policy(config),))).start_run()
    trace = current_trace()
    trace.metadata.update(synthetic=True, timing_basis="fixture_clock")
    start = clock = datetime.fromisoformat(trace.started_at)
    cursor = None

    def advance():
        nonlocal clock
        clock += timedelta(milliseconds=SERVICE_MS)

    # The fixture has five calls and either one or five workers. Advance once
    # per rendezvous. A serial implementation cannot pass the five-worker barrier.
    service = Barrier(config.max_concurrency, action=advance, timeout=10)

    def lookup(country):
        def invoke(context):
            nonlocal cursor
            began = clock
            if SETTINGS["shared_cursor"]:
                cursor = country
            service.wait()
            record_tool_call("lookup_capital", started_at=began.isoformat(), ended_at=clock.isoformat(),
                             duration_ms=SERVICE_MS, metadata=dict(DECLARED))
            return CAPITALS[cursor if SETTINGS["shared_cursor"] else country]

        return invoke

    calls = [ToolCall(f"call{i}", lookup(c), depends_on=(), reads=("capitals",), writes=(),
                      concurrent=True, effect="read_only") for i, c in enumerate(countries)]
    result = ToolScheduler(run, config=config).execute(calls)
    if not result.completed:
        raise RuntimeError("scheduled lookups failed to complete")
    trace.ended_at = clock.isoformat()
    trace.elapsed_ms = (clock - start).total_seconds() * 1000
    return ", ".join(outcome.value for outcome in result.outcomes)
'''

SCHEDULE_SETTINGS = {
    "adapter": "agentloop.tool_scheduling.ToolScheduler",
    "tools": ["lookup_capital"],
    "switch": {"file": "app/agent.json", "pointer": "/tools/max_concurrency", "from": 1, "to": 5},
    "on_error": "stop",
    "result_order": "serial",
    "rate_limit": {"max_concurrent_calls": 8},
}


def scheduling(root: Path, *, racy: bool, **config_overrides) -> Path:
    """A session over the scheduling agent; ``racy`` hides shared state behind a read declaration."""
    config = {"effects": {}, "passes": {"schedule.concurrent_tools": SCHEDULE_SETTINGS},
              **config_overrides}  # fmt: skip
    settings = {"tools": {"max_concurrency": 1, "shared_cursor": racy}}
    files = {"app/agent.json": json.dumps(settings, indent=2) + "\n"}
    return build(root, agent=SCHEDULING_AGENT, files=files, **config)


RETRYING_AGENT = '''"""Drafts a structured answer; the first two drafts fail schema validation."""

from agentloop.tracer import trace_model_call, trace_retry

CAPITALS = {
    "france": "Paris", "japan": "Tokyo", "peru": "Lima", "kenya": "Nairobi",
    "chile": "Santiago", "egypt": "Cairo", "india": "New Delhi", "spain": "Madrid",
}
DECLARED = {"retry_reason": "invalid_output_schema",
            "agentloop.effects": {"effect": "none", "idempotent": True}}


def answer(countries):
    for attempt in range(3):
        if attempt:
            with trace_retry("draft_retry", metadata={"retry_reason": "invalid_output_schema"}):
                pass
        try:
            with trace_model_call("draft", model="writer", metadata=dict(DECLARED)):
                if attempt < 2:
                    raise ValueError("draft did not match the schema")
                return ", ".join(CAPITALS[country] for country in countries)
        except ValueError:
            continue
'''

SHADOW_SETTINGS = {
    "adapter": "agentloop.loop_guards.loop_guard_policy",
    "mode": "shadow",
    "switch": {"file": "app/agent.json", "pointer": "/guard", "from": None},
}


def retrying(root: Path, **config_overrides) -> Path:
    """A session over an agent whose drafts fail schema validation twice per task."""
    config = {"effects": {}, "passes": {"retry.shadow_limits": SHADOW_SETTINGS},
              **config_overrides}  # fmt: skip
    files = {"app/agent.json": json.dumps({"guard": None}, indent=2) + "\n"}
    return build(root, agent=RETRYING_AGENT, files=files, **config)


def build(root: Path, *, agent: str = AGENT, files: dict[str, str] | None = None,
          **config_overrides) -> Path:  # fmt: skip
    """Write the agent repo, workload and config under ``root``; return the config path."""
    repo = root / "repo"
    (repo / "app").mkdir(parents=True)
    (repo / "app/agent.py").write_text(agent, encoding="utf-8", newline="\n")
    (repo / "app/fixture_clock.py").write_text(FIXTURE_CLOCK, encoding="utf-8", newline="\n")
    for name, text in (files or {}).items():
        (repo / name).write_text(text, encoding="utf-8", newline="\n")
    (repo / "runner.py").write_text(RUNNER, encoding="utf-8", newline="\n")
    git(repo, "init", "-q")
    git(repo, "config", "user.email", "test@example.invalid")
    git(repo, "config", "user.name", "Test")
    git(repo, "config", "core.autocrlf", "false")
    git(repo, "add", ".")
    git(repo, "commit", "-q", "-m", "agent")
    tasks = [
        {"id": task, "input": countries,
         "expected": ", ".join(CAPITALS[c] for c in countries), "scorer": {"type": "exact_match"}}
        for task, countries in QUESTIONS.items()
    ]  # fmt: skip
    (root / "tasks.json").write_text(
        json.dumps({"schema_version": "1.0", "name": "capitals", "tasks": tasks}), encoding="utf-8"
    )
    config = {
        "schema": "agentloop.session_config/v1",
        "repo": "repo",
        "workload": "tasks.json",
        "tuning": ["t1", "t2", "t3"],
        "held_out": ["h1", "h2", "h3", "h4", "h5", "h6"],
        "runner": ["{python}", "runner.py"],
        "objective": "runtime_ms",
        "effects": {"app/agent.py:lookup": {"effect": "none", "deterministic": True}},
        "passes": {
            "ast.memoize_pure_function": {
                "cache": {"maxsize": 128, "scope": "process", "freshness": "static"},
                "arguments": "hashable",
                "returns": "immutable",
            }
        },
        "acceptance": {
            "min_improvement_pct": 20.0,
            "min_quality": 1.0,
            "repetitions": 2,
            "min_tasks": 5,
        },  # fmt: skip
        "budget": {"max_attempts": 200, "max_elapsed_s": 900},
        "timeout_s": 60,
        # The runner imports this checkout's agentloop, whatever version is installed.
        "env": {"PYTHONPATH": str(Path(agentloop.__file__).resolve().parent.parent)},
    }
    config.update(config_overrides)
    path = root / "session.config.json"
    path.write_text(json.dumps(config, indent=2), encoding="utf-8")
    return path
