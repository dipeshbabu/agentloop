from __future__ import annotations

import inspect
from collections.abc import Callable, Mapping, Sequence
from functools import wraps
from typing import Any, TypeVar

from agentloop import trace_agent, trace_tool_call
from agentloop.tracer import trace_model_call

F = TypeVar("F", bound=Callable[..., Any])


def _merge_metadata(
    metadata: dict[str, Any] | None, extra: dict[str, Any] | None = None
) -> dict[str, Any]:
    merged = {"integration": "langgraph"}
    if metadata:
        merged.update(metadata)
    if extra:
        merged.update(extra)
    return merged


_CONTENT_FIELDS = {"role", "input", "output", "required"}


def _content_role(content: Mapping[str, Any] | None) -> dict[str, Any] | None:
    """Validate a node's content declaration: {"role", "input", "output", "required"}."""
    if content is None:
        return None
    from agentloop.content_capture import ROLES

    if not isinstance(content, Mapping) or not set(content) <= _CONTENT_FIELDS:
        raise ValueError(f"content takes only {', '.join(sorted(_CONTENT_FIELDS))}")
    if content.get("role") not in ROLES:
        raise ValueError(f"content role must be one of {', '.join(sorted(ROLES))}")
    for key in ("input", "output"):
        if not isinstance(content.get(key), str) or not content[key]:
            raise ValueError(f"content {key} must name a state key")
    if type(content.get("required", False)) is not bool:
        raise ValueError("content required must be a boolean")
    return {"required": False, **content}


def _capture_node(step: str, content: Mapping[str, Any], args: tuple, result: Any,
                  failed: str | None = None) -> None:  # fmt: skip
    from agentloop.content_capture import active_policy, capture
    from agentloop.content_fingerprints import _MISSING

    if active_policy() is None:
        return
    state = args[0] if args and isinstance(args[0], Mapping) else {}
    value = state.get(content["input"], _MISSING)
    # A node returns a state update. Only a value it actually returns is its output;
    # a node that leaves the key out (or uses a reducer) isn't guessed at.
    output = result.get(content["output"], _MISSING) if isinstance(result, Mapping) else _MISSING
    if failed is None and output is _MISSING:
        failed = "missing_output"
    capture(step, content["role"], value, output, required=content["required"], failed=failed)


def trace_node(
    name: str | None = None,
    metadata: dict[str, Any] | None = None,
    *,
    content: Mapping[str, Any] | None = None,
) -> Callable[[F], F]:
    """Wrap a LangGraph node function as an AgentLoop node span.

    This is dependency-free: it works for normal callables, async callables, or
    LangGraph node functions without importing LangGraph inside AgentLoop.

    ``content`` opts the node into content fingerprints (see
    ``agentloop.content_capture``): ``{"role": "check", "input": "draft",
    "output": "draft"}`` names the state key the node reads and the key of the
    update it returns. Nothing is captured outside a ``content_capture`` block.
    A node with a ``check``, ``rewrite`` or ``rephrase`` role is recorded as a
    model span, which is what the content rules compare.
    """
    role = _content_role(content)

    def decorator(fn: F) -> F:
        step_name = name or getattr(fn, "__name__", "langgraph_node")
        step_metadata = _merge_metadata(metadata, {"node_name": step_name})
        model_span = role is not None and role["role"] in {"check", "rewrite", "rephrase"}

        def span() -> Any:
            if model_span:
                return trace_model_call(step_name, metadata=step_metadata)
            return trace_tool_call(step_name, metadata=step_metadata)

        if inspect.iscoroutinefunction(fn):

            @wraps(fn)
            async def async_wrapper(*args: Any, **kwargs: Any) -> Any:
                with span():
                    try:
                        result = await fn(*args, **kwargs)
                    except BaseException:
                        if role is not None:
                            _capture_node(step_name, role, args, None, "call_failed")
                        raise
                    if role is not None:
                        _capture_node(step_name, role, args, result)
                    return result

            return async_wrapper  # type: ignore[return-value]

        @wraps(fn)
        def wrapper(*args: Any, **kwargs: Any) -> Any:
            with span():
                try:
                    result = fn(*args, **kwargs)
                except BaseException:
                    if role is not None:
                        _capture_node(step_name, role, args, None, "call_failed")
                    raise
                if role is not None:
                    _capture_node(step_name, role, args, result)
                return result

        return wrapper  # type: ignore[return-value]

    return decorator


def instrument_state_graph(
    graph: Any,
    metadata: dict[str, Any] | None = None,
    *,
    content: Mapping[str, Mapping[str, Any]] | None = None,
) -> Any:
    """Monkey-patch a LangGraph StateGraph-like builder so add_node auto-wraps nodes.

    Usage:
        builder = StateGraph(State)
        instrument_state_graph(builder)
        builder.add_node("retrieve", retrieve_fn)  # automatically traced

    The function intentionally accepts `Any` so AgentLoop does not need LangGraph
    as a dependency. It expects the object to expose an `add_node(name, action, ...)`
    method and an empty `nodes` mapping or sequence. Call this before adding any
    nodes; late instrumentation raises instead of silently producing partial traces.

    ``content`` maps node names to content declarations, as for ``trace_node``.
    """
    roles = {node: _content_role(value) for node, value in (content or {}).items()}

    if getattr(graph, "_agentloop_instrumented", False):
        return graph
    original_add_node = getattr(graph, "add_node", None)
    if original_add_node is None or not callable(original_add_node):
        raise TypeError("Expected a LangGraph-like object with callable add_node(...).")
    nodes = getattr(graph, "nodes", None)
    if not isinstance(nodes, Mapping | Sequence) or isinstance(nodes, str | bytes | bytearray):
        raise TypeError("Expected a LangGraph-like builder with a nodes mapping or sequence.")
    if nodes:
        raise ValueError(
            "Call instrument_state_graph() before add_node(); this builder already contains "
            "nodes. Create a new builder and instrument it before adding nodes, or wrap node "
            "functions with trace_node() explicitly before registering them."
        )

    @wraps(original_add_node)
    def add_node(name: str, action: Any = None, *args: Any, **kwargs: Any) -> Any:
        wrapped_action = action
        if callable(action):
            wrapped_action = trace_node(
                str(name),
                _merge_metadata(metadata, {"auto_instrumented": True}),
                content=roles.get(str(name)),
            )(action)
        return original_add_node(name, wrapped_action, *args, **kwargs)

    setattr(graph, "add_node", add_node)
    setattr(graph, "_agentloop_instrumented", True)
    return graph


class TracedRunnable:
    """Small wrapper for compiled LangGraph apps/runnables.

    It creates an AgentLoop trace around `.invoke(...)`, `.ainvoke(...)`, `.stream(...)`,
    and `.astream(...)` while delegating every other attribute to the wrapped app.
    """

    def __init__(
        self, app: Any, name: str = "langgraph_app", metadata: dict[str, Any] | None = None
    ):
        self.app = app
        self.name = name
        self.metadata = _merge_metadata(metadata, {"runnable": True})
        self.last_trace = None

    def __getattr__(self, item: str) -> Any:
        return getattr(self.app, item)

    def invoke(self, *args: Any, **kwargs: Any) -> Any:
        with trace_agent(self.name, metadata=self.metadata) as trace:
            result = self.app.invoke(*args, **kwargs)
        self.last_trace = trace
        return result

    async def ainvoke(self, *args: Any, **kwargs: Any) -> Any:
        with trace_agent(self.name, metadata=self.metadata) as trace:
            result = await self.app.ainvoke(*args, **kwargs)
        self.last_trace = trace
        return result

    def stream(self, *args: Any, **kwargs: Any) -> Any:
        with trace_agent(self.name, metadata=self.metadata) as trace:
            for item in self.app.stream(*args, **kwargs):
                yield item
        self.last_trace = trace

    async def astream(self, *args: Any, **kwargs: Any) -> Any:
        with trace_agent(self.name, metadata=self.metadata) as trace:
            async for item in self.app.astream(*args, **kwargs):
                yield item
        self.last_trace = trace

    def export_last_trace(self, path: str) -> None:
        if self.last_trace is None:
            raise RuntimeError("No trace recorded yet. Call invoke/ainvoke/stream/astream first.")
        self.last_trace.export_json(path)


def trace_runnable(
    app: Any, name: str = "langgraph_app", metadata: dict[str, Any] | None = None
) -> TracedRunnable:
    """Wrap a compiled LangGraph app/runnable with AgentLoop tracing."""

    return TracedRunnable(app=app, name=name, metadata=metadata)
