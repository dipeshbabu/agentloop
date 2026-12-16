# Optimization sessions

An optimization session takes your agent from a baseline to a reviewable
verdict from one config file. It runs your agent on fixed tasks, finds wasted
work, turns eligible findings into candidate changes, measures them with a
bounded search, and judges the result against an acceptance contract you froze
in advance. It never applies a change.

```bash
agentloop session plan session.config.json --out runs/session-1
agentloop session run session.config.json --out runs/session-1 --approve PLAN_ID
agentloop session review runs/session-1
```

The parts it uses are documented separately:

- [findings](FINDING_RULES.md);
- [source receipts](SOURCE_PROVENANCE.md);
- the [transformation registry](TRANSFORMATIONS.md);
- the [optimization search](OPTIMIZATION_SEARCH.md);
- its [acceptance contract](OPTIMIZATION_SEARCH.md#acceptance-contract).

A session connects them so you don't write pass requests or an evaluation
callback yourself.

## What you need

- **A git checkout** of your agent. Sessions run it at the commit you're on.
  Uncommitted edits aren't included.
- **A runner** that speaks the [guided runner protocol](GUIDED_OPTIMIZATION.md):
  it reads a JSON request from standard input (`task_id`, `input` and
  `trace_path`) and writes a native trace to `trace_path`. Put the agent's
  answer in `trace.metadata["output"]`.
- **A workload** of tasks with independent expected answers and a
  deterministic scorer, as in guided optimization.
- **Source receipts** on the functions a pass may change:
  `@traceable(capture_source=True)`.

## The workflow

| Command | What it does | Runs anything |
| --- | --- | --- |
| `session init CONFIG --workload tasks.json --runner "{python} runner.py"` | Writes a starting config with a task split, the default acceptance contract and budget, and no passes | No |
| `session plan CONFIG --out DIR` | A dry run that validates the config and prints the plan and its id | No |
| `session run CONFIG --out DIR --approve PLAN_ID` | Runs the approved plan to a verdict | Yes |
| `session status DIR` | The state, attempts so far, and whether the records are intact | No |
| `session review DIR` | The verdict, the measured evidence, the bindings, and how to apply | No |
| `session resume DIR --approve PLAN_ID` | Continues an interrupted session | Yes |
| `session verify DIR` | Checks the records only | No |

`plan`, `status`, `review` and `init` take `--json`. The
[MCP server](MCP.md#sessions) returns the same structures.

**Approval.** `plan` prints what would run:

- the commit;
- the runner command, and the names of the environment variables it gets;
- the timeout, budget, task counts and the most held-out runs;
- the passes;
- the output directory;
- warnings, such as uncommitted changes, which sessions don't include.

The `plan_id` covers all of these. `run` refuses an approval that isn't the
current plan's id. A config, commit, runner, budget, workload, pass version or
output directory that changed after you approved gives a new plan id. `resume`
needs the session's own plan id, shown by `status`. It also refuses when
AgentLoop's installed passes differ from the frozen ones.

**Review.** `verified_improvement` is true only when all of these hold:

- the records are intact;
- the session finished;
- the verdict is `recommend_for_review`;
- the held-out evidence met the frozen acceptance contract.

A validation command that exits zero, a proposed candidate or an estimate
doesn't count. `review` exits 1 when the improvement isn't verified, so it can
gate a script. Rejected and abstained results stay in the review with their
reasons.

A finished session's records stay valid after the checkout moves on, for
example once you apply and commit its recommendation. `status` then shows
`checkout_moved`. Only resuming needs the frozen commit.

## The config

```json
{
  "schema": "agentloop.session_config/v1",
  "repo": ".",
  "workload": "tasks.json",
  "tuning": ["t1", "t2", "t3"],
  "held_out": ["h1", "h2", "h3", "h4", "h5", "h6"],
  "runner": ["{python}", "runner.py"],
  "objective": "runtime_ms",
  "effects": {
    "app/agent.py:lookup": {"effect": "none", "deterministic": true}
  },
  "passes": {
    "ast.memoize_pure_function": {
      "cache": {"maxsize": 128, "scope": "process", "freshness": "static"},
      "arguments": "hashable",
      "returns": "immutable"
    }
  },
  "acceptance": {"min_improvement_pct": 20, "min_quality": 1.0, "repetitions": 2, "min_tasks": 5},
  "budget": {"max_attempts": 200, "max_elapsed_s": 900},
  "timeout_s": 60
}
```

| Field | Meaning |
| --- | --- |
| `repo`, `workload` | Paths relative to the config file |
| `tuning`, `held_out` | Task ids. The search tunes on the first and judges once on the second. They can't overlap. |
| `runner` | The runner's argv, run in each temporary checkout. `{python}` is the interpreter running AgentLoop. |
| `objective` | `runtime_ms` (the trace's elapsed time) or `cost_usd` |
| `effects` | What you declare about functions, keyed by `path:qualname` as the source receipt records them. Passes need these declarations; they aren't inferred. |
| `passes` | Your settings for each pass, for example the memoize pass's cache contract. A pass without settings abstains. |
| `acceptance` | The [acceptance contract](OPTIMIZATION_SEARCH.md#acceptance-contract). Required. |
| `budget` | `max_attempts`, `max_elapsed_s` and `max_cost_usd` for the search |
| `timeout_s` | Per-run limit for the runner |
| `env`, `inherit_env` | The runner's environment, as for [candidate execution](TRANSFORMATIONS.md#environment) |
| `seed` | The search's seed |
| `scorers` | Your scorer modules, `{"name": "path/to/scorers.py"}`. A task scored with `{"type": "custom", "callable": "name:function"}` calls `function(output, task)`, which returns a score from 0 to 1. The plan covers each file's hash, and a changed file is refused. |

Built-in scorers check an exact answer. For a graded score, such as a SQuAD
F1 or a coding task's hidden tests, declare a scorer module. It runs in the
session's process, as your code, like the runner. The
[December 2026 benchmark](OPTIMIZATION_BENCHMARK_2026_12.md) uses it this way.

### Stateful workflow checks

Use `checks_version: 2` to verify state transitions and effects alongside the
answer. Keep the output scorer's two-argument signature and configure a
separate, trusted observer. For example, this task requires one approval
before one ledger write, both under the same authorization scope.

```json
{
  "type": "custom",
  "callable": "fixture:score",
  "checks_version": 2,
  "observer": "fixture:observe",
  "contract": {
    "schema": "agentloop.workflow_contract/v1",
    "group": "transfer-with-approval",
    "initial": {"balance": 0},
    "final": {"balance": 1},
    "effects": [
      {"id": "approved", "kind": "approval", "target": "ledger", "scope": "tenant-a", "min": 1, "max": 1},
      {"id": "updated", "kind": "write", "target": "ledger", "scope": "tenant-a", "min": 1, "max": 1}
    ],
    "order": [["approved", "updated"]]
  }
}
```

Declare both modules under `scorers`. AgentLoop calls
`observe(phase, task, checkout, attempt)` before and after each run in a fresh
temporary checkout. Return the observed `state` projection, ordered
`effects` with `kind`, `target` and `scope`, and independent `completed`
status. Use an empty effects list only when the observer actually confirms
zero effects. Return `null` for missing evidence. The initial state and an
empty effect log must be established before dispatch. The host can use a
synthetic database or another controlled fixture to make observations.

Use distinct task inputs and scenario groups across tuning and held-out
splits. The frozen plan covers the workload, checker version, and source
hashes for the declared observer and scorer modules. Both paired arms must
verify their workflow checks. Matching output alone cannot pass a missing
approval, duplicate write, or incorrect state. The report shows coverage.
Find each invariant, witness, and receipt under `receipt.workflow` in
`search.json`. Snapshots are represented by hashes.

The observer is trusted host code. For a runner that can modify its local
environment, collect effects outside the runner's control. A worktree does
not isolate the machine or services. Run synthetic or reversible fixtures
with no live irreversible actions. The
[SQLite workflow test](../tests/test_session_workflow_contract.py) exercises
a safe case and rejected cases with identical answers.

### Version 1 workflow checks

To verify an effect alongside the answer, set the task scorer to
`{"type": "custom", "callable": "graders:score", "checks_version": 1}`. Put
the required names in the frozen acceptance contract's `required_checks`.
The versioned callback receives `output`, `task`, and the `Path` of the
temporary runner checkout. Existing custom scorers still receive two
arguments.

```python
def score(output, task, checkout):
    ledger = checkout / "fixture-ledger.txt"
    single_write = None
    if ledger.is_file():
        single_write = ledger.read_text(encoding="utf-8").splitlines() == ["write"]
    return {
        "score": float(output == task["expected"]),
        "checks": {"single_write": single_write},
    }
```

This example assumes a synthetic fixture writes one ledger entry per task and
resets the file before each run. A failed required check rejects the candidate.
A missing or null required check prevents acceptance. The runner owns the
`completed` check. Named results come from the hash-checked host scorer and
appear with each attempt in `search.json`. Use an observation source the
candidate cannot control when judging an untrusted runner. A temporary
checkout alone provides no isolation from local state or external services.

## What it does

1. **Freezes** the config, source revision, workload, runner and pass versions
   into `session.json` as hashes, with the tuning and held-out manifests,
   before anything runs.
2. **Captures a baseline:** each tuning task once, in a temporary worktree.
3. **Binds findings to passes.** It attaches your effect declarations to the
   matching spans, then maps each finding to the passes registered for its
   rule. For example, repeated identical tool calls (`parallelize_tools`) map
   to the memoize pass, with the call's span as evidence. Each binding is
   proposed, abstained (with reasons) or unsupported (no pass applies).
   Candidates that make the same change are merged.
4. **Searches** candidate combinations on the tuning tasks, each in its own
   worktree, then runs repeated, counterbalanced pairs on the held-out tasks.
   Two candidates that edit the same file are never combined.
   Python hosts can inspect [pre-action workload context](WORKLOAD_CONTEXT.md)
   for a tuning task before search begins.
5. **Reports.** `report.json` and `report.md` hold:
   - the verdict and its reasons;
   - every binding;
   - the held-out evidence and its interval;
   - each candidate's diff, receipt and rollback;
   - `git apply` and `git apply -R` commands to use after your review.

The verdict is `recommend_for_review`, `rejected`, `indeterminate`,
`incomplete` (the budget ran out) or `no_candidates`.

## Stage switches

Stage passes don't edit code. They change one value in a config file you
declare, such as turning a verifier off. Under `passes`, list the stages each
pass may switch. A stage applies to a finding when the finding's calls have
its `span_name`:

```json
"passes": {
  "stage.skip_unchanged_check": [
    {
      "span_name": "verify_answer",
      "switch": {"file": "app/agent.json", "pointer": "/stages/verify", "from": true, "to": false},
      "role": "verifier", "effect": "none", "required": false, "compliance": false,
      "allow_skip": true, "when_skipped": "pass_input_through"
    }
  ]
}
```

Your agent must read the switch, and its verifier must record a
[content fingerprint](CONTENT_FINGERPRINTS.md) on each call. The
[stage passes](TRANSFORMATIONS.md#stage-passes) section lists every
declaration and check.

Finding the waste and removing it safely are judged separately. A verifier
that returned every tuning draft unchanged gets a candidate. If it corrects
drafts on held-out tasks, the acceptance contract rejects the candidate on
quality, however much faster it is. The report keeps both the proposed
binding and the rejection.

## Scheduling and shadow limits

`schedule.concurrent_tools` and `retry.shadow_limits` take one settings object
each under `passes`, not a list. See
[scheduling and retry passes](TRANSFORMATIONS.md#scheduling-and-retry-passes)
for the fields.

A schedule candidate is searched like any other. A faster run that answers
wrongly or doesn't complete fails the acceptance contract. When the judged
selection is one schedule candidate, `prediction_check` in the report puts
its simulated gain next to the measured held-out interval. In the test
workload, the simulation predicted 79% and the measured interval was 77% to
78%. Simulations assume recorded durations hold under concurrency, and
scheduling overhead makes them a little optimistic.

A shadow guard changes nothing at run time, so it isn't searched and never
becomes a recommendation. It goes to `shadow/` and the report's
`shadow_proposals` instead, replayed on every baseline run, with
`would_stop_a_completed_run`. To act on one, run the guard in shadow mode,
review what it would have stopped, then decide whether to enforce it. The
session never makes that decision.

## Interrupting and resuming

Search outcomes are appended to `journal.jsonl`. Each entry includes the hash
of the one before. New sessions also record the current attempt in
`dispatch.json` before calling the runner. Press Ctrl+C, or let the process
stop, then:

```bash
agentloop session status runs/session-1          # shows the plan id
agentloop session resume runs/session-1 --approve PLAN_ID
```

The search replays recorded outcomes in order and spends attempt slots only
on new work. A reservation left without an outcome consumes its original slot
and becomes interrupted evidence with unknown cost. With a configured cost
limit, an unknown charge stops further work. With either budget, a held-out
pair that lacks a required result cannot support a recommendation. A reservation
can consume a slot even if the host stops before the runner starts. Only one
writer can run a session at a time.

New plans reserve the attempt slots needed for held-out pairs before testing
optional combinations. Older sessions retain their frozen schedule and
result-only journal. Start a new session for write-ahead accounting. The
initial diagnostic baseline and elapsed-time budget still follow their
existing behavior. Resuming
refuses when:

- the frozen config, workload or manifest was edited;
- a candidate file was changed;
- the journal or current dispatch record was changed;
- a recorded trace no longer matches its digest;
- the checkout moved to another commit.

`agentloop session verify DIR` runs the same checks without running anything.

When a cancelled search returns, the session saves its partial search report in
`checkpoints/<sha256>.json`. The interruption response and `session status`
show the relative path and digest. The report preserves completed, failed, and
interrupted attempts. The final verdict still comes from the ordinary search
and held-out checks. [Import an interrupted search into the experience ledger](EXPERIENCE_LEDGER.md#import-an-interrupted-search).

## Limits

- The runner runs on this machine as you, in temporary worktrees that aren't a
  sandbox. It gets a minimal environment plus `env`.
- Only findings with a registered pass become candidates. Today those passes
  are:
  - the memoize pass, for repeated calls;
  - the [stage passes](#stage-switches);
  - the [scheduling and shadow-limit passes](#scheduling-and-shadow-limits);
  - explicit `config.json_set` requests you list under `passes`.

  The report shows every other finding as unsupported.
- Candidates that edit the same file are never combined, so two stage
  switches in one config file are searched one at a time.
- The baseline runs each tuning task once. Timing noise is handled by the
  held-out pairs and the acceptance contract, not by the baseline.
- A recommendation describes these tasks on this machine. Review the diff,
  and measure again under your real load before relying on it.
