"""A loopback-only llama.cpp chat client that records each call as one model span.

The only change from the December 2026 harness: each call reports the token
counts the server returned, with ``record_model_usage``. December's spans had
none (``unavailable``), so findings that need token counts couldn't apply.

``content=(role, input_value, transform)`` fingerprints the call for
``agentloop.content_capture``: ``transform(text)`` is the step's output, such
as the checked draft. Capture happens only inside a ``content_capture`` block.
"""

from __future__ import annotations

import json
import os
import urllib.request
from collections.abc import Callable
from typing import Any
from urllib.parse import urlsplit

from agentloop.content_capture import capture
from agentloop.tracer import record_model_usage, trace_model_call

URLS = {
    "large": os.environ.get("BENCH_LARGE_URL", "http://127.0.0.1:8766"),
    "small": os.environ.get("BENCH_SMALL_URL", "http://127.0.0.1:8767"),
}
NAMES = {"large": "Qwen3-4B-Instruct-2507-Q4_K_M", "small": "qwen2.5-1.5b-instruct-q4_k_m"}


class LocalModel:
    def __init__(self, size: str) -> None:
        parsed = urlsplit(URLS[size])
        if parsed.scheme != "http" or parsed.hostname != "127.0.0.1":
            raise ValueError("benchmark inference must use a loopback HTTP endpoint")
        self.url = URLS[size].rstrip("/") + "/v1/chat/completions"
        self.name = NAMES[size]

    def chat(self, step: str, messages: list[dict], *, max_tokens: int, json_mode: bool = False,
             content: tuple[str, Any, Callable[[str], Any]] | None = None) -> str:  # fmt: skip
        payload: dict[str, Any] = {"messages": messages, "temperature": 0, "seed": 0,
                                   "max_tokens": max_tokens, "cache_prompt": False}  # fmt: skip
        if json_mode:
            payload["response_format"] = {"type": "json_object"}
        metadata = {"agentloop.effects": {"effect": "none", "deterministic": True}}
        with trace_model_call(step, model=self.name, metadata=metadata):
            request = urllib.request.Request(
                self.url, data=json.dumps(payload).encode("utf-8"),
                headers={"Content-Type": "application/json"},
            )  # fmt: skip
            with urllib.request.urlopen(request, timeout=300) as response:  # nosec B310 - loopback
                data = json.load(response)
            text = data["choices"][0]["message"]["content"] or ""
            usage = data.get("usage") or {}
            metadata["usage"] = {"prompt_tokens": usage.get("prompt_tokens"),
                                 "completion_tokens": usage.get("completion_tokens")}  # fmt: skip
            if isinstance(usage.get("prompt_tokens"), int) and isinstance(
                usage.get("completion_tokens"), int
            ):
                record_model_usage(usage["prompt_tokens"], usage["completion_tokens"])
            if content is not None:
                role, value, transform = content
                capture(step, role, value, transform(text))
        return text


_MODELS: dict[str, LocalModel] = {}


def model_for(size: str) -> LocalModel:
    if size not in _MODELS:
        _MODELS[size] = LocalModel(size)
    return _MODELS[size]
