# Execution IR

## Multi-run flow evidence

Use `agentloop.multi_run_ir` to compare a bounded group of native traces
under the same application, source revision, model, framework, and effect
scope. Existing single-run artifacts use the original IR reader and digest.

Provide a `FlowRun` for each trace. Map its opaque span IDs to stable operation
IDs, and supply the observed edge sequence and terminal outcome when the
host recorded them. A source-based inferred alignment stays separate from
declared alignment. The multi-run artifact retains trace IDs and hashes,
observed path counts, operation and dependency provenance, and known gaps.
Inferred dependency edges remain visible for review. Path checks use the
host's observed decisions and the native declared or observed dependencies.

```python
from agentloop.multi_run_ir import FlowRun, FlowScope, build_multi_run_ir

scope = FlowScope("catalog", "revision_1", "local_model", "python", "request")
cohort = build_multi_run_ir(
    [
        FlowRun(
            trace,
            scope,
            alignment={span_id: "lookup"},
            edge_path=("enter", "finish"),
            outcome="completed",
        )
    ],
    declaration=declaration,
)
```

A declaration names the entry, operation IDs, observable operations, edges,
loop bounds, and finite path variants. Edge kinds cover sequence, branch,
loop, call, return, error, and cancellation. A branch tag is an opaque
predicate ID. A tagged loop edge records an iteration; bound its total
traversals per run where known. Calls and returns use matching region
tags, including recursive calls. Failure and cancellation edges terminate
their paths. The host declares whether the listed paths close the scope.

`flow_obligations(cohort, trace, span_id)` checks the affected paths. An
unobserved branch is missing evidence. Ambiguous identities, incompatible
scopes, and contradictory dependencies prevent a coverage-based proposal.
The memoization pass accepts `multi_run_ir=cohort` as an opt-in prerequisite
and still runs its native source and effect checks. A path coverage result
describes the host's declared model. Independent workload checks remain
necessary to verify any change.

Run `python -m pytest -q tests/test_multi_run_ir.py tests/test_transformations.py`
for branch, loop, recursive call, terminal outcome, and proposal cases.

The execution IR is a typed, versioned description of what a traced run did:
- its operations;
- how they depend on each other;
- what each one reads, writes and affects;
- how much of that is actually known.

Later optimization passes can only rearrange work when they can show it's safe.
The IR is where that evidence lives, and where its absence is stated plainly.

It is built from the same execution graph that reports use. It doesn't replace
the trace format, and every operation is a recorded span.

```python
from agentloop.execution_ir import build_execution_ir, independence

ir = build_execution_ir(trace)
independence(ir, "span-a", "span-b")
# {"independent": False, "abstained": True,
#  "reasons": ["span-a has no declared effect", ...]}
```

## Where every property comes from

Each operation property is a pair, `{"value": ..., "basis": ...}`:

| Basis | Meaning |
| --- | --- |
| `declared` | Your integration stated it, in `agentloop.effects` or an existing declaration such as `read_only`, `parallel_safe` or `depends_on` |
| `observed` | Measured in this trace: status, timing, which span contains which |
| `inferred` | Derived by AgentLoop from ordering alone. Never authorizes anything. |
| `unknown` | No evidence. `value` is `null`. |

An operation has:

| Field | Values |
| --- | --- |
| `kind` | The operation taxonomy: `model`, `tool`, `retriever`, `memory` and so on, or `unknown` |
| `status`, `timing` | Observed. `timing` is milliseconds from the earliest observed start in the trace. |
| `instance` | The nth call with this name under the same parent. Loop iterations and retries are separate observed instances. |
| `depends_on` | The span IDs it declared it depends on. An empty list is a declaration ("none"), unlike `unknown`. |
| `effect` | `none`, `read`, `write` or `external` |
| `idempotent`, `deterministic` | `true` or `false` |
| `reads`, `writes` | Sorted lists of state keys |
| `authorization_scope`, `freshness_scope` | Short labels, for example `user:123` or `request` |
| `parallel_safe` | The existing declaration, if any |
| `source` | The [source receipt](SOURCE_PROVENANCE.md), if one was captured |

## Declaring effects

Add an `agentloop.effects` object to a span's metadata:

```python
with agentloop.trace_tool_call(
    "save_cart",
    metadata={
        "depends_on": ["load_cart_span_id"],
        "agentloop.effects": {
            "effect": "write",
            "idempotent": True,
            "writes": ["cart"],
            "authorization_scope": "user",
        },
    },
):
    ...
```

`read_only: true` already counts as a declared `read` effect, and
`read_only: false` as a declared `write`. Malformed or contradictory
declarations are not guessed at. That covers an unknown effect name, a
non-boolean flag, a `read` effect that declares writes, or `read_only: true`
with `effect: "write"`. The property stays `unknown`, and the problem is listed
under `unsupported`.

## Edges

| Kind | Basis | Meaning |
| --- | --- | --- |
| `contains` | observed | The parent span contains the child span |
| `data` | declared | The target declares `depends_on` the source, as plain metadata or in its `agentloop.stage` declaration |
| `state` | declared | The source and target touch the same declared state key in recorded order, and at least one writes |
| `sequence` | inferred | Root spans ran one after another and nothing was declared. This is order only, not causation. |

An operation that declares its dependencies, even as an empty list, gets no
inferred `sequence` edges into it.
An earlier read of a state key must stay before the write that replaces its
value. A later read of the same key depends on that write. These relationships
use exact declared keys. Distinct keys can still refer to the same resource.

## Missing, invalid and unsupported evidence

The IR keeps going when evidence is incomplete, and records each problem under
`unsupported` with the operation it affects. That includes:
- duplicate span IDs, and parents or dependencies that aren't in the trace;
- dependency cycles;
- malformed `depends_on`, or a stage declaration that disagrees with it;
- malformed effect declarations;
- two operations that write the same state key with no declared order between
  them, which are also listed under `conflicts`.

Spans without timing have `timing: unknown`. Dynamic execution is represented
by what was observed: each loop iteration is its own operation. The IR doesn't
describe iterations that didn't run.

## Independence

`independence(ir, a, b)` says two operations may be reordered or run concurrently
only when all of these hold:

- Both declare an effect of `none` or `read`, and neither declares writes.
- No declared or observed path connects them: data, state or containment.
- Neither has unsupported evidence.

When the only thing connecting them is an inferred sequence edge, or when either
effect is unknown, the answer is `independent: false` with `abstained: true`. An
abstention means "not established", not "dependent". Inferred edges and
inferred properties can never authorize scheduling or an effectful change.

## Versions and storage

The IR's schema is `agentloop.ir/v1`. Use `ir_to_json(ir)` for canonical JSON,
with sorted keys and no whitespace, and `ir_digest(ir)` for its SHA-256. The same
trace gives the same digest regardless of event order.

`load_execution_ir(document)` reads:
- a stored `agentloop.ir/v1` document;
- a legacy report graph (`report["graph"]`), which it migrates. Its
  `input_schema` is then `agentloop.graph/legacy`.

It refuses any other schema with `IRVersionError` rather than guessing. Traces
recorded before this feature produce valid IR in which every effect property is
`unknown`.

## Limits

- Declarations are the integration's claims. AgentLoop records them; it can't
  verify that a tool declared `read` really has no side effects.
- State keys are compared as exact strings. Two names for the same resource
  look independent.
- The IR describes one recorded run. A branch that wasn't taken isn't in it.
