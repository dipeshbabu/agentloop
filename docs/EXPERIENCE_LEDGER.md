# Optimization experience ledger

The offline Python API in `agentloop.experience_ledger` projects existing native
evidence into immutable, project-scoped snapshots for later evaluation. A
snapshot retains provenance, selection context, outcome, effort, and missing
measurements. The search and intervention receipts remain the original evidence.

## Project a search report

Use `source_digest(report)` at evidence intake and keep the expected digest
with your provenance record. This digest covers the complete object, including
wall-time and effort fields omitted by the native search report's digest.
`from_search_report` validates both before projecting the records. It accepts
the `agentloop.optimization_search/v2` report from `run_search` or a unified
session's `search.json` when it contains that native report. Projection runs no
candidate, verifier, or model call.

The host assigns opaque project, application, and task group IDs. Assign all
cases before importing, including cases with no recorded attempts. A group
must stay in one declared split within the application. Give an aggregate
decision its own task group. An accepted decision belongs to the held-out split.

```python
from pathlib import Path
import json

from agentloop.experience_ledger import (
    ExperienceScope,
    build_snapshot,
    export_snapshot,
    from_search_report,
    read_snapshot,
)

report = json.loads(Path("runs/session-1/search.json").read_bytes())
scope = ExperienceScope("project_1", "app_1", "group_a", "tuning", "developer_controlled")
cases = {
    "t1": scope,
    "h1": ExperienceScope("project_1", "app_1", "group_b", "held_out", "developer_controlled"),
    "h2": ExperienceScope("project_1", "app_1", "group_b", "held_out", "developer_controlled"),
}
decision_scope = ExperienceScope(
    "project_1", "app_1", "decision_1", "held_out", "developer_controlled"
)
evidence_digest = Path("private-provenance/search.sha256").read_text().strip()
rows = from_search_report(report, expected_sha256=evidence_digest, cases=cases,
                          decision_scope=decision_scope)
snapshot = build_snapshot("project_1", rows)
path = export_snapshot("runs/experience", snapshot, project_id="project_1")
reloaded = read_snapshot("runs/experience", path.stem, project_id="project_1")
assert reloaded == snapshot
```

The map must match the report's frozen case IDs and splits. Set `source_revision`,
`model_version` and `framework_version` when recorded. Omitted versions stay
unknown. Evidence kind is a host declaration. Use `synthetic` for fixtures,
`developer_controlled` when the developer controls evaluation, and
`independently_measured` for separately permissioned independent evidence.
Records with unspecified provenance remain labeled `unspecified`.

## Read the fields

| Field | Meaning |
| --- | --- |
| `source` | Kind, complete receipt SHA-256, native receipt ID, and the attempt or decision slot. No file paths or embedded source payloads. |
| `scope`, `versions` | Host-assigned scope identifiers, declared evidence class, and known version labels. |
| `selection` | Search basis, phase, available atomic candidates and chosen action IDs. Native v1 does not establish an action propensity, so it is `null`. The action tokens are project-scoped. |
| `outcome` | Status, applicable checks, the gain metric, and the interval for the held-out effect where available. A successful process produces `observed`. Only a decision that meets the frozen held-out acceptance contract produces `accepted`. |
| `measurements` | Trial metrics, search-reported evaluation time, estimated cost, reported cost with its basis unspecified, and predicted savings. `null` preserves unavailable evidence. |

Failure, cancellation, rejection, no-op, indeterminate decisions, and untried
single actions remain visible. An untried action has an empty selection and
unknown outcome measurements. The adapter does not enumerate hypothetical
combinations.

## Import an interrupted search

When an interrupted session returns a `search_checkpoint`, copy its path and
SHA-256 digest from the response or `agentloop session status`. Read that
checkpoint instead of `search.json` and use its digest as `expected_sha256`
in the same `from_search_report` call. A checkpoint has the same frozen case
split and preserves the incomplete decision. A later resume leaves the
checkpoint intact.

Use one checkpoint or final report per session when summarizing attempts.
Successive reports can include the same replayed journal entries. If the
session stopped before writing a checkpoint, its original journal remains the
source of evidence until resume can produce a search report.

The native search receipt's `cost_usd` can come from a trace-derived estimate,
so the ledger preserves it as `reported_cost_usd` with observed billing unknown.
If the trusted host evaluator can account for the complete bill for an
attempt, it can include this entry in its native result's `receipt` mapping:

```python
{
    "agentloop.observed_billing": {
        "schema": "agentloop.observed_attempt_billing/v1",
        "cost_usd": actual_billed_amount,
    }
}
```

The native report digest binds this entry to its attempt. The ledger copies
it into `observed_cost_usd`, including an explicit zero or a bill for a failed
attempt. Leave the entry out when billing is partial or unknown. Keep trace
pricing and unverified charges in the usual `cost_usd` field.

The search's reported `evaluation_s` is elapsed time for the evaluator call.
In a resumed session a call can replay an existing receipt. Use an original
measurement to estimate actual experiment overhead for resumed work.
The ledger retains finite quality scores on the scale used by the native
search scorer.

## Migrate an existing intervention

Use `from_stored_intervention(store, intervention_id, scope)` on an existing
trace store. It retrieves the intervention within `scope.project_id` and checks
its native ID. The projection preserves the replay evidence and prediction
for one target finding. Multiple predictions stay linked through the original
receipt, since overlapping estimates would require separate interpretation.
Legacy passing replays are recorded as `observed` with their configured gate
result. The record does not establish a held-out acceptance contract or billing.
Unknown pricing stays unknown.

## Integrity and storage

Record identity is tied to project, receipt, and slot. Repeated identical rows
are deduplicated. A conflicting representation of the same row fails
validation. All rows from one native receipt must agree on its full SHA-256
digest, application, and evidence class. An accepted decision requires a
held-out scope, passing quality and effect checks, and a positive lower bound
for the measured effect. Snapshot records are
sorted by identity, bound to their manifest
digest, and stored under the expected project ID. Exports use the existing
artifact lock and publish a complete immutable JSON file atomically. Reads
require the expected project and a pinned digest, and reject duplicate JSON
fields. The API validates at most
10,000 input records and limits snapshot artifacts to 32 MiB. Identical export
retries reuse the exact file.

Keep snapshots and their evidence hashes inside project access controls and
apply the project's retention rules. Digests establish content consistency.
Their integrity depends on retaining the expected digest through a trusted path.
Use opaque scope labels and keep test, training, and evaluation assignments
under host control. No application source, prompts, raw outputs, free-text
failure details, or cross-project content fingerprints are copied by the
adapters. Action tokens are stable only within the supplied project namespace.
They do not make guessable action names anonymous.

Run `uv run --frozen pytest -q tests/test_experience_ledger.py` for the native
projection, failure and cancellation, unknown usage, scope checks, legacy
migration, and import/export coverage. The volume fixture projects, exports,
and reads back the full 10,000-row limit with an incomplete held-out run.
