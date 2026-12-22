"""A constrained registry of executable transformations (issue #398).

A *pass* turns one explicit request into a reviewable change, or abstains and
says why. Every pass declares its contract up front: what it applies to, the
evidence it needs, the effects it tolerates, the resource it aims to reduce,
how to validate it and how to roll it back.

The default is a **dry run**: :func:`propose` reads the checkout, writes
nothing, and returns a candidate with a unified diff and a deterministic
receipt. :func:`execute_candidate` is opt-in. It applies the candidate in a
throwaway ``git worktree`` created from ``HEAD``, runs a host-supplied
validation command there without a shell, and removes the worktree. The
original checkout is never written, and the function checks that afterwards.

Two passes are built in:

``config.json_set``
    Change one value in a JSON file inside the checkout, identified by a JSON
    pointer, but only if the current value is the one the request expects.
``ast.memoize_pure_function``
    Add ``@functools.cache`` to one module-level function. Requires a source
    receipt that resolves exactly (see ``agentloop.source_provenance``) and a
    declared ``effect: "none"`` with ``deterministic: true`` on the traced
    operation (see ``agentloop.execution_ir``).

Neither pass edits anything it can't identify exactly, and neither deploys.
"""

from __future__ import annotations

import ast
import difflib
import hashlib
import json
import os
import shutil
import subprocess  # nosec B404 - git and host-supplied argv only, never a shell
import tempfile
import threading
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any, Protocol

from agentloop.execution_ir import build_execution_ir
from agentloop.source_provenance import (
    SOURCE_KEY,
    SourceIndex,
    _safe_relative_path,
    resolve_source,
    text_digest,
)

if TYPE_CHECKING:
    from agentloop.bounded_proofs import BoundedProof
    from agentloop.resource_effects import ResourceGuard

SCHEMA = "agentloop.transformation/v1"
EXECUTION_SCHEMA = "agentloop.transformation_execution/v1"
MAX_FILE_BYTES = 2_000_000


class TransformationError(ValueError):
    """A request or registry operation is malformed; nothing was changed."""


@dataclass(frozen=True)
class PassSpec:
    """The contract every transformation pass declares."""

    pass_id: str
    version: str
    kind: str  # "config" or "ast"
    summary: str
    applies_to: frozenset[str]
    required_evidence: tuple[str, ...]
    allowed_effects: frozenset[str]
    objective: str
    validation: str
    rollback: str
    propose: Callable[[Path, Mapping[str, Any], Any], dict[str, Any]] = field(repr=False)

    def contract(self) -> dict[str, Any]:
        return {
            "id": self.pass_id,
            "version": self.version,
            "kind": self.kind,
            "summary": self.summary,
            "applies_to": sorted(self.applies_to),
            "required_evidence": list(self.required_evidence),
            "allowed_effects": sorted(self.allowed_effects),
            "objective": self.objective,
            "validation": self.validation,
            "rollback": self.rollback,
        }


class PassRegistry:
    """Passes by id. Registering the same id twice is an error, never a silent override."""

    def __init__(self, passes: Sequence[PassSpec] = ()) -> None:
        self._passes: dict[str, PassSpec] = {}
        for spec in passes:
            self.register(spec)

    def register(self, spec: PassSpec) -> None:
        if not isinstance(spec, PassSpec):
            raise TransformationError("only PassSpec instances can be registered")
        if spec.kind not in {"config", "ast"}:
            raise TransformationError("a pass kind must be 'config' or 'ast'")
        if not spec.pass_id or not spec.version:
            raise TransformationError("a pass needs an id and a version")
        if spec.pass_id in self._passes:
            raise TransformationError(f"pass {spec.pass_id!r} is already registered")
        self._passes[spec.pass_id] = spec

    def get(self, pass_id: str) -> PassSpec:
        try:
            return self._passes[pass_id]
        except KeyError:
            raise TransformationError(f"unknown pass {pass_id!r}") from None

    def contracts(self) -> list[dict[str, Any]]:
        return [self._passes[key].contract() for key in sorted(self._passes)]


# Receipts ----------------------------------------------------------------------


def _canonical(value: Any) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def _sha(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _receipt(spec: PassSpec, request: Mapping[str, Any], body: dict[str, Any]) -> dict[str, Any]:
    candidate = {
        "schema": SCHEMA,
        "pass": {"id": spec.pass_id, "version": spec.version, "kind": spec.kind},
        "request": json.loads(_canonical(request)),
        "objective": spec.objective,
        "validation": spec.validation,
        "rollback": spec.rollback,
        "dry_run": True,
        **body,
    }
    candidate["receipt_sha256"] = _sha(_canonical(candidate))
    return candidate


def _abstain(reasons: list[str]) -> dict[str, Any]:
    return {"status": "abstained", "reasons": reasons, "changes": [], "diff": ""}


def _change(path: str, before: str, after: str) -> dict[str, Any]:
    diff = "".join(
        difflib.unified_diff(
            before.splitlines(keepends=True),
            after.splitlines(keepends=True),
            fromfile=f"a/{path}",
            tofile=f"b/{path}",
        )
    )
    changed = _changed_lines(before, after)
    return {
        "path": path,
        "before_sha256": text_digest(before),
        "after_sha256": text_digest(after),
        "changed_lines": changed,
        "diff": diff,
        "_after": after,
    }


def _changed_lines(before: str, after: str) -> list[int]:
    """Lines of the original file touched by the change; insertions attach to the next line."""
    matcher = difflib.SequenceMatcher(a=before.splitlines(), b=after.splitlines(), autojunk=False)
    lines: set[int] = set()
    for tag, a_start, a_end, _, _ in matcher.get_opcodes():
        if tag == "equal":
            continue
        if a_start == a_end:
            lines.add(a_start + 1)
        else:
            lines.update(range(a_start + 1, a_end + 1))
    return sorted(lines)


def _proposed(changes: list[dict[str, Any]], evidence: dict[str, Any]) -> dict[str, Any]:
    return {
        "status": "proposed",
        "reasons": [],
        "evidence": evidence,
        "changes": [{key: value for key, value in c.items() if key != "_after"} for c in changes],
        "diff": "".join(change["diff"] for change in changes),
        "_after": {change["path"]: change["_after"] for change in changes},
    }


# Reading the checkout safely ------------------------------------------------------


def _checkout_file(repo: Path, relative: Any) -> tuple[str, Path] | None:
    """A file inside ``repo`` named by a safe relative path, following no escape."""
    path = _safe_relative_path(relative)
    if path is None:
        return None
    root = os.path.realpath(repo)
    target = os.path.realpath(os.path.join(root, *path.split("/")))
    if os.path.commonpath([root, target]) != root or not os.path.isfile(target):
        return None
    return path, Path(target)


def _read(path: Path) -> str | None:
    try:
        if path.stat().st_size > MAX_FILE_BYTES:
            return None
        with open(path, encoding="utf-8", newline="") as handle:
            return handle.read()
    except (OSError, UnicodeDecodeError):
        return None


# config.json_set ------------------------------------------------------------------


def _pointer(value: Any) -> list[str] | None:
    if not isinstance(value, str) or not value.startswith("/") or len(value) > 512:
        return None
    return [part.replace("~1", "/").replace("~0", "~") for part in value[1:].split("/")]


def _propose_json_set(repo: Path, request: Mapping[str, Any], trace: Any) -> dict[str, Any]:
    for key in ("file", "pointer", "expected", "value"):
        if key not in request:
            return _abstain([f"request is missing {key!r}"])
    located = _checkout_file(repo, request["file"])
    if located is None:
        return _abstain(
            ["file must be an existing file inside the checkout, given as a relative path"]
        )
    relative, path = located
    if not relative.endswith(".json"):
        return _abstain(["config.json_set only edits .json files"])
    text = _read(path)
    if text is None:
        return _abstain(["file is unreadable, not UTF-8 or too large"])
    try:
        document = json.loads(text)
    except ValueError:
        return _abstain(["file is not valid JSON"])
    parts = _pointer(request["pointer"])
    if parts is None:
        return _abstain(["pointer must be a JSON pointer such as /model/name"])
    container: Any = document
    for part in parts[:-1]:
        container = _step(container, part)
        if container is _MISSING:
            return _abstain([f"pointer {request['pointer']!r} does not exist"])
    last = parts[-1]
    current = _step(container, last)
    if current is _MISSING:
        return _abstain([f"pointer {request['pointer']!r} does not exist"])
    current_json = _canonical(current)
    if current_json != _canonical(request["expected"]):
        return _abstain([f"current value {current!r} is not the expected {request['expected']!r}"])
    replacement_json = _canonical(request["value"])
    if replacement_json == current_json:
        return _abstain(["the new value equals the current value"])
    # The stored transformation request is canonical JSON. Keep a nested
    # replacement in the same order before replaying it from that receipt.
    replacement = json.loads(replacement_json)
    if isinstance(container, list):
        container[int(last)] = replacement
    else:
        container[last] = replacement
    newline = "\r\n" if "\r\n" in text else "\n"
    indent = _indent(text)
    after = json.dumps(document, indent=indent, ensure_ascii=False).replace("\n", newline)
    if text.endswith(("\n", "\r\n")):
        after += newline
    return _proposed(
        [_change(relative, text, after)],
        {"current_value_matched": True, "pointer": request["pointer"]},
    )


_MISSING = object()


def _step(container: Any, part: str) -> Any:
    if isinstance(container, dict):
        return container.get(part, _MISSING)
    if isinstance(container, list) and part.isdigit() and int(part) < len(container):
        if len(part) > 1 and part.startswith("0"):
            return _MISSING
        return container[int(part)]
    return _MISSING


def _indent(text: str) -> int | None:
    for line in text.splitlines()[1:]:
        stripped = line.lstrip(" ")
        if stripped and len(line) != len(stripped):
            return len(line) - len(stripped)
    return None if "\n" not in text.strip() else 2


# ast.memoize_pure_function -----------------------------------------------------------


_CACHE_NAMES = {"cache", "lru_cache", "cached", "functools.cache", "functools.lru_cache"}


# Annotations that are certainly unhashable (as arguments) or mutable (as returns).
_MUTABLE_TYPES = frozenset(
    {
        "list", "dict", "set", "bytearray", "List", "Dict", "Set", "DefaultDict", "OrderedDict",
        "Counter", "Deque", "deque", "defaultdict", "MutableMapping", "MutableSequence",
        "MutableSet",
    }
)  # fmt: skip
MAX_CACHE_SIZE = 1_000_000


def _annotation_mutable(node: ast.expr | None) -> bool:
    """True when an annotation names a mutable container, e.g. list[int] or Dict."""
    if node is None:
        return False
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        try:
            node = ast.parse(node.value, mode="eval").body
        except SyntaxError:
            return False
    if isinstance(node, ast.BinOp):  # X | Y: mutable if either side can be
        return _annotation_mutable(node.left) or _annotation_mutable(node.right)
    target = node.value if isinstance(node, ast.Subscript) else node
    name = ast.unparse(target).rsplit(".", 1)[-1]
    if name in {"Optional", "Union"} and isinstance(node, ast.Subscript):
        inner = node.slice
        parts = inner.elts if isinstance(inner, ast.Tuple) else [inner]
        return any(_annotation_mutable(part) for part in parts)
    return name in _MUTABLE_TYPES


def _memoize_declarations(request: Mapping[str, Any]) -> tuple[dict[str, Any] | None, list[str]]:
    """The cache contract the host must declare; reasons to abstain when it doesn't."""
    reasons: list[str] = []
    cache = request.get("cache")
    if not isinstance(cache, Mapping):
        reasons.append(
            "declare the cache: {'maxsize': N, 'scope': 'process', 'freshness': 'static'}"
        )
        cache = {"maxsize": 1, "scope": "process", "freshness": "static"}  # judge the rest
    maxsize = cache.get("maxsize")
    if type(maxsize) is not int or not 1 <= maxsize <= MAX_CACHE_SIZE:
        reasons.append(
            f"cache.maxsize must be an integer from 1 to {MAX_CACHE_SIZE}; an unbounded "
            "process-lifetime cache can grow without limit"
        )
    scope = cache.get("scope")
    if scope in {"request", "tenant", "user", "session"}:
        reasons.append(
            f"a {scope}-scoped cache can't be a module-level decorator, which shares results "
            "between every caller in the process; use request-local reuse "
            "(agentloop.request_reuse) instead"
        )
    elif scope != "process":
        reasons.append(
            "cache.scope must be 'process', declaring that results may be shared between "
            "every caller and tenant in the process"
        )
    freshness = cache.get("freshness")
    if freshness != "static":
        reasons.append(
            "cache.freshness must be 'static': results depend only on the arguments, never on "
            "time, files, configuration or remote state. Results that can go stale need "
            "invalidation this pass doesn't provide"
        )
    if request.get("arguments") != "hashable":
        reasons.append("declare arguments: 'hashable'; unhashable arguments make a cache fail")
    if request.get("returns") != "immutable":
        reasons.append(
            "declare returns: 'immutable'; a cached mutable result is one object shared by "
            "every caller, so one caller's change is seen by all"
        )
    if reasons:
        return None, reasons
    return {"maxsize": maxsize, "scope": scope, "freshness": freshness}, []


def _memoize_static_checks(node: ast.FunctionDef) -> list[str]:
    """Reasons the function itself rules out caching, whatever was declared."""
    reasons = []
    arguments = node.args
    for arg in [*arguments.posonlyargs, *arguments.args, *arguments.kwonlyargs]:
        if arg.annotation is not None and _annotation_mutable(arg.annotation):
            reasons.append(
                f"argument {arg.arg!r} is annotated {ast.unparse(arg.annotation)}, which is "
                "unhashable"
            )
    if node.returns is not None and _annotation_mutable(node.returns):
        reasons.append(f"the function returns {ast.unparse(node.returns)}, which is mutable")
    for item in ast.walk(node):
        if isinstance(item, ast.Return) and isinstance(
            item.value, ast.List | ast.Dict | ast.Set | ast.ListComp | ast.DictComp | ast.SetComp
        ):
            reasons.append(
                f"line {item.lineno} returns a new mutable object; callers would share one cached object"
            )
            break
    if any(isinstance(item, ast.Global | ast.Nonlocal) for item in ast.walk(node)):
        reasons.append("the function uses global or nonlocal state, so its results can go stale")
    return reasons


def _propose_memoize(repo: Path, request: Mapping[str, Any], trace: Any) -> dict[str, Any]:
    span_id = request.get("span_id")
    if not isinstance(span_id, str) or not span_id:
        return _abstain(["request needs the span_id of the traced call"])
    declared, undeclared = _memoize_declarations(request)
    if trace is None:
        return _abstain(["this pass needs the trace that recorded the span"])
    ir = build_execution_ir(trace)
    operation = next((op for op in ir["operations"] if op["id"] == span_id), None)
    if operation is None:
        return _abstain([f"span {span_id!r} is not in the trace"])
    reasons: list[str] = []
    flagged = [item["reason"] for item in ir["unsupported"] if item["operation"] == span_id]
    reasons.extend(f"span has unsupported evidence: {reason}" for reason in flagged)
    if operation["effect"] != {"value": "none", "basis": "declared", "source": "agentloop.effects"}:
        reasons.append("the operation must declare effect 'none' in agentloop.effects")
    if operation["deterministic"].get("value") is not True or (
        operation["deterministic"]["basis"] != "declared"
    ):
        reasons.append("the operation must declare deterministic: true")
    reasons.extend(undeclared)
    event = next(e for e in trace.events if e.event_id == span_id)
    receipt = (event.metadata or {}).get(SOURCE_KEY)
    files = _python_files(repo)
    location = resolve_source(receipt, SourceIndex(files))
    if location["status"] != "resolved":
        reasons.append(f"source location is {location['status']}: {location.get('reason', '')}")
    if reasons:
        return _abstain(reasons)
    relative = location["path"]
    text = files[relative]
    qualname = location["qualname"]
    if "." in qualname:
        return _abstain(["only module-level functions can be memoized"])
    try:
        tree = ast.parse(text)
    except SyntaxError:
        return _abstain(["the file does not parse"])
    node = next(
        (
            item
            for item in tree.body
            if isinstance(item, ast.FunctionDef | ast.AsyncFunctionDef)
            and item.name == qualname
            and min([item.lineno, *(d.lineno for d in item.decorator_list)])
            == location["line_start"]
        ),
        None,
    )
    if node is None:
        return _abstain(["the resolved definition is not a module-level function"])
    if isinstance(node, ast.AsyncFunctionDef):
        return _abstain(["async functions cannot be memoized with functools.cache"])
    if any(isinstance(n, ast.Yield | ast.YieldFrom) for n in ast.walk(node)):
        return _abstain(["generators cannot be memoized with functools.cache"])
    if any(_decorator_name(d) in _CACHE_NAMES for d in node.decorator_list):
        return _abstain(["the function is already cached"])
    static = _memoize_static_checks(node)
    if static:
        return _abstain(static)
    if declared is None:  # unreachable: undeclared reasons abstained above
        return _abstain(["the cache contract is incomplete"])

    lines = text.splitlines(keepends=True)
    newline = "\r\n" if "\r\n" in text else "\n"
    def_line = node.lineno - 1
    indent = lines[def_line][: len(lines[def_line]) - len(lines[def_line].lstrip())]
    lines.insert(def_line, f"{indent}@functools.lru_cache(maxsize={declared['maxsize']}){newline}")
    if not _imports_functools(tree):
        lines.insert(_import_position(tree), f"import functools{newline}")
    after = "".join(lines)
    return _proposed(
        [_change(relative, text, after)],
        {
            "source": {key: location[key] for key in ("status", "path", "qualname", "line_start")},
            "effect": "none (declared)",
            "deterministic": "true (declared)",
            "cache": {
                **declared,
                "decorator": "functools.lru_cache",
                "arguments": "hashable (declared; no unhashable annotation)",
                "returns": "immutable (declared; no mutable annotation or literal)",
                "exceptions": "not cached: a call that raises runs again next time",
            },
        },
    )


def _python_files(repo: Path) -> dict[str, str]:
    from agentloop.patches import _index_source_files

    return {
        item["path"]: item["text"] for item in _index_source_files(repo) if item["suffix"] == ".py"
    }


def _decorator_name(node: ast.expr) -> str:
    target = node.func if isinstance(node, ast.Call) else node
    return ast.unparse(target)


def _imports_functools(tree: ast.Module) -> bool:
    return any(
        isinstance(node, ast.Import)
        and any(alias.name == "functools" and alias.asname is None for alias in node.names)
        for node in tree.body
    )


def _import_position(tree: ast.Module) -> int:
    """After the module docstring and ``from __future__`` imports, as a 0-based line index."""
    position = 0
    for node in tree.body:
        is_docstring = (
            position == 0
            and isinstance(node, ast.Expr)
            and isinstance(node.value, ast.Constant)
            and isinstance(node.value.value, str)
        )
        is_future = isinstance(node, ast.ImportFrom) and node.module == "__future__"
        if is_docstring or is_future:
            position = node.end_lineno or node.lineno
            continue
        break
    return position


# Registry -----------------------------------------------------------------------------


JSON_SET = PassSpec(
    pass_id="config.json_set",  # nosec B106 - a pass identifier, not a password
    version="1",
    kind="config",
    summary="Change one value in a JSON config file when it still has the expected value.",
    applies_to=frozenset({"route_to_smaller_model", "host_request"}),
    required_evidence=("file inside the checkout", "current value equals the expected value"),
    allowed_effects=frozenset({"none", "read", "write", "external"}),
    objective="the host's stated objective for the setting",
    validation="run the host's validation command and replay quality gates on the candidate",
    rollback="discard the candidate worktree, or revert the one-value change",
    propose=_propose_json_set,
)

MEMOIZE = PassSpec(
    pass_id="ast.memoize_pure_function",  # nosec B106 - a pass identifier, not a password
    version="2",
    kind="ast",
    summary="Add a bounded functools.lru_cache to a declared-pure, module-level function.",
    applies_to=frozenset({"parallelize_tools", "cache_context"}),
    required_evidence=(
        "source receipt resolved exactly",
        "declared effect none",
        "declared deterministic",
        "declared cache size, process scope and static freshness",
        "declared hashable arguments and immutable returns, not contradicted by annotations",
    ),
    allowed_effects=frozenset({"none"}),
    objective="latency and repeated calls",
    validation="run the host's validation command; compare replayed outputs before and after",
    rollback="discard the candidate worktree, or delete the inserted decorator line",
    propose=_propose_memoize,
)


def default_registry() -> PassRegistry:
    from agentloop.constrained_passes import constrained_passes
    from agentloop.plan_passes import plan_passes
    from agentloop.stage_passes import stage_passes

    return PassRegistry([JSON_SET, MEMOIZE, *stage_passes(), *plan_passes(), *constrained_passes()])


def _resource_obligations(
    guard: ResourceGuard, pass_id: str, trace: Any, request: Mapping[str, Any], body: dict[str, Any]
) -> dict[str, Any]:
    from agentloop.constrained_passes import BATCH_PASS
    from agentloop.resource_effects import Mode, ResourceEffectError, resource_obligations

    spans = body.get("evidence", {}).get("affected_spans")
    mode: Mode
    if pass_id == MEMOIZE.pass_id:
        mode, spans = "reuse", [request.get("span_id")]
    elif pass_id in {
        "stage.skip_unchanged_check",
        "stage.skip_redundant_retrieval",
        "stage.request_local_reuse",
        "stage.deduplicate_context",
    }:
        mode = "reuse"
    elif pass_id in {BATCH_PASS, "schedule.concurrent_tools"}:
        mode = "schedule"
    elif pass_id == "retry.shadow_limits":  # nosec B105 - a registered pass ID
        mode = "retry"
    else:
        raise ResourceEffectError("resource evidence cannot bind the affected spans of this pass")
    if not isinstance(spans, list) or not all(isinstance(span, str) for span in spans):
        raise ResourceEffectError("resource evidence requires exact native affected spans")
    return resource_obligations(guard, trace, spans, mode)


def _guard_proposal(
    spec: PassSpec,
    request: Mapping[str, Any],
    body: dict[str, Any],
    trace: Any,
    effect_contract: ResourceGuard | None,
    bounded_proof: BoundedProof | None,
) -> dict[str, Any]:
    from agentloop.resource_effects import ResourceEffectError

    evidence = dict(body.get("evidence", {}))
    effects = None
    reasons = []
    if effect_contract is not None:
        try:
            effects = _resource_obligations(effect_contract, spec.pass_id, trace, request, body)
        except ResourceEffectError as error:
            reasons.append(str(error))
        except (AttributeError, KeyError, TypeError, ValueError, RecursionError):
            reasons.append("invalid resource evidence structure")
        if effects is not None:
            evidence["resource_effects"] = effects
            reasons.extend(effects["reasons"])
    if bounded_proof is not None:
        from agentloop.bounded_proofs import _prove_candidate

        pre_proof = _receipt(
            spec, request, {key: value for key, value in body.items() if key != "_after"}
        )
        proof = _prove_candidate(pre_proof, trace, effect_contract, effects, bounded_proof)
        evidence["bounded_proof"] = proof
        if proof["status"] != "proved":
            reasons.append(proof["reason"])
    if reasons:
        body = _abstain(reasons)
    body["evidence"] = evidence
    return body


def propose(
    registry: PassRegistry,
    pass_id: str,
    request: Mapping[str, Any],
    *,
    repo: str | os.PathLike[str],
    trace: Any = None,
    multi_run_ir: Mapping[str, Any] | None = None,
    effect_contract: ResourceGuard | None = None,
    bounded_proof: BoundedProof | None = None,
) -> dict[str, Any]:
    """Dry run: return a candidate or an abstention. Never writes to ``repo``."""
    if not isinstance(request, Mapping):
        raise TransformationError("request must be a mapping")
    try:
        _canonical(request)
    except (TypeError, ValueError):
        raise TransformationError("request must contain only JSON values") from None
    spec = registry.get(pass_id)
    root = Path(repo)
    if not root.is_dir():
        raise TransformationError("repo must be an existing directory")
    obligations = None
    if multi_run_ir is not None:
        from agentloop.multi_run_ir import MultiRunIRError, flow_obligations
        from agentloop.tracer import AgentTrace

        span_id = request.get("span_id")
        if (
            pass_id != MEMOIZE.pass_id
            or not isinstance(trace, AgentTrace)
            or not isinstance(span_id, str)
        ):
            return _receipt(
                spec,
                request,
                _abstain(
                    ["multi-run evidence currently binds the native span of a memoization proposal"]
                ),
            )
        try:
            obligations = flow_obligations(multi_run_ir, trace, span_id)
        except MultiRunIRError as error:
            return _receipt(spec, request, _abstain([str(error)]))
        except (KeyError, TypeError):
            return _receipt(
                spec, request, _abstain(["the multi-run evidence has an invalid structure"])
            )
        if not obligations["eligible"]:
            body = _abstain(obligations["reasons"])
            body["evidence"] = {"multi_run_flow": obligations}
            return _receipt(spec, request, body)
    body = spec.propose(root, request, trace)
    if obligations is not None:
        body["evidence"] = {**body.get("evidence", {}), "multi_run_flow": obligations}
    if body["status"] == "proposed" and (effect_contract is not None or bounded_proof is not None):
        body = _guard_proposal(spec, request, body, trace, effect_contract, bounded_proof)
    after = body.pop("_after", {})
    candidate = _receipt(spec, request, body)
    if after:
        # Kept out of the receipt and JSON output; used only to apply the change.
        candidate["_after"] = after
    return candidate


def conflicts(candidates: Sequence[Mapping[str, Any]]) -> list[dict[str, Any]]:
    """Pairs of proposed candidates that change overlapping lines of the same file."""
    found = []
    proposed = [c for c in candidates if c.get("status") == "proposed"]
    for index, first in enumerate(proposed):
        for second in proposed[index + 1 :]:
            for a in first["changes"]:
                for b in second["changes"]:
                    if a["path"] != b["path"]:
                        continue
                    lines_a, lines_b = set(a["changed_lines"]), set(b["changed_lines"])
                    near = {line + delta for line in lines_a for delta in (-1, 0, 1)}
                    if near & lines_b or a["before_sha256"] != b["before_sha256"]:
                        found.append(
                            {
                                "path": a["path"],
                                "candidates": [first["receipt_sha256"], second["receipt_sha256"]],
                                "reason": "the candidates change the same or adjacent lines"
                                if near & lines_b
                                else "the candidates were proposed against different file contents",
                            }
                        )
    return found


# Opt-in execution ---------------------------------------------------------------------


def _git(args: list[str], cwd: Path, timeout: int = 60) -> subprocess.CompletedProcess[str]:
    git = shutil.which("git")
    if git is None:
        raise TransformationError("git is required to execute a candidate")
    # stdin is never inherited: under the MCP server it is the protocol pipe,
    # and on Windows a child cannot start while another thread reads it.
    return subprocess.run(  # nosec B603 - fixed git argv, no shell
        [git, *args],
        cwd=cwd,
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        timeout=timeout,
        check=False,
    )


# What a validation command gets from this process's environment by default:
# enough to find programs, temporary space and the locale, and none of the
# variables that usually hold credentials. Pass env= for anything else.
BASE_ENVIRONMENT = (
    "PATH", "PATHEXT", "SYSTEMROOT", "WINDIR", "COMSPEC", "SYSTEMDRIVE", "TEMP", "TMP",
    "TMPDIR", "HOME", "USERPROFILE", "APPDATA", "LOCALAPPDATA", "PROGRAMDATA", "LANG",
    "LC_ALL", "LC_CTYPE", "TZ", "TERM",
)  # fmt: skip


class IsolationProvider(Protocol):
    """An external sandbox that runs a validation command for AgentLoop.

    AgentLoop provides no isolation itself. A provider runs ``argv`` in its own
    isolated copy of ``workspace`` with exactly ``env``, stops it at
    ``timeout`` or ``cancel``, and returns the same shape as
    ``agentloop.process_tree.run_process_tree``: ``outcome`` (``exited``,
    ``timed_out``, ``cancelled`` or ``failed_to_start``), ``exit_code``,
    ``output_tail`` and, when it stopped the command, ``termination``.
    ``describe()`` says what isolation it provides, for the receipt.
    """

    name: str

    def describe(self) -> Mapping[str, Any]: ...

    def run(
        self,
        argv: Sequence[str],
        *,
        workspace: Path,
        env: Mapping[str, str],
        timeout: float,
        cancel: threading.Event | None,
    ) -> Mapping[str, Any]: ...


def validation_environment(
    env: Mapping[str, str] | None = None, *, inherit_env: bool = False
) -> dict[str, str]:
    """The environment a validation command gets: a minimal base plus ``env``."""
    if env is not None and (
        not isinstance(env, Mapping)
        or not all(isinstance(k, str) and isinstance(v, str) for k, v in env.items())
    ):
        raise TransformationError("env must map names to text values")
    if inherit_env:
        base = dict(os.environ)
    else:
        wanted = {name.upper() for name in BASE_ENVIRONMENT}
        base = {name: value for name, value in os.environ.items() if name.upper() in wanted}
    return {**base, **dict(env or {})}


def execute_candidate(
    candidate: Mapping[str, Any],
    *,
    repo: str | os.PathLike[str],
    validation: Sequence[str],
    allow_execution: bool = False,
    timeout: float = 300,
    registry: PassRegistry | None = None,
    trace: Any = None,
    multi_run_ir: Mapping[str, Any] | None = None,
    effect_contract: ResourceGuard | None = None,
    bounded_proof: BoundedProof | None = None,
    cancel: threading.Event | None = None,
    env: Mapping[str, str] | None = None,
    inherit_env: bool = False,
    isolation: IsolationProvider | None = None,
    untrusted: bool = False,
) -> dict[str, Any]:
    """Apply a proposed candidate in a temporary worktree of ``HEAD`` and validate it.

    ``allow_execution=True`` is required. ``validation`` is an argv list run in
    the worktree without a shell; exit code 0 accepts the candidate. The pass is
    re-run against the worktree, and the candidate is rejected unless it
    reproduces the same receipt, which catches a checkout whose files differ
    from what was proposed. The worktree is always removed, and the original
    checkout's status is compared before and after.

    The validation command's whole process tree is stopped when ``timeout``
    passes or ``cancel`` is set; ``termination`` in the result says how, and
    whether it is gone (see ``agentloop.process_tree``).

    Boundary (issue #436):

    * **Runner.** Without ``isolation``, the command runs on this machine as
      this user (``runner.kind: trusted_host``). The worktree keeps the
      checkout tidy; it is not a security boundary. ``untrusted=True`` refuses
      to run without an external ``isolation`` provider.
    * **Environment.** The command gets ``BASE_ENVIRONMENT`` plus ``env``, not
      this process's whole environment, so credentials are not passed on by
      default. ``inherit_env=True`` restores the old behaviour. The receipt
      lists the variable names, never their values.
    * **Verdict.** ``validation_passed`` means only that the host's command
      exited 0. Nothing here measures quality or performance, so
      ``verified_improvement`` is always ``False``; a recommendation needs
      measured evidence (an acceptance contract). The legacy ``status`` values
      (``accepted``, ``rejected``, ``cancelled``, ``error``) are unchanged.
    * **Integrity.** ``HEAD`` and the status of the original checkout are
      compared before and after; if either changed, the result is ``invalid``.
      ``cleanup`` reports whether the worktree and temporary files were removed.
    """
    if allow_execution is not True:
        raise TransformationError("execution is opt-in: pass allow_execution=True")
    if untrusted and isolation is None:
        raise TransformationError(
            "untrusted candidates run only through an external isolation provider; "
            "AgentLoop's worktree is not a sandbox"
        )
    if isolation is not None and not callable(getattr(isolation, "run", None)):
        raise TransformationError("isolation must provide run(...)")
    environment = validation_environment(env, inherit_env=inherit_env)
    if candidate.get("status") != "proposed":
        raise TransformationError("only a proposed candidate can be executed")
    evidence = candidate.get("evidence", {})
    if "resource_effects" in evidence and effect_contract is None:
        raise TransformationError("candidate replay requires the current resource effect guard")
    if "multi_run_flow" in evidence and multi_run_ir is None:
        raise TransformationError("candidate replay requires the original multi-run evidence")
    if "bounded_proof" in evidence and bounded_proof is None:
        raise TransformationError("candidate replay requires the original bounded proof model")
    if (
        not isinstance(validation, Sequence)
        or isinstance(validation, str)
        or not validation
        or not all(isinstance(part, str) and part for part in validation)
    ):
        raise TransformationError("validation must be a non-empty argv list of strings")
    if not 0 < timeout <= 3600:
        raise TransformationError("timeout must be between 0 and 3600 seconds")
    registry = registry or default_registry()
    root = Path(repo).resolve()
    inside = _git(["rev-parse", "--show-toplevel"], root)
    if inside.returncode != 0:
        raise TransformationError("repo must be a git checkout")
    status_before = _git(["status", "--porcelain=v1", "--untracked-files=all"], root).stdout
    head = _git(["rev-parse", "HEAD"], root).stdout.strip()

    result: dict[str, Any] = {
        "schema": EXECUTION_SCHEMA,
        "candidate_receipt_sha256": candidate["receipt_sha256"],
        "pass": candidate["pass"],
        "base_revision": head,
        "validation": list(validation),
        "runner": _runner_receipt(isolation, environment, inherit_env),
        "validation_passed": False,
        "verified_improvement": False,
        "verification": "validation_only: the host's command was run; quality and performance "
        "were not measured",
    }
    workdir = Path(tempfile.mkdtemp(prefix="agentloop-candidate-"))
    worktree = workdir / "checkout"
    added = _git(["worktree", "add", "--detach", str(worktree), "HEAD"], root)
    try:
        if added.returncode != 0:
            result.update({"status": "error", "reason": "could not create a worktree"})
            return result
        replay = propose(
            registry,
            candidate["pass"]["id"],
            candidate["request"],
            repo=worktree,
            trace=trace,
            multi_run_ir=multi_run_ir,
            effect_contract=effect_contract,
            bounded_proof=bounded_proof,
        )
        if replay.get("receipt_sha256") != candidate["receipt_sha256"]:
            if replay.get("status") == "abstained" and (
                effect_contract is not None or multi_run_ir is not None or bounded_proof is not None
            ):
                reason = "the source or guarded evidence no longer supports the proposal"
            else:
                reason = (
                    "the committed source differs from the proposed one; "
                    "commit or re-propose against HEAD"
                )
            result.update(
                {
                    "status": "rejected",
                    "reason": reason,
                    "replay_status": replay.get("status"),
                    "replay_reasons": replay.get("reasons", []),
                }
            )
            return result
        for relative, text in replay.get("_after", {}).items():
            located = _checkout_file(worktree, relative)
            if located is None:
                result.update({"status": "rejected", "reason": f"unsafe path {relative!r}"})
                return result
            with open(located[1], "w", encoding="utf-8", newline="") as handle:
                handle.write(text)
        diff = _git(["diff", "--no-color"], worktree).stdout
        if cancel is not None and cancel.is_set():
            result.update(
                {"diff": diff, "status": "cancelled", "reason": "cancelled before validation"}
            )
            return result
        outcome = _run_validation(
            list(validation), worktree, timeout, cancel, env=environment, isolation=isolation
        )
        result.update({"diff": diff, **outcome})
        result["validation_passed"] = outcome["status"] == "accepted"
        return result
    finally:
        removed = _git(["worktree", "remove", "--force", str(worktree)], root)
        pruned = _git(["worktree", "prune"], root)
        shutil.rmtree(workdir, ignore_errors=True)
        status_after = _git(["status", "--porcelain=v1", "--untracked-files=all"], root).stdout
        head_after = _git(["rev-parse", "HEAD"], root).stdout.strip()
        unchanged = status_after == status_before and head_after == head
        result["original_checkout_unchanged"] = unchanged
        result["original_head_unchanged"] = head_after == head
        result["rolled_back"] = not worktree.exists()
        result["cleanup"] = {
            "worktree_removed": not worktree.exists(),
            "worktree_remove_exit_code": removed.returncode,
            "worktree_prune_exit_code": pruned.returncode,
            "temporary_directory_removed": not workdir.exists(),
        }
        result["cleanup"]["complete"] = (
            result["cleanup"]["worktree_removed"]
            and result["cleanup"]["temporary_directory_removed"]
        )
        if not unchanged:
            # Something changed the real checkout while the candidate ran: the
            # validation may have tested a different tree, so its verdict
            # can't be relied on.
            result["status"] = "invalid"
            result["validation_passed"] = False
            result["reason"] = "the original checkout changed while the candidate ran " + (
                "(HEAD moved)" if head_after != head else "(files changed)"
            )


def _runner_receipt(
    isolation: IsolationProvider | None, environment: Mapping[str, str], inherit_env: bool
) -> dict[str, Any]:
    env = {"inherited": inherit_env, "names": sorted(environment)}
    if isolation is None:
        return {
            "kind": "trusted_host",
            "isolation": "none: the command runs on this machine as this user; the temporary "
            "worktree is not a security boundary",
            "environment": env,
        }
    try:
        described = dict(isolation.describe())
    except Exception as error:  # noqa: BLE001 - a provider's description is advisory
        described = {"error": f"describe() failed: {type(error).__name__}"}
    return {
        "kind": "external",
        "name": str(getattr(isolation, "name", type(isolation).__name__)),
        "isolation": described,
        "environment": env,
    }


def _run_validation(
    argv: list[str],
    cwd: Path,
    timeout: float,
    cancel: threading.Event | None = None,
    *,
    env: Mapping[str, str] | None = None,
    isolation: IsolationProvider | None = None,
) -> dict[str, Any]:
    from agentloop.process_tree import run_process_tree

    if isolation is None:
        run = run_process_tree(argv, cwd=cwd, timeout=timeout, cancel=cancel, env=env)
    else:
        try:
            run = dict(
                isolation.run(
                    argv, workspace=cwd, env=dict(env or {}), timeout=timeout, cancel=cancel
                )  # fmt: skip
            )
        except Exception as error:  # noqa: BLE001 - reported, never trusted as a pass
            return {
                "status": "error",
                "reason": f"the isolation provider failed ({type(error).__name__})",
            }
        if run.get("outcome") not in {"exited", "timed_out", "cancelled", "failed_to_start"}:
            return {"status": "error", "reason": "the isolation provider returned no valid outcome"}
        if run["outcome"] == "exited" and (
            isinstance(run.get("exit_code"), bool) or not isinstance(run.get("exit_code"), int)
        ):
            return {"status": "error", "reason": "the isolation provider returned no exit code"}
        run.setdefault("output_tail", "")
        run.setdefault("error", "unknown")
        run.setdefault("termination", {"method": "external", "process_tree_stopped": None})
        run["output_tail"] = str(run["output_tail"])[-2000:]
    outcome = run["outcome"]
    if outcome == "failed_to_start":
        return {"status": "error", "reason": f"validation could not start ({run['error']})"}
    if outcome == "timed_out":
        return {
            "status": "rejected",
            "reason": f"validation exceeded {timeout:g} seconds",
            "termination": run["termination"],
            "validation_output_tail": run["output_tail"],
        }
    if outcome == "cancelled":
        return {
            "status": "cancelled",
            "reason": "cancelled during validation",
            "termination": run["termination"],
            "validation_output_tail": run["output_tail"],
        }
    accepted = run["exit_code"] == 0
    return {
        "status": "accepted" if accepted else "rejected",
        "reason": None if accepted else f"validation exited with code {run['exit_code']}",
        "exit_code": run["exit_code"],
        "validation_output_tail": run["output_tail"],
    }


def candidate_json(candidate: Mapping[str, Any]) -> str:
    """The candidate as canonical JSON, without the internal file contents."""
    return _canonical({key: value for key, value in candidate.items() if key != "_after"})


__all__ = [
    "BASE_ENVIRONMENT",
    "EXECUTION_SCHEMA",
    "IsolationProvider",
    "JSON_SET",
    "MEMOIZE",
    "SCHEMA",
    "PassRegistry",
    "PassSpec",
    "TransformationError",
    "candidate_json",
    "conflicts",
    "default_registry",
    "execute_candidate",
    "propose",
    "validation_environment",
]
