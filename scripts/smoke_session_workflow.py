"""Run one optimization session through the CLI and through stdio MCP, and compare (issue #441).

Both paths go plan -> approve -> run -> review on the same fresh agent. Each
gets its own output directory, so the plan ids differ, but the structured
verdicts must match. The script also checks that both fail closed:

- a wrong or stale approval is refused;
- a read-only MCP server has no execution tools;
- a malformed approval is rejected;
- a session interrupted by the MCP time limit isn't reported as verified.

Usage, with an installed wheel (as CI runs it):

    .venv/bin/python -I scripts/smoke_session_workflow.py --agentloop .venv/bin/agentloop

Without ``--agentloop`` it runs the CLI from the current interpreter.
"""

from __future__ import annotations

import argparse
import importlib.util
import json
import queue
import shutil
import subprocess  # nosec B404 - fixed argv lists, never a shell
import sys
import tempfile
import threading
import time
from pathlib import Path
from typing import Any

FIXTURE = Path(__file__).resolve().parents[1] / "tests" / "session_fixture.py"


def require(condition: bool, message: str) -> None:
    if not condition:
        raise RuntimeError(message)


def _fixture():
    # Loaded by path, so an installed wheel's agentloop is used, not the checkout's.
    spec = importlib.util.spec_from_file_location("session_fixture", FIXTURE)
    require(spec is not None and spec.loader is not None, "cannot load the session fixture")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def cli(command: list[str], *args: str, cwd: Path) -> subprocess.CompletedProcess[str]:
    return subprocess.run(  # nosec B603 - fixed argv
        [*command, *args], capture_output=True, text=True, encoding="utf-8", cwd=cwd,
        timeout=900,
    )  # fmt: skip


class Mcp:
    """A stdio MCP client for one server process."""

    def __init__(self, command: list[str], root: Path, *extra: str) -> None:
        self.process = subprocess.Popen(  # nosec B603 - fixed argv
            [*command, "mcp", "--root", str(root), *extra],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            text=True, encoding="utf-8",
        )  # fmt: skip
        self.responses: queue.Queue[dict[str, Any]] = queue.Queue()
        threading.Thread(target=self._read, daemon=True).start()
        self.next_id = 0
        init = self.request("initialize", {"protocolVersion": "2025-06-18", "capabilities": {},
                                           "clientInfo": {"name": "smoke", "version": "1"}})  # fmt: skip
        require("result" in init, f"initialize failed: {init}")
        self.notify("notifications/initialized")

    def _read(self) -> None:
        require(self.process.stdout is not None, "the server has no stdout")
        for line in self.process.stdout:
            if line.strip():
                self.responses.put(json.loads(line))

    def notify(self, method: str, params: dict | None = None) -> None:
        require(self.process.stdin is not None, "the server has no stdin")
        message = {"jsonrpc": "2.0", "method": method, **({"params": params} if params else {})}
        self.process.stdin.write(json.dumps(message) + "\n")
        self.process.stdin.flush()

    def request(self, method: str, params: dict, timeout: float = 900) -> dict[str, Any]:
        require(self.process.stdin is not None, "the server has no stdin")
        self.next_id += 1
        identity = self.next_id
        message = {"jsonrpc": "2.0", "id": identity, "method": method, "params": params}
        self.process.stdin.write(json.dumps(message) + "\n")
        self.process.stdin.flush()
        end = time.monotonic() + timeout
        while time.monotonic() < end:
            try:
                response = self.responses.get(timeout=0.5)
            except queue.Empty:
                continue
            if response.get("id") == identity:
                return response
        raise RuntimeError(f"no response to {method} within {timeout} s")

    def tool(self, name: str, arguments: dict, timeout: float = 900) -> dict[str, Any]:
        response = self.request("tools/call", {"name": name, "arguments": arguments}, timeout)
        if "error" in response:
            return {"protocol_error": response["error"]["message"]}
        result = response["result"]
        if result.get("isError"):
            return {"tool_error": result["content"][0]["text"]}
        return result["structuredContent"]["result"]

    def tools(self) -> set[str]:
        return {tool["name"] for tool in self.request("tools/list", {})["result"]["tools"]}

    def close(self) -> None:
        if self.process.stdin:
            self.process.stdin.close()
        try:
            self.process.wait(timeout=30)
        except subprocess.TimeoutExpired:
            self.process.kill()


def comparable(review: dict[str, Any]) -> dict[str, Any]:
    """The parts of a review that must agree between two runs of the same plan."""
    return {
        "verdict": review["verdict"],
        "verified_improvement": review["verified_improvement"],
        "recommendation": review["recommendation"],
        "acceptance": review["measured"]["acceptance"],
        "bindings": [(b["rule_id"], b.get("pass"), b["status"]) for b in review["bindings"]],
        "diffs": {name: c["diff"] for name, c in review["candidates"].items()},
        "applied": review["applied"],
    }


def run_flow(command: list[str], workdir: Path) -> dict[str, Any]:
    fixture = _fixture()
    config = fixture.verifying(workdir, needed=False)
    relative = config.relative_to(workdir).as_posix()

    # CLI: plan, refuse a wrong and a stale approval, run, status, review.
    plan = json.loads(cli(command, "session", "plan", relative, "--out", "cli-out", "--json",
                          cwd=workdir).stdout)  # fmt: skip
    require(plan["dry_run"] and not (workdir / "cli-out").exists(), "plan must run nothing")
    wrong = cli(command, "session", "run", relative, "--out", "cli-out", "--approve", "0" * 64,
                cwd=workdir)  # fmt: skip
    require(
        wrong.returncode == 2 and "doesn't match" in wrong.stderr, f"wrong approval ran: {wrong}"
    )
    stale_config = workdir / "stale.config.json"
    data = json.loads(config.read_text(encoding="utf-8"))
    stale_config.write_text(json.dumps({**data, "timeout_s": 59}), encoding="utf-8")
    stale = cli(command, "session", "run", stale_config.name, "--out", "cli-out",
                "--approve", plan["plan_id"], cwd=workdir)  # fmt: skip
    require(stale.returncode == 2, f"a changed config ran under an old approval: {stale}")
    ran = cli(command, "session", "run", relative, "--out", "cli-out", "--approve",
              plan["plan_id"], cwd=workdir)  # fmt: skip
    require(ran.returncode == 0, f"approved run failed: {ran.stderr}")
    status = json.loads(cli(command, "session", "status", "cli-out", "--json", cwd=workdir).stdout)
    require(status["finished"] and status["integrity"]["intact"], f"bad status: {status}")
    reviewed = cli(command, "session", "review", "cli-out", "--json", cwd=workdir)
    cli_review = json.loads(reviewed.stdout)
    require(reviewed.returncode == (0 if cli_review["verified_improvement"] else 1),
            "review's exit code must follow verified_improvement")  # fmt: skip

    # MCP, read-only: plans and reads, but can't execute.
    readonly = Mcp(command, workdir)
    try:
        tools = readonly.tools()
        require({"session_plan", "session_status", "session_report"} <= tools, f"tools: {tools}")
        require(not {"session_run", "session_resume"} & tools, "read-only server can execute")
        refused = readonly.tool(
            "session_run", {"config": relative, "out": "x", "approve": "0" * 64}
        )
        require("protocol_error" in refused and not (workdir / "x").exists(), "read-only ran")
        require(readonly.tool("session_report", {"directory": "cli-out"})["verdict"]
                == cli_review["verdict"], "MCP report differs from CLI review")  # fmt: skip
    finally:
        readonly.close()

    # MCP with execution: plan, malformed approval, run, report.
    server = Mcp(command, workdir, "--allow-execution", "--timeout", "900")
    try:
        mcp_plan = server.tool("session_plan", {"config": relative, "out": "mcp-out"})
        require(mcp_plan["plan_id"] != plan["plan_id"], "a plan must name its output directory")
        bad = server.tool("session_run", {"config": relative, "out": "mcp-out", "approve": "yes"})
        require(
            "tool_error" in bad and not (workdir / "mcp-out").exists(), "malformed approval ran"
        )
        mcp_review = server.tool("session_run", {"config": relative, "out": "mcp-out",
                                                 "approve": mcp_plan["plan_id"]})  # fmt: skip
        require("tool_error" not in mcp_review, f"MCP run failed: {mcp_review}")
        report = server.tool("session_report", {"directory": "mcp-out"})
        require(comparable(report) == comparable(mcp_review), "session_report differs from run")
    finally:
        server.close()

    require(comparable(cli_review) == comparable(mcp_review),
            f"CLI and MCP verdicts differ:\n{comparable(cli_review)}\n{comparable(mcp_review)}")  # fmt: skip

    # A run cut off by the MCP time limit is interrupted, never verified. Its runner
    # sleeps, so the limit is reached on any machine.
    slow = workdir / "slow.config.json"
    slow.write_text(json.dumps({**data, "runner": ["{python}", "-c", "import time; time.sleep(60)"]}),
                    encoding="utf-8")  # fmt: skip
    short = Mcp(command, workdir, "--allow-execution", "--timeout", "3")
    try:
        cut_plan = short.tool("session_plan", {"config": slow.name, "out": "cut-out"})
        started = time.monotonic()
        cut = short.tool("session_run", {"config": slow.name, "out": "cut-out",
                                         "approve": cut_plan["plan_id"]}, timeout=120)  # fmt: skip
        require(time.monotonic() - started < 30, "the time limit didn't stop the runner")
        require(cut.get("status") == "interrupted", f"expected an interrupted run: {cut}")
        cut_report = short.tool("session_report", {"directory": "cut-out"})
        require(cut_report["verified_improvement"] is False, "an unfinished session was verified")
    finally:
        short.close()
    return {"cli": comparable(cli_review), "mcp": comparable(mcp_review),
            "interrupted": cut["reason"]}  # fmt: skip


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--agentloop", help="The installed agentloop executable to test.")
    args = parser.parse_args(argv)
    if shutil.which("git") is None:
        raise SystemExit("git is required")
    executable = shutil.which(args.agentloop) if args.agentloop else None
    if args.agentloop and executable is None:
        raise SystemExit(f"{args.agentloop} is not an executable")
    command = (
        [str(Path(executable).resolve())]
        if executable
        else [sys.executable, "-c", "from agentloop.entrypoint import app; app()"]
    )
    with tempfile.TemporaryDirectory() as directory:
        result = run_flow(command, Path(directory))
    print(json.dumps(result, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
