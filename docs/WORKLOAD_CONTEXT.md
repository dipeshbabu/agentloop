# Pre-action workload context

Use `agentloop.workload_context` to give an offline selector a small, versioned
view of a tuning baseline and the dry-run actions available at that point. A
snapshot records evidence and abstentions. Existing transformation contracts,
execution budgets and independent quality checks still govern every experiment.

## Capture a snapshot

Create one `ProjectScope` per project in your trusted host. Keep the handle in
that process and use it only for that project's snapshots.

```python
from agentloop.workload_context import (
    ContextVersions,
    ProjectScope,
    freeze_workload_context,
)

scope = ProjectScope()
versions = ContextVersions(
    source="revision-of-the-baseline",
    model="not_applicable",
    framework="python-3.12",
)
snapshot = freeze_workload_context(
    baseline_trace,
    scope=scope,
    versions=versions,
    source_phase="baseline",
    task_role="retrieval",
    candidates=dry_run_receipts,
)

features = snapshot.features(scope)
indices = snapshot.eligible_indices(scope, versions=versions)
```

`baseline_trace` is the `AgentTrace` captured before an intervention. Use the
dry-run receipts produced by `transformations.propose` for that baseline and
source revision. The standalone API relies on the host to enforce that timing
and association. `indices` identifies entries in the supplied sequence. Each
snapshot keeps those indices even when a receipt is ineligible. The selector can
order those entries. The host owns the original receipts and rechecks
applicability and authorization before running a candidate.

For an optimization session, call `freeze_session_context(session, task_id,
scope=scope, versions=versions, task_role="retrieval")` from the synchronous
`Session.run` progress callback when it reports `Searching candidate
combinations`. The adapter verifies the frozen source revision, the baseline
capture checksum, and candidate records before projecting the tuning task's
deduplicated candidate and shadow receipts in binding order. Session bindings
retain findings that yielded no concrete receipt. The adapter rejects held-out
tasks, sessions that journaled a search attempt, and bindings with missing
receipts. Start a new session if a legacy capture lacks a baseline checksum.
Its return value supports observation and evaluation without changing the search.

## Features and eligibility

| Field | Source and missingness |
| --- | --- |
| Workload category | A host declaration from `coding`, `retrieval`, `tool_workflow`, `extraction`, `math` or `other`. A missing category prevents cohort matching and selection. |
| Structure | The existing execution IR. Counts summarize operation kinds, edge kinds and effect classes. Only declared effects receive their effect class. Missing or inferred effects count as `unknown`. The IR's unsupported flag is preserved. |
| Operation roles | Optional span-name declarations using the [cross-run role contract](CROSS_RUN_EVIDENCE.md). The snapshot includes coarse role counts and required role classes. With no declarations, the role field is null. |
| Measurements | Observed timing coverage, baseline elapsed time and model-token coverage. Input-token counts are available only with exact trace coverage. Missing measurements stay null. Costs, candidate results and quality labels remain in their existing evidence records. |
| Versions | The host supplies exact source, model and framework versions. The exported view records presence. Matching requires the same project handle, known matching versions and the same workload category. Use `not_applicable` for a component known to be absent. |
| Actions | A receipt's order and registered pass identifier and version. Missing evidence, native abstentions, stale or unknown passes, invalid receipts and shadow-only plans receive explicit ineligibility reasons. A snapshot with no eligible receipt records `no_eligible_actions`. |

A baseline with no operations or unsupported execution IR cannot make a
candidate eligible. Each span name declared as required must have a
successful observation. A different span with the same coarse role cannot
satisfy that declaration. The exported view contains the abstention reason
and coarse counts without exposing the name of the missing operation.

Counts, elapsed milliseconds and input tokens are rounded down to powers of two.
Counts cap at 1,024. Elapsed milliseconds and input tokens cap at 1,048,576.
Zero is distinct, and positive sub-millisecond durations use bucket 0.5.
These coarse aggregates describe the baseline. The snapshot
does one IR build, linear counting over the resulting
operations and edges, and canonical checksum verification for up to 64 dry-run
receipts. Large traces and receipts still carry their normal IR and parsing
costs. This API adds no provider traffic or runner executions.

## Privacy and compatibility

Export the portable view returned by `features(scope)`. It contains bounded
counts and closed categories. Source/model/framework version values, project
identifiers, span and run IDs, prompts, outputs, source locations, receipt
hashes, content fingerprints and arbitrary labels stay out of the view. Passing
`roles` opts into projection of explicit operation roles. It never loads
semantic similarity metadata or captured content. Keep the source trace and
original receipts subject to the project's access and retention settings.

The in-memory scope guards the API's reads and comparisons. Hosts are still
responsible for access control once they export a view. Keep exported snapshots
under the same project boundary and retention policy as your learning data. A
separate consent and data review is required before transferring anything across
projects. The API offers no cross-project matching or export mechanism.

The view identifies itself as `agentloop.workload_context/v1`. Existing traces
and sessions need no migration. Unknown inputs remain missing. Persisted
learning datasets need an explicit host-owned adapter to map action indices and
project-local case identity into a frozen split and decision record. Selection
probabilities, candidate outcomes, independent scores and promotion decisions
belong in their corresponding decision, evaluation and review artifacts.

Run `uv run --frozen python -m pytest tests/test_workload_context.py -q` to check
projection, compatibility, ineligibility, privacy and session timing locally.
