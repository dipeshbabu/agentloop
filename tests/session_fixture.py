"""A minimally instrumented agent and session config for optimization-session tests.

The agent repeats a slow, pure lookup inside each task. Nothing in it was
written for AgentLoop's optimizer: one ``@traceable`` decorator, and a runner
that speaks the guided runner protocol.
"""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

import agentloop

AGENT = '''"""Answers questions about capitals."""

import time

from agentloop.decorators import traceable

CAPITALS = {
    "france": "Paris", "japan": "Tokyo", "peru": "Lima", "kenya": "Nairobi",
    "chile": "Santiago", "egypt": "Cairo", "india": "New Delhi", "spain": "Madrid",
}


@traceable(capture_source=True)
def lookup(country):
    time.sleep(DELAY)
    return CAPITALS[country]


DELAY = 0.04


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
import time

from agentloop.content_fingerprints import record_content
from agentloop.tracer import trace_model_call

STAGES = json.loads((pathlib.Path(__file__).parent / "agent.json").read_text())["stages"]
TRUTH = {
    "france": "Paris", "japan": "Tokyo", "peru": "Lima", "kenya": "Nairobi",
    "chile": "Santiago", "egypt": "Cairo", "india": "New Delhi", "spain": "Madrid",
}
DRAFTS = dict(TRUTH)  # DRAFT_ERRORS


def verify(draft, countries):
    with trace_model_call("verify_answer", model="checker"):
        time.sleep(0.05)
        checked = ", ".join(TRUTH[country] for country in countries)
        record_content(input=draft, output=checked)
    return checked


def answer(countries):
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


def build(root: Path, *, agent: str = AGENT, files: dict[str, str] | None = None,
          **config_overrides) -> Path:  # fmt: skip
    """Write the agent repo, workload and config under ``root``; return the config path."""
    repo = root / "repo"
    (repo / "app").mkdir(parents=True)
    (repo / "app/agent.py").write_text(agent, encoding="utf-8", newline="\n")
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
