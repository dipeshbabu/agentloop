from dataclasses import asdict, replace
from pathlib import Path

import pytest

from agentloop.events import AgentEvent
from agentloop.resource_effects import (
    SCOPE_KEY,
    EffectDeclaration,
    EffectObservation,
    ResourceEffectError,
    ResourceGuard,
    ResourceRef,
    ResourceScope,
    build_resource_contract,
    file_resource_version,
    resource_obligations,
)
from agentloop.tracer import AgentTrace

SCOPE = ResourceScope("reports", "tenant-1", "request-2", "role-3")
AT = "2026-01-01T00:00:00Z"


def trace(*spans, scope=SCOPE):
    result = AgentTrace("reports", run_id="run", metadata={SCOPE_KEY: asdict(scope)})
    for span in spans:
        result.add_event(AgentEvent(span, result.run_id, "tool_call", span, AT, AT, 0))
    return result


def declaration(*, reads=(), writes=(), idempotent=True):
    return EffectDeclaration(reads, writes, external=False, idempotent=idempotent)


def observation(*, reads=(), writes=(), versions=None):
    return EffectObservation(reads, writes, False, True, versions or {}, False)


def logical(kind="database", identity="table-17"):
    return ResourceRef(kind, identity, "version-4", "snapshot")


def check(execution, refs, declared, observed, *, target=None, mode="schedule", aliases=()):
    receipt = build_resource_contract(
        execution,
        SCOPE,
        resources=refs,
        declarations=declared,
        observations=observed,
        aliases=aliases,
    )
    current = {name: ref.version for name, ref in refs.items() if ref.version is not None}
    return resource_obligations(
        ResourceGuard(receipt, SCOPE, current),
        execution,
        target or [event.event_id for event in execution.events],
        mode,
    )


def test_independent_reads_remain_eligible_with_observed_and_current_versions():
    result = check(
        trace("left", "right"),
        {"settings": logical("state", "settings"), "catalog": logical()},
        {"left": declaration(reads=("settings",)), "right": declaration(reads=("catalog",))},
        {
            "left": observation(reads=("settings",), versions={"settings": "version-4"}),
            "right": observation(reads=("catalog",), versions={"catalog": "version-4"}),
        },
    )
    assert result["eligible"] and result["reasons"] == []


@pytest.mark.parametrize("mode", ["schedule", "reuse"])
@pytest.mark.parametrize("same_identity", [True, False])
def test_same_resource_under_distinct_aliases_blocks_read_after_write(mode, same_identity):
    result = check(
        trace("write", "read"),
        {"primary": logical(), "alias": logical(identity="table-17" if same_identity else None)},
        {"write": declaration(writes=("primary",)), "read": declaration(reads=("alias",))},
        {
            "write": observation(writes=("primary",)),
            "read": observation(reads=("alias",), versions={"alias": "version-4"}),
        },
        target=["read"],
        mode=mode,
        aliases=() if same_identity else (("primary", "alias"),),
    )
    assert not result["eligible"]
    assert any("aliases another span's write" in reason for reason in result["reasons"])


def test_write_write_conflicts_and_unresolved_aliases_abstain():
    refs = {"first": logical("endpoint", "service"), "second": logical("endpoint", "service")}
    declared = {"a": declaration(writes=("first",)), "b": declaration(writes=("second",))}
    observed = {"a": observation(writes=("first",)), "b": observation(writes=("second",))}
    execution = trace("a", "b")
    conflict = check(execution, refs, declared, observed)
    assert len(conflict["reasons"]) == 2
    assert all("aliases another span's write" in reason for reason in conflict["reasons"])
    refs["second"] = logical("endpoint", None)
    unknown = check(execution, refs, declared, observed)
    assert any("unresolved identity" in reason for reason in unknown["reasons"])


def test_aliases_never_override_conflicting_versions_or_resource_types():
    refs = {"old": logical(), "new": replace(logical(), version="version-5")}
    result = check(
        trace("read"),
        refs,
        {"read": declaration()},
        {"read": observation()},
        aliases=(("old", "new"),),
    )
    assert not result["eligible"]
    assert any("conflicting resource alias" in reason for reason in result["reasons"])
    refs["new"] = logical("state")
    with pytest.raises(ResourceEffectError, match="alias kinds conflict"):
        check(trace("read"), refs, {}, {}, aliases=(("old", "new"),))


@pytest.mark.parametrize(
    ("changes", "reason"),
    [
        ({"complete": False}, "complete host effect"),
        ({"writes": ("obj",)}, "observed writes conflict"),
        ({"external": True}, "external effects"),
        ({"external": None}, "external effects"),
        ({"repeated_effect": None}, "repeated effects"),
        ({"versions": {}}, "missing, stale or conflicting read version"),
        ({"versions": {"obj": "version-3"}}, "missing, stale or conflicting read version"),
    ],
)
def test_partial_observations_and_hidden_effects_are_retained_and_block(changes, reason):
    observed = replace(
        observation(reads=("obj",), versions={"obj": "version-4"}),
        **changes,
    )
    result = check(
        trace("read"),
        {"obj": logical()},
        {"read": declaration(reads=("obj",))},
        {"read": observed},
        mode="reuse",
    )
    assert not result["eligible"]
    assert any(reason in message for message in result["reasons"])


def test_observed_duplicate_non_idempotent_action_and_unknown_neighbor_fail():
    result = check(
        trace("retry", "other"),
        {"job": logical("endpoint")},
        {"retry": declaration(writes=("job",), idempotent=False), "other": declaration()},
        {"retry": replace(observation(writes=("job",)), repeated_effect=True)},
        mode="retry",
        target=["retry"],
    )
    assert not result["eligible"]
    assert any("non-idempotent" in reason for reason in result["reasons"])
    assert any("other: complete" in reason for reason in result["reasons"])


def test_current_scope_version_and_receipt_tampering_fail_closed():
    execution = trace("read")
    receipt = build_resource_contract(
        execution,
        SCOPE,
        resources={"obj": logical()},
        declarations={"read": declaration(reads=("obj",))},
        observations={"read": observation(reads=("obj",), versions={"obj": "version-4"})},
    )
    guard = ResourceGuard(receipt, SCOPE, {"obj": "version-4"})
    assert resource_obligations(guard, execution, ["read"], "reuse")["eligible"]
    changed = replace(guard, current_versions={"obj": "version-5"})
    assert not resource_obligations(changed, execution, ["read"], "reuse")["eligible"]
    for field in ("project", "tenant", "request", "authorization"):
        scope = replace(SCOPE, **{field: "changed"})
        with pytest.raises(ResourceEffectError, match="scopes differ"):
            resource_obligations(replace(guard, scope=scope), execution, ["read"], "reuse")
        with pytest.raises(ResourceEffectError, match="resource scope differs"):
            check(execution, {"obj": replace(logical(), scope=scope)}, {}, {})
    new_trace = trace("read")
    new_trace.run_id = "different"
    with pytest.raises(ResourceEffectError, match="different trace"):
        resource_obligations(guard, new_trace, ["read"], "reuse")
    receipt["operations"]["read"]["observed"]["writes"] = ["obj"]
    with pytest.raises(ResourceEffectError, match="hash differs"):
        resource_obligations(guard, execution, ["read"], "reuse")


def test_file_aliases_versions_and_workspace_boundaries(tmp_path):
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    source = workspace / "data"
    source.write_text("contents", encoding="utf-8")
    alias = workspace / "alias"
    try:
        alias.symlink_to(source.name)
    except OSError:
        pytest.skip("symlinks are unavailable on this filesystem")
    version = file_resource_version(workspace, "data")
    assert file_resource_version(workspace, "alias") == version
    refs = {name: ResourceRef("file", name, version, "request") for name in ("data", "alias")}
    execution = trace("write", "read")
    receipt = build_resource_contract(
        execution,
        SCOPE,
        resources=refs,
        declarations={
            "write": declaration(writes=("data",)),
            "read": declaration(reads=("alias",)),
        },
        observations={
            "write": observation(writes=("data",)),
            "read": observation(reads=("alias",), versions={"alias": version}),
        },
        workspace=workspace,
    )
    assert receipt["resources"]["data"]["identity"] == receipt["resources"]["alias"]["identity"]
    guard = ResourceGuard(receipt, SCOPE, workspace=workspace)
    result = resource_obligations(guard, execution, ["read"], "schedule")
    assert any("aliases another span's write" in reason for reason in result["reasons"])
    source.write_text("updated contents", encoding="utf-8")
    stale = resource_obligations(guard, execution, ["read"], "reuse")
    assert any("read version" in reason for reason in stale["reasons"])
    outside = tmp_path / "outside"
    outside.write_text("outside", encoding="utf-8")
    (workspace / "outside").symlink_to(outside)
    with pytest.raises(ResourceEffectError, match="outside the host workspace"):
        file_resource_version(workspace, "outside")
    for name in ("../outside", "./data", "data/../data", str(source)):
        with pytest.raises(ResourceEffectError, match="path or metadata"):
            file_resource_version(workspace, name)


def test_file_identity_that_changes_during_sampling_fails_closed(tmp_path, monkeypatch):
    first, second = tmp_path / "first", tmp_path / "second"
    first.touch()
    second.touch()
    resolve = Path.resolve
    targets = iter((first, second))

    def unstable(path, *args, **kwargs):
        return next(targets) if path.name == "changing" else resolve(path, *args, **kwargs)

    monkeypatch.setattr(Path, "resolve", unstable)
    with pytest.raises(ResourceEffectError, match="changed during observation"):
        file_resource_version(tmp_path, "changing")
