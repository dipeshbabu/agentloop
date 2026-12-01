# Content fingerprints

Two common kinds of agent waste are invisible in a plain trace:

- A final "check the answer" model call that hands the draft back unchanged.
- A "rephrase the question and retrieve again" step that finds nothing the
  first retrieval didn't.

The [November 2026 optimization benchmark](OPTIMIZATION_BENCHMARK.md) found
both, and no finding flagged them. The [semantic rules](SEMANTIC_WASTE.md) can,
but only with saved judge evidence. Content fingerprints are a cheaper,
deterministic alternative: you record a keyed digest of what a step was given
and what it returned, and two rules compare the digests.

Nothing is recorded unless your code calls `record_content`. Traces without
fingerprints produce exactly the findings they did before.

## Record fingerprints

Call `record_content` inside the span, with the value the step works on and the
value it produced:

```python
from agentloop import record_content, trace_model_call, trace_tool_call

with trace_tool_call("find_sentences"):
    passages = find_sentences(context, query)
    record_content(input=query, output=passages)

with trace_model_call("verify", model="large"):
    checked = llm(f"Check this answer: {draft}")
    record_content(input=draft, output=checked)
```

`input` is the value the step operates on, not necessarily its whole prompt.
For a check it is the draft; for a retrieval it is the query. Values can be
text or JSON-like data: `None`, booleans, numbers, strings, lists, tuples and
dicts with string keys. A list of up to 64 values also records one digest per
item, so a rule can tell that a retrieval returned only passages it had already
seen. Other types raise `TypeError`.

If a model client records its own span, so your code never runs inside it,
pass the span's ID: `record_content(input=..., output=..., span_id=event_id)`.
An integration that records spans itself can merge
`content_metadata(input=..., output=...)` into the span's metadata.

Pass `required=True` for a step that must run whatever it returns, such as a
mandated compliance check. The rules never flag it.

## Capture from declarations

Instead of calling `record_content` in every step, declare each step's role
with `capture_content` and turn capture on with `content_capture`. The
declaration picks one argument and the result. Nothing else in the call is
fingerprinted.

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

Put `capture_content` under `@traceable`, so the record goes on that span.

| Role | `input` names | Output |
| --- | --- | --- |
| `check` | the draft being checked | the checked draft |
| `rewrite` | the draft being revised | the revised draft |
| `rephrase` | the query being rewritten | the new query |
| `retrieve` | the query | the results; a list records one digest per item |

`output="key"` takes one key of a returned mapping instead of the whole
result. `required=True` marks a step that must always run.

**Opt-in.** Outside a `content_capture` block the decorator only calls the
function: no records and no coverage, and the trace is otherwise identical.
The block applies to the current context and to contexts copied from it, such
as tasks and `ToolScheduler` workers.

**Privacy.** These rules apply inside a block:

- Mapping keys that look like credentials (`api_key`, `token`, `password`,
  `authorization`, `cookie` and similar) are dropped at any depth before
  hashing.
- `CapturePolicy(redact=...)` receives `(role, side, value)` and returns the
  value to fingerprint, or `DROP` to skip the step.
- `CapturePolicy(roles=...)` limits capture to some roles.
- `max_bytes` (64 KiB by default) skips larger values.

Digests use the trace's private key, as with `record_content`, so they can't be
compared across traces. `rotate_content_key(trace)` starts a new key and scope
partway through a trace, for example between two tenants' tasks. Records on
either side of a rotation are never compared.

**Nothing is guessed.** A step isn't fingerprinted when any of these happens:

- the call raises (`call_failed`);
- a generator stops before its end (`incomplete_stream`);
- a value isn't JSON-like (`unsupported_type`) or is too large (`too_large`);
- the declared output key is missing (`missing_output`);
- `redact` drops it (`redacted`);
- the call runs outside a span (`no_span`).

The trace's `agentloop.content_capture` metadata counts captured and skipped
steps by reason and by step name. Rules and passes treat a step without a
record as unknown, never as unchanged.

Sync and async functions and generators are supported. A generator's output
is the list of items it yielded, recorded once it is exhausted.

### Tasks

The rules compare retrievals only under the same parent span. Run each task
in its own span, for example a `@traceable` task function, so results that
repeat across tasks aren't counted as redundant.

### LangGraph

`trace_node` and `instrument_state_graph` take the same declarations, keyed by
state key:

```python
from agentloop.integrations.langgraph import instrument_state_graph

instrument_state_graph(builder, content={
    "check": {"role": "check", "input": "draft", "output": "draft"},
    "retrieve": {"role": "retrieve", "input": "question", "output": "documents"},
})
```

`input` is a key of the state the node receives. `output` is a key of the
update it returns. A node that doesn't return that key isn't fingerprinted,
because a reducer or an unchanged state can't be told apart from the return
value. Nodes with a `check`, `rewrite` or `rephrase` role are recorded as model
spans, which is what `unchanged_output` compares. CI checks this against
LangGraph 1.2.11.

### Other SDKs

The TypeScript SDK doesn't capture content yet. Planned conformance for any
SDK:

- the same roles;
- the opt-in default;
- a key per trace that never leaves the process;
- the same normalization and canonical encoding, tested against shared vectors;
- the same skip reasons in an `agentloop.content_capture/v1` coverage record.

Until an SDK passes those tests, treat its traces as having no fingerprints.

## What is stored

Each fingerprinted span carries this in its metadata:

```json
"agentloop.content": {
  "schema": "agentloop.content/v1",
  "scope": "3f9a0c4e1b2d7a65",
  "input": {"digest": "9d4c…"},
  "output": {"digest": "9d4c…", "items": ["51aa…", "07e2…"]},
  "required": false
}
```

- **No text.** A digest is an HMAC-SHA-256, cut to 128 bits.
- **Not reversible by guessing.** The HMAC key is random, belongs to one trace
  in memory, and is never written anywhere. Someone holding the trace can't hash
  candidate answers to find a match, as they could with a plain hash of a short
  value like `"42"`.
- **What it does reveal: equality within one trace.** A reader can see that two
  recorded values in the same trace were the same. Digests from different traces,
  or from different `scope` values, are never comparable.
- **Conservative normalization.** Text is Unicode NFC, with `\r\n` as `\n`,
  trailing spaces removed from each line, and leading and trailing blank space
  removed. Case and indentation are kept, so `Paris` and `paris` differ, and so
  do two programs that differ only in indentation. Other values are digested as
  canonical JSON (sorted keys), and `"1"` differs from `1`.

A trace loaded from a file gets a new key. Records added after loading get a new
`scope` and are never compared with the earlier ones.

[Trace retention](TRACE_RETENTION.md) in `omit` or `redact` mode replaces span
metadata with summaries, so fingerprints don't survive it. The content rules then
abstain.

## The rules

Both rules compare digests within one trace and one scope. They ignore spans
without a valid record, spans that failed, and spans marked `required`.
Neither can see text, so neither can tell whether an output was correct. That
is why confidence is at most `medium`.

### `unchanged_output` 1.0

A model call whose output digest equals its input digest. Calls are grouped by
span name, and a group is reported when at least half of its fingerprinted calls
were unchanged. The finding lists the unchanged calls, and its observations list
the calls that did change something.

### `repeated_result` 1.0

A tool call, such as a retrieval, with a different input from earlier calls of
the same name, that returned only results those earlier calls had already
returned: the same whole output, or only items already seen. A model call whose
output was that tool call's input (the rephrase that produced the query) is
included when every fingerprinted span that used it was redundant. Calls with an
identical input aren't counted here; that is
[request-local reuse](REQUEST_REUSE.md).

Results are only compared with earlier calls under the **same parent span**.
If one trace holds several tasks, wrap each in its own span, or results that
recur across unrelated tasks would look redundant. A group is reported when at
least half of its eligible calls were redundant.

### Confidence

Confidence is tied to how often the pattern held in the trace:

| Pattern held on | Confidence |
| --- | --- |
| At least 3 spans **and** at least 80% of the eligible spans | `medium` |
| Fewer spans, or 50–80% of them | `low` |
| Under 50% of them | No finding |

A trace with one task and one check therefore gives a `low` finding at most.
Aggregate several traces before acting on one.

### Estimates and validation

The savings estimate is the recorded duration of the affected calls (estimators
`unchanged_output` and `repeated_result`, both uncalibrated). An unchanged output
can still be a check that passed: on another input, it might have caught an
error. Treat each finding as a hypothesis. Accept the change only after a paired
replay on held-out tasks shows no drop in independently scored task quality.

## Evidence

The [finding benchmark](FINDING_BENCHMARKS.md#content-fingerprint-corpus) has a
separate labelled corpus for these rules, with a CI regression gate.

### Capture evaluation

`scripts/content_capture_eval.py` runs a separate, fresh evaluation. It has 10
small agents written for it, instrumented only with `@traceable` and
`capture_content`, and the saved result is in
[`content_capture_eval.json`](../examples/content_capture_eval.json). Each
agent has one step under test, labelled by construction:

- **redundant:** switching it off changes no answer;
- **necessary:** switching it off changes an answer, or the step is declared
  required.

The cases include:

- verifiers and rewriters that never change anything;
- steps that change a tuning answer, or only a held-out answer;
- a required check;
- retrievals whose second round finds nothing, or finds something only on
  tuning or held-out tasks;
- a redundant retrieval with capture switched off.

Three stages are scored separately. Detection runs the rules on 4 tuning
tasks. The candidate stage runs the matching
[stage pass](TRANSFORMATIONS.md#stage-passes) on the same traces. The
held-out stage runs 8 held-out tasks with the step on and off.

| Stage | Flagged | True positive | False positive | Precision | Recall |
| --- | --- | --- | --- | --- | --- |
| Detection (rules) | 8 | 3 | 5 | 0.375 | 0.75 |
| Candidate (stage pass) | 6 | 3 | 3 | 0.5 | 0.75 |
| Removal (candidate and held-out agree) | 3 | 3 | 0 | 1.0 | 0.75 |

Detection abstained on 1 case, the one with capture off; that
case is the only missed redundant step. Detection alone flagged five necessary
steps: two that changed a tuning answer once, and three needed only on
held-out tasks.

- The stage pass rejected the two that changed a tuning answer, and a required
  check.
- The held-out stage rejected the three needed only on held-out tasks. Equal
  digests on the tuning tasks can't show that a step is unnecessary.

Overhead was measured on one machine on a 12-task agent with no I/O, so it is
only a relative indication: about 63 µs per
captured step (0.84 ms per run without capture,
3.093 ms with it). Model and tool calls usually take
milliseconds to seconds.

The same author wrote the agents, the labels and the rules, so this shows the
contract working, not accuracy on real agents. CI checks that the saved result
reproduces exactly, apart from timing.
