"""Guided runner protocol: one JSON request on stdin, a trace at trace_path."""

import json
import sys

sys.path.insert(0, ".")

import agent  # noqa: E402

from agentloop.content_capture import content_capture  # noqa: E402
from agentloop.tracer import trace_agent  # noqa: E402

request = json.loads(sys.stdin.readline())
workload = agent.SETTINGS["workload"]
with trace_agent(workload) as trace, content_capture():
    trace.metadata["output"] = agent.AGENTS[workload](request["input"])
trace.export_json(request["trace_path"])
