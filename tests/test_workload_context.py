from __future__ import annotations

import copy
import json
import shutil

import pytest

from agentloop.events import AgentEvent
from agentloop.execution_ir import EFFECTS_KEY
from agentloop.optimization_session import Session
from agentloop.tracer import AgentTrace
from agentloop.transformations import _receipt, default_registry, propose
from agentloop.workload_context import (
    SCHEMA,
    ContextVersions,
    ProjectScope,
    WorkloadContextError,
    freeze_session_context,
    freeze_workload_context,
)
from tests.session_fixture import build

VERSIONS = ContextVersions("private-revision", "private-model", "private-framework")


def _trace():
    trace = AgentTrace(
        "private-agent",
        run_id="private-run",
        metadata={"quality": 0.99, "output": "private-output"},
    )
    trace.add_event(
        AgentEvent(
            event_id="private-span",
            run_id=trace.run_id,
            event_type="model_call",
            name="private-lookup",
            started_at="2026-01-01T00:00:00+00:00",
            ended_at="2026-01-01T00:00:01+00:00",
            duration_ms=1000,
            input_tokens=127,
            output_tokens=317,
            token_provenance="provider",
            input_text="private-prompt",
            output_text="private-span-output",
            metadata={
                EFFECTS_KEY: {"effect": "read", "reads": ["private-state-key"]},
                "agentloop.content": {"sha256": "private-fingerprint"},
            },
        )
    )
    trace.add_event(
        AgentEvent(
            event_id="private-span2",
            run_id=trace.run_id,
            event_type="tool_call",
            name="private-other",
            parent_id="private-span",
            started_at="2026-01-01T00:00:02+00:00",
            ended_at="",
            duration_ms=0,
            metadata={"irrelevant": "private-annotation"},
        )
    )
    trace.elapsed_ms = 1001
    return trace


def _snapshot(scope, *, trace=None, **kwargs):
    options = {"versions": VERSIONS, "source_phase": "baseline", "task_role": "retrieval", **kwargs}
    return freeze_workload_context(trace if trace is not None else _trace(), scope=scope, **options)


def _proposal(tmp_path, *, expected=1):
    (tmp_path / "local-config.json").write_text('{"retries": 1}', encoding="utf-8")
    return propose(
        default_registry(),
        "config.json_set",
        {
            "file": "local-config.json",
            "pointer": "/retries",
            "expected": expected,
            "value": 2,
        },
        repo=tmp_path,
    )


def test_baseline_structure_and_roles_are_minimized_and_deterministic(tmp_path):
    scope = ProjectScope()
    candidate = _proposal(tmp_path)
    trace = _trace()
    kwargs = {
        "trace": trace,
        "candidates": [candidate],
        "roles": {
            "private-lookup": {"role": "retrieve", "required": True},
        },
    }
    context = _snapshot(scope, **kwargs)
    result = context.features(scope)
    assert result == _snapshot(scope, **kwargs).features(scope)
    assert result["schema"] == SCHEMA
    assert result["structure"]["operation_kind_buckets"] == {"model": 1, "tool": 1}
    assert result["structure"]["edge_kind_buckets"] == {"contains": 1}
    assert result["structure"]["effect_buckets"] == {"read": 1, "unknown": 1}
    assert result["measurements"]["timed_operation_bucket"] == 1
    assert result["measurements"]["input_tokens_bucket"] == 64
    assert result["measurements"]["elapsed_ms_bucket"] == 512
    assert result["roles"] == {
        "basis": "declared",
        "operation_buckets": {"retrieve": 1},
        "required": ["retrieve"],
    }
    assert result["version_coverage"] == {"source": True, "model": True, "framework": True}
    assert context.eligible_indices(scope, versions=VERSIONS) == (0,)
    packaged = json.dumps(result)
    for private in ("private-", "sha256", "quality", "local-config.json", "/retries", "retained"):
        assert private not in packaged
    assert "private-" not in repr(context)
    trace.events[0].name = "post-action-change"
    candidate["status"] = "abstained"
    result["actions"].clear()
    assert context.eligible_indices(scope, versions=VERSIONS) == (0,)
    assert context.features(scope)["roles"]["operation_buckets"] == {"retrieve": 1}


def test_incomplete_or_heterogeneous_contexts_do_not_share_candidate_choices(tmp_path):
    scope = ProjectScope()
    other_scope = ProjectScope()
    args = {"candidates": [_proposal(tmp_path)]}
    context = _snapshot(scope, **args)
    changed_versions = ContextVersions("private-revision-new", "private-model", "private-framework")
    changed = _snapshot(scope, versions=changed_versions, **args)
    assert not context.compatible_with(changed, scope=scope)
    assert context.eligible_indices(scope, versions=changed_versions) == ()
    missing = _snapshot(scope, versions=ContextVersions(), **args)
    assert missing.features(scope)["actions"][0]["status"] == "missing_cohort_versions"
    assert not missing.compatible_with(missing, scope=scope)
    assert missing.eligible_indices(scope, versions=ContextVersions()) == ()
    unspecified = _snapshot(scope, task_role=None, **args)
    assert unspecified.features(scope)["actions"][0]["status"] == "missing_task_role"
    assert unspecified.eligible_indices(scope, versions=VERSIONS) == ()
    assert not context.compatible_with(_snapshot(scope, task_role="coding", **args), scope=scope)
    assert context.compatible_with(_snapshot(scope, **args), scope=scope)
    with pytest.raises(WorkloadContextError, match="different project"):
        context.features(other_scope)
    with pytest.raises(WorkloadContextError, match="different project"):
        context.compatible_with(_snapshot(other_scope, **args), scope=scope)


def test_unknown_abstained_shadow_stale_and_tampered_passes_stay_ineligible(tmp_path):
    scope = ProjectScope()
    candidate = _proposal(tmp_path)
    abstained = _proposal(tmp_path, expected=3)
    stale = copy.deepcopy(candidate)
    stale["pass"]["version"] = "private-version"
    unsupported = copy.deepcopy(candidate)
    unsupported["pass"]["id"] = "private-pass"
    corrupt = copy.deepcopy(candidate)
    corrupt["request"]["value"] = 9
    shadow = _receipt(
        default_registry().get("retry.shadow_limits"),
        {},
        {
            "status": "proposed",
            "changes": [{"path": "private-file"}],
            "evidence": {"mode": "shadow"},
        },
    )
    missing = _receipt(
        default_registry().get("config.json_set"),
        {},
        {
            "status": "proposed",
            "changes": [{}],
            "evidence": {},
        },
    )
    context = _snapshot(
        scope, candidates=[abstained, stale, unsupported, corrupt, shadow, missing, {}]
    )
    view = context.features(scope)
    assert [row["status"] for row in view["actions"]] == [
        "pass_abstained",
        "stale_pass_version",
        "unknown_pass",
        "invalid_receipt",
        "shadow_only",
        "missing_candidate_evidence",
        "unsupported_receipt",
    ]
    assert context.eligible_indices(scope, versions=VERSIONS) == ()
    assert view["abstain_reason"] == "no_eligible_actions"
    assert "private-" not in json.dumps(view)


@pytest.mark.parametrize(
    ("condition", "status"),
    [("broken_dependency", "unsupported_baseline"), ("empty_capture", "empty_baseline")],
)
def test_invalid_baselines_cannot_make_a_valid_candidate_eligible(tmp_path, condition, status):
    scope = ProjectScope()
    trace = _trace()
    if condition == "broken_dependency":
        trace.events[1].parent_id = "private-unrecorded-parent"
    else:
        trace.events.clear()
    context = _snapshot(scope, trace=trace, candidates=[_proposal(tmp_path)])
    assert context.eligible_indices(scope, versions=VERSIONS) == ()
    assert context.features(scope)["actions"][0]["status"] == status
    assert "private-" not in json.dumps(context.features(scope))


@pytest.mark.parametrize("observed", [False, True])
def test_required_operations_need_their_own_successful_observation(tmp_path, observed):
    scope = ProjectScope()
    trace = _trace()
    required = "private-required"
    if observed:
        trace.events[1].name = required
        trace.events[1].status = "error"
    context = _snapshot(
        scope,
        trace=trace,
        candidates=[_proposal(tmp_path)],
        roles={"private-lookup": "retrieve", required: {"role": "retrieve", "required": True}},
    )
    assert context.features(scope)["actions"][0]["status"] == "missing_required_operation"
    assert context.eligible_indices(scope, versions=VERSIONS) == ()
    assert "private-" not in json.dumps(context.features(scope))


def test_missing_and_estimated_measurements_do_not_become_observations():
    scope = ProjectScope()
    trace = _trace()
    trace.elapsed_ms = None
    trace.events[0].token_provenance = "estimated_words"
    view = _snapshot(scope, trace=trace).features(scope)
    assert view["measurements"]["elapsed_ms_bucket"] is None
    assert view["measurements"]["token_status"] == "estimated"
    assert view["measurements"]["input_tokens_bucket"] is None
    assert view["roles"] is None


def test_native_pass_with_unavailable_effects_stays_ineligible(tmp_path):
    scope = ProjectScope()
    trace = _trace()
    receipt = propose(
        default_registry(),
        "ast.memoize_pure_function",
        {"span_id": "private-span2"},
        repo=tmp_path,
        trace=trace,
    )
    assert any("must declare effect" in reason for reason in receipt["reasons"])
    context = _snapshot(scope, trace=trace, candidates=[receipt])
    assert context.features(scope)["structure"]["effect_buckets"]["unknown"] == 1
    assert context.features(scope)["actions"][0]["status"] == "pass_abstained"
    assert context.eligible_indices(scope, versions=VERSIONS) == ()


def test_measurement_buckets_distinguish_ordinary_baselines_and_cap_outliers():
    scope = ProjectScope()
    trace = _trace()
    trace.elapsed_ms = 7_410
    trace.events[0].input_tokens = 8_193
    measurements = _snapshot(scope, trace=trace).features(scope)["measurements"]
    assert measurements["elapsed_ms_bucket"] == 4_096
    assert measurements["input_tokens_bucket"] == 8_192

    trace.elapsed_ms = 14_520
    trace.events[0].input_tokens = 2_000_000
    measurements = _snapshot(scope, trace=trace).features(scope)["measurements"]
    assert measurements["elapsed_ms_bucket"] == 8_192
    assert measurements["input_tokens_bucket"] == 1_048_576
    for value, bucket in [(0.0, 0), (0.01, 0.5)]:
        trace.elapsed_ms = value
        measurements = _snapshot(scope, trace=trace).features(scope)["measurements"]
        assert measurements["elapsed_ms_bucket"] == bucket


@pytest.mark.parametrize("phase", ["candidate", "outcome", "held_out"])
def test_post_decision_features_are_refused(phase):
    with pytest.raises(WorkloadContextError, match="pre-decision baseline"):
        _snapshot(ProjectScope(), source_phase=phase)


@pytest.mark.skipif(shutil.which("git") is None, reason="git is required")
def test_session_projection_is_bound_to_tuning_and_presearch(tmp_path):
    session = Session.create(build(tmp_path), tmp_path / "out")
    source = session.data()["frozen"]["source_revision"]
    versions = ContextVersions(source, "not_applicable", "python")
    scope = ProjectScope()

    def snapshot(task_id, **kwargs):
        options = {"scope": scope, "versions": versions, "task_role": "tool_workflow", **kwargs}
        return freeze_session_context(session, task_id, **options)

    with pytest.raises(WorkloadContextError, match="first search attempt"):
        snapshot("t1")

    def stop_before_search(message):
        if message != "Searching candidate combinations":
            return
        context = snapshot("t1")
        assert context.eligible_indices(scope, versions=versions) == (0,)
        assert context.features(scope)["actions"][0]["pass_id"] == "ast.memoize_pure_function"
        with pytest.raises(WorkloadContextError, match="tuning baseline"):
            snapshot("h1")
        with pytest.raises(WorkloadContextError, match="frozen session"):
            snapshot("t1", versions=VERSIONS)
        receipt = next((session.root / "candidates").glob("*.json"))
        backup = receipt.rename(receipt.with_suffix(".backup"))
        with pytest.raises(WorkloadContextError, match="bound candidate receipt is missing"):
            snapshot("t1")
        backup.rename(receipt)
        baseline = session.root / "baseline" / "t1.json"
        baseline.write_bytes(baseline.read_bytes() + b"\n")
        with pytest.raises(WorkloadContextError, match="baseline trace changed after capture"):
            snapshot("t1")
        raise RuntimeError("halt preview after snapshot")

    with pytest.raises(RuntimeError, match="halt preview after snapshot"):
        session.run(progress=stop_before_search)
    assert session.verify()["attempts"] == 0
    session._reserve(session.data()["frozen"], [], {"interventions": [], "case": "t1"})
    with pytest.raises(WorkloadContextError, match="first search attempt"):
        snapshot("t1")
