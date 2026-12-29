"""Discover a smoke server's OS-assigned port and wait for its health endpoint."""

from __future__ import annotations

import http.client
import re
import time
from contextlib import closing
from pathlib import Path

# uvicorn and the pinned llama.cpp server both announce their bound address.
# Require a complete port, even when the child has written only part of a line.
_LISTENER = re.compile(
    rb"(?:Uvicorn running|listening) on http://127\.0\.0\.1:(\d{1,5})(?=\s|\x1b)"
)


def wait_for_loopback(process, log_path: Path, *, timeout: float) -> int:
    """Only probe the local endpoint announced by the live child."""
    deadline = time.monotonic() + timeout
    port = None
    with log_path.open("rb") as log:
        pending = b""
        while time.monotonic() < deadline:
            if process.poll() is not None:
                raise RuntimeError(f"Server exited before readiness. See {log_path}")
            if port is None:
                pending += log.read(65_536)
                match = _LISTENER.search(pending)
                if match:
                    port = int(match[1])
                    if not 1 <= port <= 65_535:
                        raise RuntimeError(f"Server announced an invalid port. See {log_path}")
                pending = pending[-128:]
            if port is not None:
                try:
                    with closing(
                        http.client.HTTPConnection("127.0.0.1", port, timeout=2)
                    ) as client:
                        client.request("GET", "/health")
                        with client.getresponse() as response:
                            if response.status == 200 and process.poll() is None:
                                return port
                except (OSError, http.client.HTTPException):
                    # The parent can bind before the workers or local model are ready.
                    pass
            time.sleep(0.2)
    raise RuntimeError(f"Server did not become healthy before the deadline. See {log_path}")
