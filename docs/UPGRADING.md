# Existing installations and stored data

The TypeScript SDK is published on npm as `agentloop-profiler` and is versioned
separately from the Python package. Upgrade it in your application with
`npm install agentloop-profiler@latest`. Native trace schema 1.1 and API v1,
not package versions, determine compatibility with the Python CLI and server.

Version `0.3.2` adds `record_model_usage` for reporting a model call's token
counts from inside the call, and fixes how a stopped process tree is reported on
Windows. Nothing changes for existing code, traces or stores. Model calls that
report usage with it now carry provider token counts instead of `unavailable`,
so cost estimates and token-based findings, such as checking a smaller model,
can apply to them.

Version `0.3.1` adds the unified optimization workflow: one resumable,
approved session from baseline to a reviewable verdict, with stage, scheduling
and shadow-retry passes, opt-in content capture, cross-run evidence and pilot
records. It also fixes bugs found in that workflow. Everything new is opt-in,
and existing traces, API v1, native trace schema 1.1 and the database migration
IDs are unchanged. No stored-data rewrite is needed. What can change for
existing users:

- **Candidate execution.** `execute_candidate` (and MCP `execute_candidate`)
  now gives the validation command a minimal environment, without your
  credentials. Pass `env=` for what it needs, or `inherit_env=True` for the old
  behaviour. A checkout that changes during the run gives `status: "invalid"`.
  Results add `validation_passed`, `verified_improvement` (always false),
  `runner` and `cleanup`.
- **Memoize pass version 2.** `ast.memoize_pure_function` now proposes a
  bounded `functools.lru_cache`, and only when the request declares the cache
  size, scope and freshness and hashable arguments and immutable returns. It
  abstains on requests that worked before. See
  [the pass](TRANSFORMATIONS.md#astmemoize_pure_function).
- **Optimization search reports are schema v2.** Failed, errored and
  interrupted attempts now count toward `max_cost_usd`. With a cost budget, a
  failure whose cost is unknown stops the search (`cost_unknown`) unless the
  evaluator declares `max_attempt_cost_usd`; it used to count as zero. Reports
  add `budget` and `planned_attempts`, and each attempt has `cost_usd`. A plain
  `evaluate` callback still works and is reported as cooperative. See
  [optimization search](OPTIMIZATION_SEARCH.md#hard-and-soft-limits).
- **Acceptance contracts.** `SearchSpec(acceptance=AcceptanceContract(...))`
  makes held-out decisions require absolute quality, completion, a practical
  effect with an interval, and secondary limits. They can then also be
  `indeterminate`. Without a contract, decisions are unchanged but name their
  `policy`, `legacy_positive_mean_gain`. See
  [acceptance contract](OPTIMIZATION_SEARCH.md#acceptance-contract).
- **Four new passes** in `default_registry()`: `stage.skip_unchanged_check`,
  `stage.skip_redundant_retrieval`, `stage.deduplicate_context` and
  `stage.request_local_reuse`. Code that expects exactly two registered passes
  needs updating. Existing passes are unchanged. Session reports list the new
  passes as abstained for matching findings until the config declares their
  stages. See [stage passes](TRANSFORMATIONS.md#stage-passes).
- **Two more passes**, `schedule.concurrent_tools` and `retry.shadow_limits`,
  bring `default_registry()` to eight. Their findings (`parallelize_tools`,
  `add_schema_validation`, `runaway_loop`, `tool_oscillation`) are no longer
  reported as unsupported in sessions. Session reports add
  `shadow_proposals` and `prediction_check`, and bindings can have status
  `shadow`. See
  [scheduling and retry passes](TRANSFORMATIONS.md#scheduling-and-retry-passes).
- **Content capture** (`agentloop.content_capture`) is new and opt-in. The
  LangGraph `trace_node` and `instrument_state_graph` take a keyword-only
  `content=` argument. Without it, nodes are traced exactly as before. With a
  `check`, `rewrite` or `rephrase` role, a node is recorded as a model span
  instead of a tool span. See
  [capture from declarations](CONTENT_FINGERPRINTS.md#capture-from-declarations).
- **Session approval.** `agentloop session run` and `session resume` now
  need `--approve PLAN_ID`, from `session plan` or `session status`. Sessions
  were added after 0.3.0, so no released command changed. `run_session(...,
  approval=...)` is optional in the Python API. Sessions frozen before this
  change have no plan id and resume without one through the Python API only.
- **Session scorers and plans.** Session configs can declare `scorers`, host
  modules for tasks scored by `{"type": "custom", "callable": "module:function"}`.
  Plans list them and cover their hashes. `session plan` adds `least_attempts`
  and `budget_covers_held_out`, and warns when `max_attempts` can't cover the
  baseline and held-out runs.
- **`agentloop mcp`** refuses request ids that aren't strings or integers, and
  ids already in use. It refuses calls beyond `--max-inflight` (default 4) as
  busy. See [time limits and cancellation](MCP.md#time-limits-and-cancellation).

Version `0.3.0` adds the quality-constrained optimization toolkit. Everything
in it is opt-in, and existing traces, API v1, native trace schema 1.1 and the
database migration IDs are unchanged. No stored-data rewrite is needed. What can
change for existing users:

- **Ranking.** `route_to_smaller_model` (rule 1.3) now ranks after every other
  finding until the ranking inputs declare `smaller_model_quality_check:
  passed`. Its title now reads "Check quality before routing ...". Finding IDs
  keep their previous values. The ranking version is 1.1.
- **New rules on opt-in data.** `unchanged_output` and `repeated_result`
  report only on traces that carry content fingerprints from `record_content`.
  Other traces see no new findings.
- **Module layout.** `agentloop.store`, `agentloop.cli`, `agentloop.improvement`
  and `dashboard/app.py` were split into smaller modules. Every public import
  still works. Code that monkeypatched implementation details must patch the
  module that now holds them:
  - `agentloop.store.apply_sqlite_migrations` and `sqlite3.connect` are in
    `agentloop.store_sqlite`;
  - `verify_api_key_hash` lookups for both stores are in `agentloop.store_common`;
  - `agentloop.improvement._invoke` is `agentloop.improvement_capture._invoke`.
- **New, opt-in modules:**
  - [source provenance](SOURCE_PROVENANCE.md);
  - the [execution IR](EXECUTION_IR.md);
  - [timing sensitivity](TIMING_SENSITIVITY.md);
  - the [transformation registry](TRANSFORMATIONS.md);
  - [request-local reuse](REQUEST_REUSE.md);
  - [schedule compilation](SCHEDULE_COMPILER.md);
  - [retry and loop passes](RETRY_PASSES.md);
  - the [optimization search](OPTIMIZATION_SEARCH.md);
  - [conditioned calibration](CONDITIONED_CALIBRATION.md);
  - the `agentloop mcp` [server](MCP.md);
  - [system telemetry](SYSTEM_TELEMETRY.md);
  - [content fingerprints](CONTENT_FINGERPRINTS.md).

  None of them changes what existing code records or executes.

Version `0.2.0` adds the guided `improve init`, `capture`, `start` and `finish`
workflow. Python 3.11 remains the minimum. Existing explicit `--tasks FILE`
commands and runner argv remain valid; `agentloop.toml` is optional data-only
configuration. Native trace 1.1, task/session 1.0, API v1 and database migration
IDs remain unchanged. No stored-data rewrite or numbering reset is required.

Retain old captures and sessions. New attempts use fresh output directories.
Guided results now apply execution, independent quality and positive measured
improvement checks to linked native intervention gates as well as the report.
Previously rejected attempts must not be interpreted as accepted because of an
older intervention gate field. Frozen existing sessions remain readable.

The 0.2.0 Hermes observer accepts >=0.21.6,<0.24. Real-host checks are
pinned to 0.22.7 and 0.23.1, and 0.21.6 has contract coverage.
Re-export the plugin from the upgraded package into the intended Hermes profile.
See [guided onboarding](GUIDED_OPTIMIZATION.md) and
[release readiness](RELEASE_0_2_AUDIT.md).

Schema-repair rule 1.2 requires `retry_reason: invalid_output_schema` or
`reason: schema_validation_failed`. All retry spans stay in the metrics. Existing
traces without a declared structured-output cause can produce fewer schema-repair
recommendations. The rule's estimate applies only to the qualifying spans.

Version `0.1.1` requires **Python 3.11 or newer** so supported installations can
use patched dependencies. It adds Hermes tracing and fixes CLI output collisions,
retry/error reporting, and API client credential handling. Native trace schema
1.1, API v1, and database migration IDs continue unchanged; retain existing data.
The TypeScript SDK was then a separately versioned source package; it has since
been published on npm.

Version `0.1.0` includes the evidence workflow: canonical findings and estimator
provenance, intervention records, paired studies, offline HTML reports, telemetry
conformance, API v1, graph fixes and explicitly opt-in runtime harness adapters.
The distribution remains `agentloop-profiler`; imports and the
CLI remain `agentloop`.

## Upgrade order

1. Back up the database and retain the previous package/deployment configuration.
   Test restoration before upgrading a production store.
2. After the release is published, install the exact `agentloop-profiler==0.2.0`
   version for server/dashboard first.
   Package numbering resets independently of data schemas; refresh version pins
   and explicitly reinstall when moving an existing higher-numbered installation.
   Initialize
   the configured store with `agentloop init-store`, then check `/readyz` and read
   an existing project trace before resuming writes.
3. Upgrade Python clients and CLI installations. The new client sends `/v1`
   requests and needs the upgraded server. Configure the server origin or mount
   path; the client normalizes an optional trailing `/v1`. Old clients can
   continue using unversioned routes throughout 0.x.
4. Update scorer configurations and explicit diagnosis writes as described below.
   Re-run your task-specific quality fixtures and CI gates on retained traces.

See [API v1](API_VERSIONING.md) for the route mapping. `/health` and `/readyz`
remain supported. Unversioned application routes are deprecated; their earliest
removal is 1.0 with a release notice.

Repeat the optional extras you use when upgrading so pip applies their patched
dependency requirements. For example, upgrade a dashboard/API installation with:

```bash
python -m pip install --upgrade "agentloop-profiler[dashboard,server]==0.2.0"
```

Installing only the base package does not upgrade optional dependencies left in
an existing environment. Source development and standalone dependency groups also
declare their security floors for installers that do not read uv constraints.

Diagnosis GET requests now compute without persisting or superseding findings.
Use `POST /v1/traces/{run_id}/diagnosis`,
`AgentLoopClient.save_diagnosis(run_id)`, or `agentloop remote-diagnose` to save
recomputed findings. The legacy GET `/diagnose` alias is also read-only.

## Trace and token compatibility

Native traces now use schema **1.1**. Model events can record `token_provenance`
as `provider`, `tokenizer`, `user_supplied`, `estimated_words`, or `unavailable`.
Reports expose `token_status` independently of pricing completeness. Existing
schema 1.0 JSON remains readable without rewriting artifacts; missing provenance
is reported as `unspecified`, not promoted to provider usage.

For compatibility, cost gates continue evaluating legacy unspecified counts when
pricing is known. Counts explicitly marked estimated or unavailable make cost
gates indeterminate. They are non-failing by default, but fail a required positive
minimum cost improvement. Review `pricing_known`, `token_basis_evaluable`, and
cost/token status before interpreting a dollar delta as measured savings.
See [trace schema](TRACE_SCHEMA.md#token-provenance) and [pricing](PRICING.md).

Operation kinds are additive metadata; old event categories remain readable.
Estimator predictions now carry versioned inputs, coefficients, and assumptions,
and remain **uncalibrated**. An intervention gate pass is evidence only for its
configured checks and supplied pair, not proof of general recommendation quality.

## Quality scorer names

The misleading `regex` and `json_schema` scorer names are no longer accepted:

| Previous configuration | Replacement |
| --- | --- |
| `regex` | `glob`, `contains`, or `exact_match`, chosen for the intended comparison |
| `json_schema` | `required_fields` or `json_subset` |

These are semantic changes, not automatic renames. `glob` is bounded wildcard
matching, not a regular-expression engine. `required_fields` checks field presence,
not full JSON Schema validation. Rewrite and test fixtures accordingly; callers
needing a richer evaluator must supply and validate their own offline scorer.

## Database migration and recovery

The trace schema, database migrations and package versions are separate. Migration
**5**, `intervention_ledger`, creates the project-scoped `interventions` table in
SQLite and Postgres. The package numbering reset does not reset migration IDs.
Existing trace, finding, usage, and credential records are retained. Store
initialization applies pending migrations; repeated initialization does not
duplicate records.

For SQLite, use its backup API/`.backup` command or copy the database only after
stopping all writers. For Postgres, take a consistent `pg_dump` and verify that it
can be restored. Keep backups outside the active database path. Detailed commands
and deployment settings are in [production setup](PRODUCTION.md#database-schema-migrations).

There is no automatic down migration. If initialization fails, stop the rollout,
inspect the migration error locally, correct the reported cause, and retry store
initialization. Do not mark an unapplied migration as completed or drop evidence
tables to force startup. For rollback, stop writers, restore the pre-upgrade
backup, and redeploy the previous server/dashboard/client versions together.
Restoration discards post-backup writes; preserve those artifacts separately
before rollback when necessary.

## Verify the installation

In a fresh environment outside the source checkout, install the release and run:

```bash
python -m pip install --force-reinstall agentloop-profiler==0.1.1
agentloop quickstart --out quickstart.json
agentloop analyze quickstart.json --html report.html --json-out analysis.json
```

The synthetic trace should yield findings and a self-contained HTML report. Follow
the [evidence workflow](EVIDENCE_WORKFLOW.md) for a reproducible study and ledger
example that retains a rejected quality outcome and unknown cost. These fixtures
test artifact behavior, not real-world performance improvements.

Release CI also runs the installed-wheel study and intervention smoke documented
in [the release guide](RELEASING.md). A merged release-preparation PR is not proof
of publication: verify the exact tag's validation, GitHub assets and `SHA256SUMS`,
and PyPI publication separately. The `pypi` environment approval remains required.
