# Transformation registry

Patch plans describe what could change. A transformation pass goes one step
further: it produces the exact change as a diff, under rules strict enough that
the change can be tried safely.

```python
from agentloop.transformations import default_registry, execute_candidate, propose

registry = default_registry()
candidate = propose(
    registry,
    "config.json_set",
    {"file": "config/agent.json", "pointer": "/model", "expected": "large-model", "value": "small-model"},
    repo=".",
)
print(candidate["status"], candidate["diff"])
```

`propose` is a dry run: it reads the checkout and writes nothing. Trying the
candidate is a separate, explicit step:

```python
result = execute_candidate(
    candidate,
    repo=".",
    validation=["python", "-m", "pytest", "-q", "tests/test_agent.py"],
    allow_execution=True,
)
result["status"]   # "accepted", "rejected" or "error"
```

## The pass contract

Every pass declares, before it runs, what it applies to and what it needs.
`registry.contracts()` lists them:

| Field | Meaning |
| --- | --- |
| `applies_to` | Finding types, or `host_request`, that the pass can address |
| `required_evidence` | What must hold before it proposes anything |
| `allowed_effects` | The operation effects, from the [execution IR](EXECUTION_IR.md), that it tolerates |
| `objective` | The resource it aims to reduce |
| `validation` | How to check a candidate |
| `rollback` | How to undo it |

A pass either proposes a candidate or abstains with reasons. It never guesses.
Registering a second pass with an existing id is an error, not an override.

## Built-in passes

### `config.json_set`

Change one value in a JSON file inside the checkout, at a JSON pointer such as
`/model/name`. The request names the value you expect to find there, and the
pass abstains if the file says anything else. Type counts too: `3` and `3.0`
are different values. It also abstains for:
- paths outside the checkout, or absolute paths;
- files that aren't `.json`;
- missing pointers;
- a new value equal to the current one.

The file keeps its indentation and line endings.

### `ast.memoize_pure_function`

Add a bounded `@functools.lru_cache(maxsize=N)` to one module-level function,
and `import functools` if the module lacks it. Version 2 of the pass. It's
deliberately narrow: "pure and deterministic" isn't enough to make a cache
safe, so the request also declares the cache it wants:

```python
{
    "span_id": "...",
    "cache": {"maxsize": 256, "scope": "process", "freshness": "static"},
    "arguments": "hashable",
    "returns": "immutable",
}
```

The pass proposes only when all of these hold:

- The span has a [source receipt](SOURCE_PROVENANCE.md) that resolves exactly
  against the checkout.
- The span declares `effect: "none"` and `deterministic: true` in
  `agentloop.effects`.
- **Size:** `maxsize` is from 1 to 1,000,000. An unbounded cache that lives as
  long as the process can grow without limit, so the pass never proposes one.
- **Scope:** `process`. A module-level cache shares results between every
  caller and tenant in the process. For results that must stay per request or
  per tenant, use [request-local reuse](REQUEST_REUSE.md) instead.
- **Freshness:** `static`. Results depend only on the arguments, never on time,
  files, configuration or remote state. Results that can go stale need
  invalidation that this pass doesn't provide.
- **Arguments** are declared hashable, and no parameter is annotated with an
  unhashable type such as `list` or `dict[str, int]`.
- **Returns** are declared immutable. The pass also refuses a function that is
  annotated to return a mutable type, or that returns a list, dict or set
  literal: one cached object would be shared by every caller.
- The function is a plain, synchronous, module-level function that isn't
  already cached and doesn't use `global` or `nonlocal` state. Async functions,
  generators and methods are refused.

When anything is missing, the pass abstains and lists every reason. The
receipt records the declared cache. A call that raises isn't cached, so it
runs again next time. The decorator goes directly above `def`, so tracing
decorators still record each call.

### Stage passes

Four passes act on findings about whole steps: a check that changed nothing,
a lookup that found nothing new, repeated context, and identical tool calls.
Equal fingerprints show that a step repeated work in one trace. They don't
prove the step is unnecessary, so these passes never delete code. Each one
changes a single value in a JSON file that you declare controls the stage,
with the same rules as `config.json_set`, and only after checking the trace.

| Pass | Finding | Switch |
| --- | --- | --- |
| `stage.skip_unchanged_check` | [`unchanged_output`](CONTENT_FINGERPRINTS.md#the-rules) | Turns off a verifier or rewriter |
| `stage.skip_redundant_retrieval` | [`repeated_result`](CONTENT_FINGERPRINTS.md#the-rules) | Turns off a later retrieval round |
| `stage.deduplicate_context` | `cache_context` | Turns on exact, protected-aware context deduplication |
| `stage.request_local_reuse` | `parallelize_tools` | Turns on [request-local reuse](REQUEST_REUSE.md) |

All four are version 1. A request declares the stage:

```python
{
    "span_name": "verify_answer",
    "switch": {"file": "app/agent.json", "pointer": "/stages/verify", "from": True, "to": False},
    "role": "verifier",
    "effect": "none",
    "required": False,
    "compliance": False,
    "allow_skip": True,
    "when_skipped": "pass_input_through",
}
```

Every stage pass abstains, listing every reason, unless:

- the switch still has its `from` value;
- `required` and `compliance` are declared, and both are `false`;
- the stage's effect is declared `none` or `read`, and no call in the trace
  declares anything else;
- the trace has calls with that span name, and every one succeeded and runs no
  nested steps.

The two skip passes also need `allow_skip: true`: explicit permission to skip
a verifier or a retriever. Each pass then checks its own evidence.

**`stage.skip_unchanged_check`**

- `role` is `verifier` or `rewriter`.
- `when_skipped` is `pass_input_through`: the caller hands the input on when
  the switch is off.
- Every call has a [content fingerprint](CONTENT_FINGERPRINTS.md) under one
  scope, and none is fingerprinted `required=True`.
- Every output equals its input. One changed output means the stage did work,
  and the pass abstains.

**`stage.skip_redundant_retrieval`**

- `role` is `retriever`.
- `rounds` is `later`: the switch turns off every call after the first in a
  task.
- `freshness` is `static` or `request`.
- Every call is fingerprinted, and in every task each later call returned only
  results earlier calls had returned.
- Calls in one task share an authorization and freshness scope (from
  `agentloop.effects`).
- No other step consumes a later call's output.
- Steps named in `also_skips`, such as the rephrase that writes the second
  query, feed only that round.

**`stage.deduplicate_context`**

- `adapter` is `agentloop.request_reuse.deduplicate_context`, which removes
  only exact duplicates and never a protected segment.
- `protected_marked` is `true`: you pass every instruction and policy segment
  with `protected=True`.
- The trace shows repeated context.

**`stage.request_local_reuse`**

- `adapter` is `agentloop.request_reuse.reusable`.
- `auth_scope` is `per_request`, and `data_version` is `keyed` or `static`.
- The request's `finding` recommends request-local reuse, and its calls are the
  stage's.

A candidate's `evidence` records:

- the affected calls;
- `predicted_savings`, labelled `estimate`: the baseline duration of those
  calls;
- the declarations it relied on;
- `validation_obligations`;
- `measured: null`.

Nothing is measured when a candidate is proposed. An
[optimization session](OPTIMIZATION_SESSION.md) measures it on held-out tasks
and rejects it when quality drops, however much faster it is.

### Scheduling and retry passes

Two more config passes turn the [schedule compiler](SCHEDULE_COMPILER.md) and
the [retry passes](RETRY_PASSES.md) into candidates. Like the stage passes,
each changes one value that your adapter reads and never edits code.

**`schedule.concurrent_tools`** (`parallelize_tools`, when the finding
recommends testing parallelism) raises the `max_concurrency` you pass to
`ToolScheduler`:

```python
{
    "adapter": "agentloop.tool_scheduling.ToolScheduler",
    "tools": ["lookup_capital"],
    "switch": {"file": "app/agent.json", "pointer": "/tools/max_concurrency", "from": 1, "to": 5},
    "on_error": "stop",
    "result_order": "serial",
    "rate_limit": {"max_concurrent_calls": 8},
}
```

It abstains unless every sibling group of the declared tools compiles. That
means every call declares its dependencies, effect and state keys, and the
scheduler accepts the plan, with no cycles and no unordered writes to shared
state. Observed timing never implies independence. It also abstains when:

- a group runs a tool you didn't list;
- a call failed or timed out;
- a call writes without being declared idempotent;
- the new concurrency exceeds the declared rate limit;
- the switch doesn't raise an integer concurrency.

The scheduler keeps its existing guarantees:

- results come back in serial order;
- at most `max_concurrency` calls run at once;
- the declared failure policy applies;
- cancellation and deadlines work as before;
- no retries are added.

The candidate's `predicted_savings` is labelled `simulated` and includes
`gain_pct_of_run`.

**`retry.shadow_limits`** (`add_schema_validation`, `runaway_loop`,
`tool_oscillation`) writes `propose_limits` limits as a guard object with
`"mode": "shadow"` where your `loop_guard_policy` reads them. Its rules:

- Transport and semantic retries are legitimate and are kept.
- Retries of a call not declared idempotent are named for review, never
  bounded.
- The limits are never tighter than the run needed, and the request must say
  whether the run `completed`.
- The pass refuses `mode: "enforce"`, and it never changes a guard that is
  already enforcing. Enforcing is your decision.

Both passes are version 1.

## Scoped resource effects

Use `agentloop.resource_effects` when a host can observe its tool, database,
application state, or file accesses. Set `trace.metadata[SCOPE_KEY]` to the
project, tenant, request, and authorization identifiers from `ResourceScope`.
Pass each span's `EffectDeclaration` and separate `EffectObservation` to
`build_resource_contract`. Record an empty observation explicitly for spans
with no direct effects. Use opaque identifiers for resources, versions, and
authorization, and keep credentials and resource contents out of the receipt.

Configure known aliases for host resources. Files accept normalized relative
references under a host-selected root. The host can capture a file version with
`file_resource_version` at the time of the access. File names that resolve to the
same inode share an identity, and changed, unavailable, or out-of-root paths
block the proposal. Supply current snapshot or request versions for non-file
reads when making the proposal.

Pass `effect_contract=ResourceGuard(receipt, scope, current_versions, workspace)`
to `propose` and again when replaying through `execute_candidate`. The stricter
checks bind scheduling, reuse, memoization, stage skipping, context
deduplication, and retry shadow proposals to their native affected span IDs.
Incomplete observations, unresolved identities, contradictory effects, and
potential interference from aliased writes make a proposal abstain. Other
callers continue to use the existing single-run behavior.

The receipt records host evidence. Coverage outside the host's observation,
including effects inside external tools, is unknown. The file check samples
path metadata and is intended for trusted workspaces. It does not enforce
filesystem isolation or transactional reads. Independently validate quality and
performance before adopting a proposed change.

### Bounded deterministic checks

For read-only tool scheduling and request-local reuse, a Python host can pass
`bounded_proof=BoundedProof(model)` alongside its resource guard. Supply an
opaque reference for the host assumptions and a finite input domain.
`ScheduleModel` uses named outputs for each affected span in each snapshot.
It checks dependency order and result order across possible completions.
`ReuseModel` uses ordered `ReuseCall` records to check request and
authorization isolation, freshness, deterministic outputs, and cache hits.

A receipt records the host assumptions, input-domain hash, native execution IR
hash, candidate digest, checked transitions, and either a scoped result, a
counterexample, or a reason the checker could not decide. Replay requires
the same model and current resource guard. Check limits and unsupported
cases cause abstention.

These checks cover the finite host model of successful, read-only calls.
They assume the declared snapshots and key wiring accurately describe the
application. Measure correctness and performance independently on held-out
tasks. The checker does not establish correctness for arbitrary Python,
unobserved side effects, or stochastic model outputs.

### Batch, route, and capacity experiments

`batch.read_only_tools` raises a declared batch-size setting for the existing
batch experiment adapter. It requires a successful native sample of idempotent
read-only leaf calls with declared dependencies, authorization, and freshness.
The adapter retains per-item identity and order and enforces payload, item,
token, and batch-count limits. The application must keep request groups isolated
and preserve the declared partial-failure policy. The candidate changes only
the batch-size setting.

`route.bounded_escalation` stages a same-provider ModelRouter configuration.
The original model remains the sole fallback. Both endpoints must be available
and declare compatible capabilities and maximum attempt costs. The budget
covers both calls. Provide the scorer hash, an independent paired quality
receipt for the exact branch and models, and a quality floor. The trace must
identify the original provider, model, and `route_branch` for the selected
span name. Hosted responses and costs are measured only in the application's
separately authorized validation.

The existing `schedule.concurrent_tools` pass optionally accepts
`resource_limits`. Provide a reservation reference, the slots reserved for
this scheduler in each pool, and every selected tool's slot count.
AgentLoop sizes the global concurrency bound conservatively using the
largest per-tool demand in each pool. The host must maintain the reservation
while running the candidate. A capacity check cannot establish correctness
or a runtime gain.

Configure these pass requests under the existing session `passes` setting.
The frozen acceptance contract still judges the candidate. The rollout
size, configuration source, and experiment budget stay explicit in the
receipts. To reproduce the local batch experiment:

```bash
python -m scripts.benchmark_batch_pass --out batch-study.json
```

On a local Windows fixture, increasing the batch size from one to four
preserved every independently checked item across 12 held-out pairs.
Mean paired runtime improved by 67.51% (95% interval 65.63% to 69.39%).
The duplicate-result control failed. Setup including the development probe
took 147 ms. The synthetic adapter incurs a fixed delay per dispatch, and
provider costs are unknown.
[Raw paired batch and failure receipts](evidence/batch-pass-windows-2026-12-15.json)

## Candidates and receipts

A candidate records:
- the pass and its version, and the request;
- the evidence it relied on;
- each changed file's path, its digest before and after, and the changed lines;
- a unified diff.

`receipt_sha256` is a digest of all of that. The same request against the same
files gives the same receipt, wherever the checkout lives. Receipts contain no
absolute paths.

`conflicts(candidates)` lists pairs of candidates that change the same or
adjacent lines of a file, or that were proposed against different versions of
it. Apply at most one of each pair.

## Executing a candidate

`execute_candidate` refuses to run unless you pass `allow_execution=True`.
When you do, it:

1. Creates a temporary `git worktree` from `HEAD`, outside your checkout.
2. Proposes the candidate again in that worktree, and rejects it unless the
   receipt is identical. This catches a candidate proposed against uncommitted
   edits, or a stale receipt. Commit first, or propose again.
3. Writes the change and records `git diff`.
4. Runs your validation command in the worktree. It's an argv list with no
   shell. Exit code 0 passes. Anything else, or a timeout, rejects the
   candidate. At the timeout, or on `cancel`, the command and every process it
   started are stopped (`termination` says how).
5. Removes the worktree, then checks that your checkout's `HEAD` and
   `git status` are unchanged.

Rejected candidates are returned with their exit code and the last part of the
validation output, so failed attempts can be kept as evidence.

### Where the command runs

| Setting | What happens |
| --- | --- |
| default | The command runs on this machine as you (`runner.kind: trusted_host`). The worktree keeps your checkout tidy; it is **not** a security boundary. |
| `isolation=provider` | An external sandbox you configure runs the command (`runner.kind: external`). AgentLoop provides no sandbox of its own. |
| `untrusted=True` | Refuses to run unless an `isolation` provider is given. |

An isolation provider is any object with a `name`, a `describe()` method that
says what it isolates, and `run(argv, *, workspace, env, timeout, cancel)`
returning the same fields as `agentloop.process_tree.run_process_tree`. A
provider that raises or returns no valid outcome gives `status: "error"`, never
a pass.

### Environment

The command gets a minimal environment by default (`BASE_ENVIRONMENT`):
`PATH`, temporary directories, the home directory, locale and the Windows
system variables. Your API keys and other credentials aren't passed on. Add
what the command needs with `env={"NAME": "value"}`, or pass
`inherit_env=True` for the whole environment, which was the behaviour before
this change. The receipt lists the variable names (`runner.environment`),
never their values.

### What the result means

| Field | Meaning |
| --- | --- |
| `status` | `accepted`, `rejected`, `cancelled`, `error`, or `invalid` when your checkout changed while the candidate ran. The values from earlier versions are unchanged. |
| `validation_passed` | Only that your command exited 0 |
| `verified_improvement` | Always `false`. Execution doesn't measure quality or performance. A recommendation needs measured evidence, such as an [acceptance contract](OPTIMIZATION_SEARCH.md). |
| `original_checkout_unchanged`, `original_head_unchanged` | Your checkout's status and `HEAD` after the run |
| `cleanup` | Whether the worktree and temporary directory were removed, and git's exit codes |

## What it won't do

- Edit anything it can't identify exactly, or edit outside the checkout.
- Run without `allow_execution=True`, or run commands through a shell.
- Touch your working tree, commit, push or deploy. Applying an accepted diff is
  your decision.
- Judge whether a change is worth keeping. Validation and replayed quality
  gates do that.

The existing `agentloop patch-plan` command is unchanged.
