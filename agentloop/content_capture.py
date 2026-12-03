"""Opt-in, role-aware content fingerprint capture for decorated steps (issue #440).

:func:`agentloop.content_fingerprints.record_content` needs a call in every
step. This module records the same keyed fingerprints from a declaration, and
only the value that matches the step's role, never a whole prompt or payload:

```python
from agentloop import traceable
from agentloop.content_capture import CapturePolicy, capture_content, content_capture


@traceable(kind="model", name="verify_answer")
@capture_content(role="check", input="draft")
def verify(draft, question): ...


@traceable(kind="tool", name="retrieve")
@capture_content(role="retrieve", input="query")
def retrieve(query, top_k=5): ...


with content_capture(CapturePolicy()):
    run_agent()
```

| Role | Input | Output |
| --- | --- | --- |
| ``check`` | the draft being checked | the checked draft |
| ``rewrite`` | the draft being revised | the revised draft |
| ``rephrase`` | the query being rewritten | the new query |
| ``retrieve`` | the query | the results, one item per result |

Nothing is captured outside a ``content_capture`` block: the decorator then
only calls the function, and the trace is the same as without it. Inside one:

* Mapping keys that look like credentials (``api_key``, ``token``,
  ``password``, ``authorization`` and similar) are dropped before hashing,
  and ``CapturePolicy.redact`` can change or drop any other value.
* A value whose canonical form is larger than ``max_bytes`` isn't
  fingerprinted, and neither is a generator that yields more than
  ``MAX_ITEMS`` items.
* Unsupported types, calls that raise and generators that stop early are
  skipped, never guessed.

Every skip is counted in ``trace.metadata["agentloop.content_capture"]``, so a
reader knows which steps lack evidence. Rules and passes treat a step without
a record as unknown.

Digests use the trace's private key (see :mod:`agentloop.content_fingerprints`).
They can't be compared across traces, and
:func:`~agentloop.content_fingerprints.rotate_content_key` starts a new scope
inside one trace.
"""

from __future__ import annotations

import inspect
import re
import threading
from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from functools import wraps
from typing import Any, TypeVar

from agentloop.content_fingerprints import _MISSING, MAX_ITEMS, _canonical, record_content

F = TypeVar("F", bound=Callable[..., Any])
COVERAGE_KEY = "agentloop.content_capture"
COVERAGE_SCHEMA = "agentloop.content_capture/v1"
ROLES = {
    "check": ("draft", "checked draft"),
    "rewrite": ("draft", "revised draft"),
    "rephrase": ("query", "rewritten query"),
    "retrieve": ("query", "results"),
}
#: The span kind each role is normally recorded as.
ROLE_KIND = {"check": "model", "rewrite": "model", "rephrase": "model", "retrieve": "tool"}
DEFAULT_MAX_BYTES = 65_536
CREDENTIAL_KEYS = re.compile(
    r"(api[_-]?key|token|secret|password|passwd|passphrase|authorization|auth[_-]?header|"
    r"cookie|credential|private[_-]?key|session[_-]?id)",
    re.IGNORECASE,
)
SKIP_REASONS = (
    "too_large",
    "unsupported_type",
    "redacted",
    "call_failed",
    "incomplete_stream",
    "missing_input",
    "missing_output",
    "no_span",
)

_POLICY: ContextVar[CapturePolicy | None] = ContextVar("agentloop_content_capture", default=None)
_LOCK = threading.Lock()


@dataclass(frozen=True)
class CapturePolicy:
    """What a ``content_capture`` block records.

    ``roles`` limits capture to some roles. ``redact(role, side, value)`` runs
    before hashing; return the value to fingerprint, or
    :data:`DROP` to skip the step. ``drop_keys`` is the pattern of mapping keys
    removed at any depth before hashing.
    """

    roles: frozenset[str] = frozenset(ROLES)
    max_bytes: int = DEFAULT_MAX_BYTES
    redact: Callable[[str, str, Any], Any] | None = field(default=None, compare=False)
    drop_keys: re.Pattern[str] = CREDENTIAL_KEYS

    def __post_init__(self) -> None:
        unknown = set(self.roles) - set(ROLES)
        if unknown:
            raise ValueError(f"unknown roles: {', '.join(sorted(unknown))}")
        if type(self.max_bytes) is not int or not 1 <= self.max_bytes <= 10_000_000:
            raise ValueError("max_bytes must be an integer from 1 to 10,000,000")
        if self.redact is not None and not callable(self.redact):
            raise TypeError("redact must be callable")

    def describe(self) -> dict[str, Any]:
        return {
            "roles": sorted(self.roles),
            "max_bytes": self.max_bytes,
            "redact": self.redact is not None,
            "drop_keys": self.drop_keys.pattern,
        }


#: Returned by a ``redact`` hook to skip fingerprinting a step.
DROP: Any = object()


@contextmanager
def content_capture(policy: CapturePolicy | None = None) -> Iterator[CapturePolicy]:
    """Capture role-declared fingerprints inside this block (this context and its copies)."""
    active = policy if policy is not None else CapturePolicy()
    if not isinstance(active, CapturePolicy):
        raise TypeError("policy must be a CapturePolicy")
    token = _POLICY.set(active)
    try:
        yield active
    finally:
        _POLICY.reset(token)


def active_policy() -> CapturePolicy | None:
    return _POLICY.get()


# Recording ------------------------------------------------------------------------------


class _SkipError(Exception):
    def __init__(self, reason: str) -> None:
        self.reason = reason


def _drop_keys(value: Any, pattern: re.Pattern[str], depth: int = 0) -> Any:
    if depth > 32:
        return value
    if isinstance(value, Mapping):
        return {
            key: _drop_keys(item, pattern, depth + 1)
            for key, item in value.items()
            if not (isinstance(key, str) and pattern.search(key))
        }
    if isinstance(value, list | tuple):
        return [_drop_keys(item, pattern, depth + 1) for item in value]
    return value


def _prepare(policy: CapturePolicy, role: str, side: str, value: Any) -> Any:
    value = _drop_keys(value, policy.drop_keys)
    if policy.redact is not None:
        value = policy.redact(role, side, value)
        if value is DROP:
            raise _SkipError("redacted")
    try:
        size = len(_canonical(value))
    except (TypeError, ValueError):
        raise _SkipError("unsupported_type") from None
    if size > policy.max_bytes:
        raise _SkipError("too_large")
    return value


def _coverage(name: str, outcome: str, policy: CapturePolicy) -> None:
    from agentloop.tracer import current_trace

    trace = current_trace()
    if trace is None:
        return
    with _LOCK:
        coverage = trace.metadata.get(COVERAGE_KEY)
        if not isinstance(coverage, dict):
            coverage = {
                "schema": COVERAGE_SCHEMA,
                "policy": policy.describe(),
                "captured": 0,
                "skipped": dict.fromkeys(SKIP_REASONS, 0),
                "steps": {},
            }
            trace.metadata[COVERAGE_KEY] = coverage
        step = coverage["steps"].setdefault(name, {"captured": 0, "skipped": 0})
        if outcome == "captured":
            coverage["captured"] += 1
            step["captured"] += 1
        else:
            coverage["skipped"][outcome] += 1
            step["skipped"] += 1


def capture(
    name: str, role: str, input: Any = _MISSING, output: Any = _MISSING, *,
    required: bool = False, failed: str | None = None,
) -> bool:  # fmt: skip
    """Fingerprint one step's role values on the active span, if capture is on.

    Adapters call this; ``failed`` names a skip reason instead of recording.
    Returns whether a record was written.
    """
    policy = _POLICY.get()
    if policy is None or role not in policy.roles:
        return False
    try:
        if failed is not None:
            raise _SkipError(failed)
        if input is _MISSING:
            raise _SkipError("missing_input")
        values = {"input": _prepare(policy, role, "input", input)}
        if output is not _MISSING:
            values["output"] = _prepare(policy, role, "output", output)
        if not record_content(required=required, **values):
            raise _SkipError("no_span")
    except _SkipError as skip:
        _coverage(name, skip.reason, policy)
        return False
    _coverage(name, "captured", policy)
    return True


# The decorator --------------------------------------------------------------------------


def _stream_skip(items: list[Any], done: bool) -> str | None:
    """Why a generator's yielded items can't be fingerprinted, if they can't.

    Only the first ``MAX_ITEMS + 1`` items are kept. A longer stream would be
    fingerprinted by a prefix, and two streams that share it would look equal.
    """
    if not done:
        return "incomplete_stream"
    return "too_large" if len(items) > MAX_ITEMS else None


def capture_content(
    *, role: str, input: str, output: str | None = None, required: bool = False,
    name: str | None = None,
) -> Callable[[F], F]:  # fmt: skip
    """Declare which argument and result a step's fingerprint covers.

    ``input`` names the parameter holding the role's input. ``output`` names a
    key of a returned mapping; without it the whole return value is the
    output. Put this decorator *under* ``@traceable`` (or inside any span) so
    the record goes on that span. Coverage counts are keyed by ``name``,
    which defaults to the function's name. Generators record the yielded items once
    they are exhausted.
    """
    if role not in ROLES:
        raise ValueError(f"role must be one of {', '.join(sorted(ROLES))}")
    if not isinstance(input, str) or not input:
        raise ValueError("input must name a parameter")
    if type(required) is not bool:
        raise TypeError("required must be a boolean")

    def decorator(func: F) -> F:
        signature = inspect.signature(func)
        if input not in signature.parameters:
            raise ValueError(f"{func.__qualname__} has no parameter {input!r}")
        step = name or func.__name__

        def chosen(args: tuple[Any, ...], kwargs: dict[str, Any]) -> Any:
            try:
                bound = signature.bind(*args, **kwargs)
            except TypeError:
                return _MISSING
            bound.apply_defaults()
            return bound.arguments.get(input, _MISSING)

        def result_of(value: Any) -> Any:
            if output is None:
                return value
            if isinstance(value, Mapping) and output in value:
                return value[output]
            return _MISSING

        def finish(args, kwargs, value=_MISSING, failed=None):
            if _POLICY.get() is None:
                return
            out = result_of(value) if failed is None else _MISSING
            if failed is None and out is _MISSING:
                failed = "missing_output"
            capture(step, role, chosen(args, kwargs), out, required=required, failed=failed)

        if inspect.isasyncgenfunction(func):

            @wraps(func)
            async def async_gen_wrapper(*args: Any, **kwargs: Any) -> Any:
                items: list[Any] = []
                done = False
                try:
                    async for item in func(*args, **kwargs):
                        if len(items) <= MAX_ITEMS:
                            items.append(item)
                        yield item
                    done = True
                finally:
                    finish(args, kwargs, items, _stream_skip(items, done))

            return async_gen_wrapper  # type: ignore[return-value]

        if inspect.isgeneratorfunction(func):

            @wraps(func)
            def gen_wrapper(*args: Any, **kwargs: Any) -> Any:
                items: list[Any] = []
                done = False
                try:
                    for item in func(*args, **kwargs):
                        if len(items) <= MAX_ITEMS:
                            items.append(item)
                        yield item
                    done = True
                finally:
                    finish(args, kwargs, items, _stream_skip(items, done))

            return gen_wrapper  # type: ignore[return-value]

        if inspect.iscoroutinefunction(func):

            @wraps(func)
            async def async_wrapper(*args: Any, **kwargs: Any) -> Any:
                try:
                    value = await func(*args, **kwargs)
                except BaseException:
                    finish(args, kwargs, failed="call_failed")
                    raise
                finish(args, kwargs, value)
                return value

            return async_wrapper  # type: ignore[return-value]

        @wraps(func)
        def wrapper(*args: Any, **kwargs: Any) -> Any:
            try:
                value = func(*args, **kwargs)
            except BaseException:
                finish(args, kwargs, failed="call_failed")
                raise
            finish(args, kwargs, value)
            return value

        return wrapper  # type: ignore[return-value]

    return decorator


def coverage(trace: Any) -> dict[str, Any] | None:
    """The capture coverage recorded on a trace, or ``None`` when capture never ran."""
    value = (getattr(trace, "metadata", None) or {}).get(COVERAGE_KEY)
    return value if isinstance(value, dict) else None


__all__ = [
    "COVERAGE_KEY",
    "CREDENTIAL_KEYS",
    "DROP",
    "ROLES",
    "ROLE_KIND",
    "CapturePolicy",
    "active_policy",
    "capture",
    "capture_content",
    "content_capture",
    "coverage",
]
