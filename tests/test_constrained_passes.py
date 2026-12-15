import json
import sys

import pytest

from agentloop.constrained_passes import BATCH_ADAPTER, BATCH_PASS, ROUTE_ADAPTER, ROUTE_PASS
from agentloop.events import AgentEvent
from agentloop.execution_ir import EFFECTS_KEY
from agentloop.optimization_session import _requests
from agentloop.tracer import AgentTrace
from agentloop.transformations import conflicts, default_registry, execute_candidate, propose
from tests.session_fixture import git
from tests.test_plan_passes import SCHEDULE, tools_trace

AT = "2026-01-01T00:00:00Z"


def _event(trace, span, name, *, parent=None, model=None, metadata=None):
    event = AgentEvent(
        span, trace.run_id, "model_call" if model else "tool_call", name, AT, AT, 1,
        parent_id=parent, model=model, metadata=metadata or {},
    )  # fmt: skip
    trace.add_event(event)
    return event


def batch_trace():
    trace = AgentTrace("read-catalog", run_id="fixture-read")
    _event(trace, "request", "collect", model="local")
    for index in range(5):
        _event(
            trace, f"lookup-{index}", "lookup", parent="request",
            metadata={
                "depends_on": [],
                EFFECTS_KEY: {
                    "effect": "read", "idempotent": True, "reads": ["catalog"],
                    "authorization_scope": "tenant-a", "freshness_scope": "catalog-v1",
                },
            },
        )  # fmt: skip
    return trace


def batch_request():
    return {
        "adapter": BATCH_ADAPTER,
        "span_name": "lookup",
        "switch": {"file": "agent.json", "pointer": "/batch/size", "from": 1, "to": 4},
        "constraints": {"provider_max_items": 4, "provider_max_payload_bytes": 4096,
                        "provider_ref": "synthetic-inventory"},
        "on_item_failure": "fail_task",
    }  # fmt: skip


def route_trace():
    trace = AgentTrace("answering", run_id="fixture-answer")
    _event(
        trace, "answer", "answer-text", model="model-original",
        metadata={"provider": "local", "route_branch": "answers"},
    )  # fmt: skip
    return trace


def route_request():
    original, candidate = ({"provider": "local", "model": model}
                           for model in ("model-original", "model-small"))  # fmt: skip
    before = {
        "route_id": "answer-route", "version": "v1", "branch_id": "answers", "quality_ref": "review-v1",
        "original": original, "target": original, "allowlist": [original, candidate],
    }  # fmt: skip
    after = {
        **before, "target": candidate, "fallbacks": [original], "fallback_on": ["unavailable"],
        "on_unsupported": "original",
    }  # fmt: skip
    return {
        "adapter": ROUTE_ADAPTER,
        "span_name": "answer-text",
        "switch": {"file": "agent.json", "pointer": "/route", "from": before, "to": after},
        "quality_floor": 1,
        "budget_usd": 0.025,
        "models": [
            {
                "identity": identity,
                "available": True,
                "max_attempt_cost_usd": cost,
                "capabilities": {"reference": identity["model"], "context_window": 4096},
            }
            for identity, cost in ((original, 0.02), (candidate, 0.004))
        ],
        "quality": {
            "reference": "review-v1",
            "basis": "host_independent",
            "branch_id": "answers",
            "original": original,
            "target": candidate,
            "scorer_sha256": "f" * 64,
            "cases": [
                {
                    "id": name,
                    "baseline_complete": True,
                    "candidate_complete": True,
                    "baseline_score": 1,
                    "candidate_score": 1,
                }
                for name in ("a", "b")
            ],  # fmt: skip
        },
    }


@pytest.fixture
def repo(tmp_path):
    config = {
        "batch": {"size": 1},
        "route": route_request()["switch"]["from"],
        "tools": {"max_concurrency": 1},
    }
    (tmp_path / "agent.json").write_text(json.dumps(config), encoding="utf-8")
    return tmp_path


def test_native_candidates_edit_only_reviewed_config_and_conflict_when_combined(repo):
    registry = default_registry()
    original = (repo / "agent.json").read_bytes()
    batch = propose(registry, BATCH_PASS, batch_request(), repo=repo, trace=batch_trace())
    assert batch["status"] == "proposed", batch
    assert batch["evidence"]["group_item_counts"] == {"request": 5}
    assert json.loads(batch["_after"]["agent.json"])["batch"] == {"size": 4}
    trace = route_trace()
    route = propose(registry, ROUTE_PASS, route_request(), repo=repo, trace=trace)
    assert route["status"] == "proposed", route
    assert route["evidence"]["max_total_attempt_cost_usd"] == pytest.approx(0.024)
    assert route["evidence"]["measured"] is None
    assert json.loads(route["_after"]["agent.json"])["route"]["target"]["model"] == "model-small"
    assert route == propose(registry, ROUTE_PASS, route_request(), repo=repo, trace=trace)
    assert len(conflicts([batch, route])) == 1
    assert (repo / "agent.json").read_bytes() == original


@pytest.mark.parametrize(
    ("case", "reason"),
    [
        ("authorization", "mixed authorization"),
        ("stale", "mixed authorization"),
        ("dependent", "declared independence"),
        ("failed", "present and completed"),
        ("write", "read-only leaf"),
        ("item_cap", "adapter limits"),
        ("payload_cap", "payload bounds"),
        ("counter", "exact counter"),
    ],
)
def test_batch_abstains_if_item_or_provider_scope_is_ambiguous(repo, case, reason):
    trace, request = batch_trace(), batch_request()
    event = trace.events[-1]
    if case == "authorization":
        event.metadata[EFFECTS_KEY]["authorization_scope"] = "tenant-b"
    elif case == "stale":
        event.metadata[EFFECTS_KEY]["freshness_scope"] = "catalog-v2"
    elif case == "dependent":
        event.metadata["depends_on"] = ["lookup-0"]
    elif case == "failed":
        event.status = "error"
    elif case == "write":
        event.metadata[EFFECTS_KEY].update(effect="write", writes=["catalog"])
    elif case == "item_cap":
        request["constraints"]["provider_max_items"] = 2
    elif case == "payload_cap":
        request["constraints"]["provider_max_payload_bytes"] = 400_000_000
    else:
        request["constraints"]["provider_max_input_tokens"] = 20
    result = propose(default_registry(), BATCH_PASS, request, repo=repo, trace=trace)
    assert result["status"] == "abstained"
    assert reason in " ".join(result["reasons"])
    assert "_after" not in result


@pytest.mark.parametrize(
    ("case", "reason"),
    [
        ("downgrade", "below its floor"),
        ("mismatch", "must bind"),
        ("capability", "below the original"),
        ("no_fallback", "only fallback"),
        ("unavailable", "unavailable"),
        ("unknown_cost", "is unknown"),
        ("budget", "budget must cover"),
        ("branch", "original provider, model and branch"),
    ],
)
def test_route_abstains_on_downgrade_or_missing_safe_escalation(repo, case, reason):
    trace, request = route_trace(), route_request()
    if case == "downgrade":
        request["quality"]["cases"][1]["candidate_score"] = 0.7
    elif case == "mismatch":
        request["quality"]["target"] = request["quality"]["original"]
    elif case == "capability":
        request["models"][1]["capabilities"]["context_window"] = 128
    elif case == "no_fallback":
        request["switch"]["to"]["fallbacks"] = []
    elif case == "unavailable":
        request["models"][0]["available"] = False
    elif case == "unknown_cost":
        request["models"][1]["max_attempt_cost_usd"] = None
    elif case == "budget":
        request["budget_usd"] = 0.01
    else:
        trace.events[0].metadata["route_branch"] = "other-branch"
    result = propose(default_registry(), ROUTE_PASS, request, repo=repo, trace=trace)
    assert result["status"] == "abstained"
    assert reason in " ".join(result["reasons"])
    assert "_after" not in result


def test_resource_ceiling_is_a_genuine_admission_bound(repo):
    limits = {
        "reservation_ref": "worker-reservation",
        "pools": {"cpu": 4, "provider": 3},
        "per_tool": {"weather": {"cpu": 2}, "news": {"provider": 1}, "traffic": {"cpu": 1}},
    }
    request = {**SCHEDULE, "resource_limits": limits}
    trace = tools_trace()
    refused = propose(
        default_registry(), "schedule.concurrent_tools", request, repo=repo, trace=trace
    )
    assert (
        refused["status"] == "abstained"
        and "capacity limits concurrency to 2" in refused["reasons"][0]
    )
    request["switch"] = {**request["switch"], "to": 2}
    candidate = propose(
        default_registry(), "schedule.concurrent_tools", request, repo=repo, trace=trace
    )
    assert candidate["status"] == "proposed"
    assert candidate["evidence"]["resource_capacity"]["ceilings_by_pool"] == {
        "cpu": 2,
        "provider": 3,
    }
    limits["per_tool"].pop("traffic")
    refused = propose(
        default_registry(), "schedule.concurrent_tools", request, repo=repo, trace=trace
    )
    assert refused["status"] == "abstained" and "every declared tool" in refused["reasons"][0]


def test_route_is_replayed_in_a_temporary_worktree_without_applying_to_checkout(repo):
    git(repo, "init", "-q")
    git(repo, "config", "user.name", "AgentLoop Test")
    git(repo, "config", "user.email", "test@example.invalid")
    git(repo, "config", "core.autocrlf", "false")
    git(repo, "add", "agent.json")
    git(repo, "commit", "-qm", "fixture")
    before = (repo / "agent.json").read_bytes()
    trace = route_trace()
    candidate = propose(default_registry(), ROUTE_PASS, route_request(), repo=repo, trace=trace)
    argv = [
        sys.executable,
        "-c",
        "import json; from pathlib import Path; "
        "assert json.loads(Path('agent.json').read_text())['route']['target']['model'] == 'model-small'",
    ]
    result = execute_candidate(candidate, repo=repo, trace=trace, validation=argv,
                               allow_execution=True)  # fmt: skip
    assert result["validation_passed"] and not result["verified_improvement"], result
    assert (repo / "agent.json").read_bytes() == before
    assert git(repo, "status", "--porcelain") == ""


def test_route_budget_includes_fallback_without_floating_point_boundary_roundoff(repo):
    request = route_request()
    request["models"][0]["max_attempt_cost_usd"] = 0.2
    request["models"][1]["max_attempt_cost_usd"] = 0.1
    request["budget_usd"] = 0.3
    candidate = propose(default_registry(), ROUTE_PASS, request, repo=repo, trace=route_trace())
    assert candidate["status"] == "proposed"
    assert candidate["evidence"]["max_total_attempt_cost_usd"] == 0.3


@pytest.mark.parametrize(
    "pass_id,factory", [(BATCH_PASS, batch_request), (ROUTE_PASS, route_request)]
)
def test_session_requests_keep_the_finding_binding(pass_id, factory):
    finding = {"rule_id": "sample", "finding_id": "finding-1", "affected_spans": ["span"],
               "observations": {}}  # fmt: skip
    request = factory()
    assert _requests(pass_id, finding, {"passes": {pass_id: request}}) == [
        {**request, "finding": finding}
    ]
