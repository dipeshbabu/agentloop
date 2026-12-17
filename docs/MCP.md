# Coding agents (MCP)

`agentloop mcp` runs a local [Model Context Protocol](https://modelcontextprotocol.io)
server over stdio. A coding agent that supports MCP can use it to inspect your
traces, findings, source locations and candidate changes. It uses the same APIs
as the CLI, and adds no dependencies.

```bash
agentloop mcp --root .
```

These are examples for two agents that support MCP. They aren't official
integrations with either product.

=== "Claude Code"

    ```bash
    claude mcp add agentloop -- agentloop mcp --root .
    ```

    Or commit a `.mcp.json` at the repository root:

    ```json
    {
      "mcpServers": {
        "agentloop": {"command": "agentloop", "args": ["mcp", "--root", "."]}
      }
    }
    ```

=== "Codex"

    In `~/.codex/config.toml`:

    ```toml
    [mcp_servers.agentloop]
    command = "agentloop"
    args = ["mcp", "--root", "/path/to/repo"]
    ```

An agent skill that explains how to use the tools is in
[`examples/agent_skills/agentloop/SKILL.md`](../examples/agent_skills/agentloop/SKILL.md).
Copy it into your agent's skills directory.

## Tools

| Tool | What it returns | Writes anything |
| --- | --- | --- |
| `list_traces` | JSON files under the root, or a subdirectory | No |
| `trace_summary` | Runtime, operation counts and models | No |
| `findings` | Ranked findings with their evidence | No |
| `patch_plan` | The dry-run [patch plan](SOURCE_PROVENANCE.md#how-patch-plans-use-it), with source locations | No |
| `execution_ir` | The [execution IR](EXECUTION_IR.md) | No |
| `timing_sensitivity` | [Simulated](TIMING_SENSITIVITY.md) critical-path gains | No |
| `propose_transformation` | A dry-run [transformation](TRANSFORMATIONS.md) candidate with its diff | No |
| `session_plan` | A dry-run [optimization session](OPTIMIZATION_SESSION.md) plan and its `plan_id` | No |
| `session_status` | A session's state, progress and whether its records are intact | No |
| `session_report` | A session's verdict and evidence, and `verified_improvement` | No |
| `policy_evaluate` | The [offline evaluation report](OFFLINE_POLICY_EVALUATION.md) for frozen policy artifacts | No |
| `experience_inspect` | Outcome counts and coverage for a project-scoped experience snapshot | No |
| `learning_status`, `learning_report` | A pinned round's state, proposed ordering, evaluation, and review | No |
| `strategy_audit` | Reviewed ordering versions and rollback receipts in one scope | No |
| `learning_fit` | Fits or resumes an inactive proposal from pinned snapshots | Yes, with the exact approved round plan. Off by default. |
| `execute_candidate` | The candidate validated in a temporary git worktree | Only a temporary worktree, which is then removed. Off by default. |
| `session_run` | Runs an approved session plan to a verdict | The session directory and temporary worktrees. Off by default. |
| `session_resume` | Continues an interrupted session | The same. Off by default. |

`execute_candidate` exists only when the server is started with
`--allow-execution`, and each call needs `confirm: true`. It re-proposes the
change against `HEAD`, runs your validation command (an argv list, no shell),
and reports accepted or rejected. Your checkout itself is never edited. The
command gets a minimal environment, without your credentials, and runs on this
machine as you: the worktree is not a sandbox. See
[executing a candidate](TRANSFORMATIONS.md#executing-a-candidate).

### Offline policy evaluation

Pass three workspace-relative JSON paths as `protocol`, `policy`, and
`evidence` to `policy_evaluate`. It uses the same parser and evaluator as
`agentloop policy evaluate`. It returns the report for fixture replay or logged
policy evidence, including unsupported outcomes and their reasons. This tool is
available on the default read-only server and returns no promotion approval.

### Learning rounds

Use `learning_status` or `learning_report` with the round directory, pinned
plan SHA-256, and approved source revision. Use `experience_inspect` for a
project-scoped snapshot and `strategy_audit` for the approved ordering and
rollback history in one project and scope.

`learning_fit` is available with `--allow-execution`. It requires the exact
plan digest in `approve` and workspace-relative paths to the frozen training
and validation snapshots. It fits an inactive proposal under the round's
frozen scope. Cancellation is checked between bounded fitting phases and
before publishing the proposal. Repeating the same call resumes an
interrupted round. Use the [learning CLI](LEARNING_ROUNDS.md) for prospective
evidence, review, and approved strategy activation.

### Sessions

The session tools give an agent the same workflow as
[`agentloop session`](OPTIMIZATION_SESSION.md#the-workflow), with the same
structured results:

1. `session_plan` with a config and an output directory: a dry run that says
   what would run and returns a `plan_id`.
2. Show the plan to the user. Only after they approve, call `session_run` with
   `approve` set to that `plan_id`.
3. `session_status` while it runs, or after an interruption.
4. `session_report` for the verdict.

`session_run` and `session_resume` exist only with `--allow-execution`. They
fail closed:

- An `approve` that isn't the current plan's id is refused before anything
  runs. So is one for a plan whose config, commit, runner, budget, workload,
  passes or output directory changed since.
- A config whose `repo` or `workload` is outside the root is refused before
  either is read.
- Both are stoppable. Cancellation or the call's time limit (`--timeout`)
  interrupts the session. The time limit returns `status: "interrupted"`;
  continue with `session_resume`. An interrupted or rejected session never
  has `verified_improvement: true`.

A session can take minutes, so start the server with a larger `--timeout`
(up to 3600 seconds) when you plan to run sessions through it.

## Safety

- **Confined paths.** Every path is relative to `--root`. Absolute paths, `..`,
  and symlinks that lead outside the root are refused.
- **Redacted text.** Model inputs and outputs recorded in traces are replaced
  with `[redacted]` unless you pass `--include-text`.
- **Untrusted content.** Results wrap their data with an `untrusted_content`
  notice. A trace can contain anything the application saw, including text
  written to manipulate an agent. The server never acts on trace content, and
  no trace content can enable execution.
- **Bounded work.** Tool calls have time limits, can be cancelled, and are
  limited in number. See below for exactly what stops and what doesn't.

## Time limits and cancellation

Each tool call has a time limit (`--timeout`, default 60 seconds). A client can
cancel a running call with `notifications/cancelled`; the call then gets no
response, as the MCP specification asks. Calls run beside the message reader,
so cancellations and other requests are read while a call runs. Every request
gets exactly one outcome: a result, an error, or, once cancelled, nothing.

What happens to the work itself depends on the tool:

| Tool | On cancellation or timeout |
| --- | --- |
| `execute_candidate` | **Stopped.** The validation command and the processes it started are stopped, and the temporary worktree is removed. On a timeout the result says so (`validation exceeded … seconds`) and includes `termination`: how the processes were stopped and whether they're gone (`process_tree_stopped`). |
| All other tools | **Not interrupted.** They're in-process analyses that run to completion once started. A timed-out one is reported with `stoppable: false, stopped: false` in `structuredContent`, then finishes in the background. |

How the processes are stopped:

- **Linux and macOS:** the validation command runs in its own process group,
  which is sent SIGTERM, then SIGKILL, and checked until it's empty. A process
  that leaves the group on purpose (`setsid`) isn't stopped.
- **Windows:** `taskkill /T /F` stops the command and every process it can
  still find from it. A process whose parent has already exited is no longer
  in that tree and isn't stopped.

Validation output goes to a temporary file rather than a pipe, so a process
left behind can't hold up the result.

### Limits

- At most `--max-inflight` calls (default 4) run at once. A call that was
  cancelled or timed out but can't be interrupted still counts until it
  finishes. Beyond the limit, calls are refused with a "server busy" tool error
  rather than queued.
- Request ids must be strings or integers. An id that's still in use by a
  running call is refused, so a duplicate can't answer for, or cancel, another
  call.
- If the client stops reading the server's output, every running call is
  cancelled. At the end of input, running calls still finish and answer
  within their time limit.

## Protocol

The server speaks JSON-RPC 2.0, one message per line on stdin and stdout. It
supports these protocol versions: `2025-06-18`, `2025-03-26` and `2024-11-05`.
It implements `initialize`, `ping`, `tools/list` and `tools/call`, plus the
`notifications/initialized` and `notifications/cancelled` notifications. Tool
results carry both a text block and `structuredContent`.
