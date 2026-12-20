"""Local, independently scored workloads for the cross-domain benchmark."""

from __future__ import annotations

import ast
import json
import sqlite3
import time
from contextlib import closing, nullcontext
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from agentloop.experiment_types import fingerprint
from agentloop.request_reuse import request_scope, reusable
from agentloop.tracer import current_trace, trace_tool_call
from agentloop.workflow_contract import SCHEMA, capture_observation, evaluate_workflow

FAMILIES = ("repository", "retrieval", "tool_graph", "classifier", "stateful")
PARTITIONS = {"development": 2, "selection": 2, "held_out": 4}
SYMBOLS = {
    "AgentTrace": "tracer.py",
    "Session": "optimization_session.py",
    "AcceptanceContract": "acceptance.py",
    "ResourceSample": "resource_profile.py",
    "ContentionScenario": "contention.py",
    "ToolScheduler": "tool_scheduling.py",
    "ModelRouter": "model_routing.py",
    "BatchConstraints": "batch_experiments.py",
    "CanaryLimits": "promotion_types.py",
    "ApplicationRollout": "application_rollout.py",
    "TraceValidationError": "schema.py",
    "ResourceGuard": "resource_effects.py",
}


@dataclass(frozen=True)
class Case:
    name: str
    family: str
    partition: str
    payload: dict[str, Any]
    expected: Any


def cases():
    rows = []
    for family in FAMILIES:
        cursor = 0
        for split, (partition, size) in enumerate(PARTITIONS.items()):
            for index in range(size):
                number = cursor + index
                if family == "repository":
                    pool = list(SYMBOLS)[split * 4 : split * 4 + 4]
                    items = pool[index:] + pool[:index]
                    queries = [items[position] for position in (0, 0, 1, 2, 0, 3, 1, 2, 3)]
                    expected = ["agentloop/" + SYMBOLS[name] for name in queries]
                    payload = {"queries": queries}
                elif family == "retrieval":
                    keys = [number * 6 + step for step in range(5)]
                    codes = [keys[position] for position in (0, 0, 1, 2, 3, 0, 1, 4, 3)]
                    payload = {"queries": [f"topic-{code:02d}" for code in codes]}
                    expected = [f"fact-{code:02d}" for code in codes]
                elif family == "tool_graph":
                    items = [number * 5 + offset for offset in (0, 0, 1, 2, 1, 3)]
                    payload = {"items": items}
                    expected = [value**2 + 1 for value in items]
                elif family == "classifier":
                    labels = [1, -1, 1, 1, -1, -1] * (4 + number)
                    # The sign is guaranteed by construction and scored independently.
                    payload = {"rows": [
                        " ".join([str(sign * (number + 7)), "1", "-2"] * 60) for sign in labels
                    ]}  # fmt: skip
                    expected = labels
                else:
                    payload = {"starting_balance": 50 + number, "credit": 3 + number}
                    expected = "confirmed"
                rows.append(
                    Case(f"{family}-{partition}-{index + 1}", family, partition, payload, expected)
                )
            cursor += size
    return rows


def inputs(repository: Path):
    source = {}
    for relative in sorted(set(SYMBOLS.values())):
        label = f"agentloop/{relative}"
        source[label] = (repository / label).read_text(encoding="utf-8")
    documents = "\n".join(json.dumps({
        "topic": f"topic-{index:02d}", "id": f"fact-{index:02d}",
        "body": " ".join(f"attribute-{index}-{word}" for word in range(180)),
    }) for index in range(48))  # fmt: skip
    return source, documents


def _tool(name, function, argument):
    context = trace_tool_call(name) if current_trace() is not None else nullcontext()
    with context:
        return function(argument)


def _lookup(queries, fetch, variant, scope):
    if variant == "harmful":
        return [_tool("lookup", fetch, query) for query in queries[:-1]]
    if variant == "cached":
        adapter = reusable(tool="read-fixture", version="v1", effect="read")(fetch)
        with request_scope(scope, auth_scope="fixture"):
            return [adapter(query) for query in queries]
    if variant == "static":
        before, result = None, None
        values = []
        for query in queries:
            if query != before:
                result = _tool("lookup", fetch, query)
                before = query
            values.append(result)
        return values
    return [_tool("lookup", fetch, query) for query in queries]


def _repository(case, variant, sources):
    def definitions(text):
        return {node.name for node in ast.parse(text).body if isinstance(node, ast.ClassDef)}

    if variant in {"manual", "indexed"}:
        index = {}
        for path, text in sources.items():
            for name in definitions(text):
                index.setdefault(name, path)
        return [index.get(name) for name in case.payload["queries"]]

    def locate(symbol):
        for path, content in sources.items():
            if symbol in definitions(content):
                return path
        return None

    return _lookup(case.payload["queries"], locate, variant, case.name)


def _retrieval(case, variant, corpus):
    def records():
        return (json.loads(line) for line in corpus.splitlines())

    if variant in {"manual", "indexed"}:
        by_topic = {row["topic"]: row["id"] for row in records()}
        return [by_topic.get(topic) for topic in case.payload["queries"]]

    def find(topic):
        return next((row["id"] for row in records() if row["topic"] == topic), None)

    return _lookup(case.payload["queries"], find, variant, case.name)


def tool_graph():
    """Compile a real LangGraph with local-only tools and telemetry disabled."""
    from langgraph.graph import END, START, StateGraph
    from langsmith import tracing_context
    from typing_extensions import TypedDict

    class GraphState(TypedDict):
        items: list[int]
        collected: list[int]
        output: list[int]

    def make(variant):
        def read(value):
            time.sleep(0.001)  # fixed local service wait, without contacting any provider
            return value * value + 1

        adapter = reusable(tool="catalog-read", version="fixture-v1", effect="read")(read)

        def lookup_unique(items):
            values = {item: _tool("catalog-read", read, item) for item in dict.fromkeys(items)}
            return [values[item] for item in items]

        def collect(state):
            items = state["items"]
            if variant in ("indexed", "manual"):
                result = lookup_unique(items)
            elif variant == "cached":
                result = [adapter(item) for item in items]
            else:
                result = _lookup(items, read, variant, "tool-graph")
            return {"collected": result}

        def audit(state):
            if variant in ("indexed", "manual"):
                return {"output": state["collected"]}
            items = state["items"]
            if variant == "cached":
                result = [adapter(item) for item in items]
            else:
                result = _lookup(items, read, variant, "tool-graph")
            if result != state["collected"]:
                raise ValueError("local graph reads disagree")
            return {"output": result}

        return (StateGraph(GraphState).add_node("collect", collect).add_node("audit", audit)
                .add_edge(START, "collect").add_edge("collect", "audit")
                .add_edge("audit", END).compile())  # fmt: skip

    apps = {
        name: make(name)
        for name in ("baseline", "static", "manual", "cached", "indexed", "harmful")
    }

    def run(case, variant):
        with tracing_context(enabled=False), request_scope(case.name, auth_scope="fixture"):
            return apps[variant].invoke({"items": case.payload["items"]})["output"]

    return run


def _classifier(case, variant):
    def classify(row):
        features = [int(value) for value in row.split()]
        score = sum(features)  # a fixed local linear classifier
        return 1 if score >= 0 else -1

    queries = case.payload["rows"]
    if variant in ("manual", "indexed"):
        scores = {row: classify(row) for row in dict.fromkeys(queries)}
        return [scores[row] for row in queries]
    return _lookup(queries, classify, variant, case.name)


def _stateful(case, variant):
    balance, amount = case.payload["starting_balance"], case.payload["credit"]
    with closing(sqlite3.connect(":memory:")) as connection:
        connection.executescript("""
            CREATE TABLE balance (value INTEGER NOT NULL);
            CREATE TABLE audit (kind TEXT NOT NULL);
            CREATE TRIGGER write_audit AFTER UPDATE ON balance
            BEGIN INSERT INTO audit VALUES ('write'); END;
        """)
        connection.execute("INSERT INTO balance VALUES (?)", (balance,))
        initial = connection.execute("SELECT value FROM balance").fetchone()[0]
        before = capture_observation(
            {"state": {"balance": initial}, "effects": [], "completed": None}, phase="before"
        )
        connection.execute("INSERT INTO audit VALUES ('approval')")
        if variant in ("baseline", "static"):
            # A legacy business check repeats the transaction-local read.
            left = connection.execute("SELECT value FROM balance").fetchone()[0]
            right = (
                connection.execute("SELECT value FROM balance").fetchone()[0]
                if variant == "baseline"
                else initial
            )
            if left != right:
                raise ValueError("transaction-local state differs")
        if variant in ("manual", "indexed"):
            connection.execute(
                "UPDATE balance SET value = value + ? WHERE value = ?", (amount, initial)
            )
        else:
            connection.execute("UPDATE balance SET value = value + ?", (amount,))
        if variant == "harmful":
            connection.execute("UPDATE balance SET value = value")
        connection.commit()
        after = capture_observation({
            "state": {"balance": connection.execute("SELECT value FROM balance").fetchone()[0]},
            "effects": [{"kind": kind, "target": "balance", "scope": "fixture"}
                        for (kind,) in connection.execute("SELECT kind FROM audit ORDER BY rowid")],
            "completed": True,
        }, phase="after")  # fmt: skip
    contract = {
        "schema": SCHEMA,
        "group": case.name,
        "initial": {"balance": balance},
        "final": {"balance": balance + amount},
        "effects": [{"id": kind, "kind": kind, "target": "balance", "scope": "fixture", "min": 1, "max": 1}
                    for kind in ("approval", "write")],
        "order": [["approval", "write"]],
    }  # fmt: skip
    evidence = evaluate_workflow(
        contract, before, after, completed=True, output_scored=True,
        attempt=case.name, observer="fixture:sqlite", observer_sha256=fingerprint("sqlite-audit-v1"),
    )  # fmt: skip
    return "confirmed", evidence


def dispatch(case, variant, sources, corpus, graph):
    if case.family == "repository":
        return _repository(case, variant, sources), None
    if case.family == "retrieval":
        return _retrieval(case, variant, corpus), None
    if case.family == "tool_graph":
        return graph(case, variant), None
    if case.family == "classifier":
        return _classifier(case, variant), None
    return _stateful(case, variant)
