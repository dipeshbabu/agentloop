# Changelog

Changes to AgentLoop follow [Semantic Versioning](https://semver.org/).
The published version sequence starts at `0.1.0`; routine releases increment the
patch number, such as `0.1.1` and `0.1.2`. Package versions are separate from
trace, study, receipt, API and database schema versions.

## [Unreleased]

### Added

- The read-only MCP server can evaluate frozen offline policies using the same
  workspace-local evidence format as the policy CLI.
- Interrupted optimization sessions save immutable search checkpoints that can
  be imported into the experience ledger before a session finishes.

- Offline policy evaluation for frozen, grouped workloads. Replay complete
  outcome fixtures or evaluate logs with known selection probabilities. Reports
  retain missing evidence, overlap, weight concentration, and clipping results.
- Project-local workload context can freeze coarse baseline features and
  dry-run eligibility before a tuning attempt. See
  [workload context](docs/WORKLOAD_CONTEXT.md).
- Export project-scoped optimization experience from native search reports and
  stored interventions. Snapshots preserve failed attempts and unknown metrics.
  See [the experience ledger](docs/EXPERIENCE_LEDGER.md).
- Fit an inactive estimate of optimization acceptance and gain from grouped
  experience snapshots, then score it on disjoint groups. See
  [offline outcome models](docs/OUTCOME_MODELS.md).
- Review allowlisted memoization cache sizes using the existing transformation
  checks. Each alternative requires its own independent validation. See
  [cache size proposals](docs/PASS_PROPOSALS.md).
- An offline selector can rank host-approved actions from calibrated evidence,
  fall back to host order, and replay recorded decisions. See
  [intervention selection](docs/INTERVENTION_SELECTOR.md).
- `agentloop policy evaluate` reads local protocol, policy, and evidence JSON
  files and prints the offline report as JSON.
- Finding benchmarks can explain labeled errors and review allowlisted evidence
  prerequisites against the frozen corpus. See
  [finding benchmarks](docs/FINDING_BENCHMARKS.md).
- Opt-in host scorers can supply required workflow checks from synthetic state
  fixtures and other host-owned observations during an optimization session.
- Offline outcome analysis can estimate attempt trace duration and observed
  billing by cohort, and compare frozen gain forecasts on matched holdouts.
- Opt-in adaptive search uses prior evidence to order tuning trials and
  reserves capacity for the frozen held-out verification.
- Offline learning rounds pin fitting inputs, a fresh paired comparison, and
  an explicit review in resumable local receipts.
- Reviewed optimizer strategy versions support scoped ordering, drift-based
  fallback, and exact local rollback.
- Finding benchmarks can freeze a development-only prerequisite proposal and
  review per-case gains and regressions from a separate detector revision.
- Memoization cache reviews can prioritize allowlisted trials using pinned,
  scope-matched native session history.
- The self-profile harness can compare pinned revisions across native trace
  ingestion, analysis, and search bookkeeping with paired verification.
- The chronological retrieval benchmark compares static, empirical, and
  adaptive ordering across fresh matched-budget learning rounds.
- The learning CLI and MCP tools expose pinned rounds and strategy evidence,
  with explicit approval for offline fitting and scoped ordering changes.
- Multi-run execution IR records declared flow and observed coverage, with
  an optional path prerequisite for memoization proposals.

### Fixed

- Acceptance-based optimization searches skip optional combination trials
  that would use attempt slots needed for the frozen held-out pairs. Older
  sessions retain their search schedule when replaying the attempt journal.
- Session plans use the evaluator's default repetitions and attempt limit when
  those settings are omitted, so budget warnings match the actual held-out plan.
- Offline policy evaluation accepts read-only evidence mappings and preserves
  finite results when weighted outcomes are extremely small or cancel out.
- Execution IR preserves read-before-write ordering for shared state keys and
  abstains on malformed state and scope declarations.
- Session scorers execute the exact source bytes verified against the approved
  plan, including when a local bytecode cache exists.
- New optimization sessions reserve and persist search attempts before running
  them. Interrupted dispatches consume their original slot and replay as
  incomplete evidence, with unknown spend kept visible.
- The independent pilot tracker requires a checked held-out workflow before
  counting an external application as complete. Pilot record validation
  catches inconsistent dates, non-finite measurements, and nested contact details.
- Experience snapshots check that records from one receipt agree on their
  provenance and that accepted decisions passed held-out quality checks.
  Native search quality scores retain the scorer's original scale.
- Workload context withholds candidate eligibility when the baseline is empty,
  has unsupported dependencies, or lacks a successful required operation.

## [0.3.2] - 2026-12-08

### Added

- A second fresh benchmark of the v0.4 workflow, closing two gaps the first
  December run left: its sessions ran out of a mis-sized budget, and its
  harmful-change control never ran. On 80 new tasks, with a 200-attempt budget
  and token counts recorded, the workflow **verified two optimizations**:
  skipping the coding agent's review (43.1% faster, interval 34.7% to 49.9%)
  and the extraction agent's second retrieval round (30.3% faster, 19.6% to
  39.5%), each with no answer worse. It rejected a concurrency change that
  measured 25% slower, refused the harmful small-model switch, and never
  accepted an identical configuration. See
  [the second fresh benchmark](docs/OPTIMIZATION_BENCHMARK_2026_12B.md).
- `record_model_usage(input_tokens, output_tokens)` reports a model call's token
  counts from inside `trace_model_call` or a `@traceable(kind="model")`
  function, for clients that learn usage only from the response. Before, such
  calls recorded no counts (`unavailable`), so cost was unknown and the
  smaller-model finding never applied to them.

### Fixed

- On Windows, a timed-out or cancelled command's process tree is no longer
  reported as not stopped when its parent exited on its own while `taskkill`
  stopped its children (as a Python launcher does). `taskkill` exits 255 in
  that case; a second pass now confirms nothing is left.

### Changed

- The Docker image and standalone executables are built with the updated locked
  dependencies, including Streamlit 1.68, uvicorn 0.55 and httpx2 2.18. The
  package's dependency ranges are unchanged.

## [0.3.1] - 2026-12-03

### Added

- An independent developer pilot protocol (#444). Pilot records gain a
  version 2 that says who took part (`independent_developer`, `maintainer`
  or `ai_coding_agent`) and whose application it was. It also records the
  frozen quality checks, the verified outcome, savings as measured, estimated
  or unknown, setup failures, help by source and continued use.
  `pilot_cohort_report` and `python -m agentloop.pilot_records report` keep
  each kind separate, with denominators. **No independent developer has
  taken part yet**: the only pilot is AI-run, and the goal of an externally
  owned application completing the workflow is open. Version 1 records stay
  valid. See [independent developer pilots](docs/HUMAN_PILOTS.md).
- Cross-run evidence, `agentloop.cross_run` (#443).
  - `execution_signature` reduces a trace to declared roles, structure,
    measurements and per-role fingerprint outcomes, without text, digests or
    ids.
  - `analyze_cohorts` counts per workload, model, framework and version how
    many tasks each role changed anything on, with a Wilson interval and
    optional task conditions. It abstains on sparse, incompatible, poorly
    covered, drifting or heterogeneous cohorts and never flags a required
    step.
  - Observed equality, judged similarity and contribution, and measured
    effects stay separate. No finding authorizes a change.
  - `attach_measurements`, `evaluate_findings` and `calibration_observations`
    refuse evidence measured on discovery tasks.

  On 96 fresh tasks the per-trace rules flagged 4 steps, 3 of them needed
  (precision 0.25). Cross-run analysis flagged none: it avoided all three
  false positives and missed the one removable step. See
  [cross-run evidence](docs/CROSS_RUN_EVIDENCE.md).
- The December 2026 optimization benchmark (#442). It compares the v0.4
  workflow with no change, the v0.3 heuristic and a manual change, using:
  - 80 fresh tasks across four new agents (extraction, math, a tool-heavy
    paragraph lookup and coding), with independent SQuAD, GSM8K and
    HumanEval scorers;
  - single-step ablations as labels;
  - repeated, shuffled runs;
  - negative controls.

  **No useful optimization was verified.** AgentLoop flagged all three
  removable steps (precision 0.6, recall 1.0) and proposed the right change
  for each. Two sessions ended incomplete, because the frozen budget was
  smaller than their own held-out plan. The third was rejected on a tuning
  task. A simulated 59% concurrency gain measured 5% slower. Identical
  configurations were never accepted. A harmful-candidate control wasn't
  exercised.

  Supporting changes: session configs can declare host `scorers` for graded,
  independent scoring, and `session plan` now warns when the attempt budget
  can't cover the held-out runs. Evidence is in
  `research/optimization-benchmark-2026-12`.
- A complete CLI and MCP session workflow (#441). New commands:
  - `agentloop session init` writes a starting config.
  - `session plan` is a dry run that shows the commit, runner, environment
    names, budget, held-out runs and output directory, with a `plan_id`.
  - `session run` and `session resume` need `--approve PLAN_ID` and refuse
    an approval that doesn't match the current plan.
  - `session status` shows progress and record integrity.
  - `session review` shows the verdict and evidence. Its
    `verified_improvement` is true only for intact, finished sessions whose
    held-out evidence met the acceptance contract, and it exits 1 otherwise.

  The MCP server adds read-only `session_plan`, `session_status` and
  `session_report`. With `--allow-execution`, it also adds stoppable
  `session_run` and `session_resume`, which need the plan id and confine the
  config's paths to the root. CI runs one session through the installed
  wheel's CLI and through stdio MCP and checks that the verdicts match, and
  that:
  - wrong, stale and malformed approvals are refused;
  - a read-only server can't execute;
  - a time-limited run is interrupted, never verified.
- Opt-in content capture from declarations (#440).
  `@capture_content(role=..., input=...)` fingerprints only a step's
  role-appropriate values: draft and checked draft, or query and results.
  It records only inside a `content_capture(CapturePolicy(...))` block.
  Credential-like mapping keys are dropped before hashing. A `redact` hook,
  role limits and a size bound are available. Failed calls, interrupted
  streams, unsupported or oversized values and missing outputs are skipped
  and counted in `agentloop.content_capture` coverage metadata, never
  guessed. Sync, async and generator steps are supported, and
  `rotate_content_key` starts a new scope within a trace. The LangGraph
  adapter takes the same declarations by state key, checked against
  LangGraph 1.2.11.

  A fresh 10-agent evaluation scores detection, stage-pass candidates and
  held-out removal separately. Detection precision was
  0.375, candidate precision 0.5, and removal
  precision 1.0 with recall 0.75; the one miss had
  capture off and abstained. Capture cost about
  63 µs per step on one machine.
- Scheduling and retry candidate plans (#439). `schedule.concurrent_tools`
  raises the `max_concurrency` a host passes to `ToolScheduler`. It applies
  only when every sibling group of the declared tools compiles from declared
  dependencies, effects and state keys, and no call failed. Writes must be
  idempotent, and the declared rate limit must admit the new concurrency.
  Results stay in serial order, and failure, cancellation and deadline
  behaviour is unchanged. `retry.shadow_limits` writes `propose_limits`
  limits as a shadow-mode guard. It never writes or changes an enforcing
  one, keeps transport and semantic retries, and names non-idempotent
  retries for review.

  Sessions search schedule candidates. They report the simulated gain next
  to the measured held-out interval: on the test workload, 79% simulated
  against 77–78% measured. A variant that ran faster but answered wrongly
  under concurrency was rejected. Shadow guards are replayed on the baseline
  runs and reported, never searched or recommended.
- Stage passes (#438). Four config passes act on `unchanged_output`,
  `repeated_result`, `cache_context` and request-local-reuse findings. Each
  changes one host-declared JSON switch and never deletes code:
  `stage.skip_unchanged_check`, `stage.skip_redundant_retrieval`,
  `stage.deduplicate_context` and `stage.request_local_reuse`. Each pass
  checks:
  - required and compliance declarations;
  - effects;
  - failed calls and nested steps;
  - complete fingerprint provenance.

  Skipping a verifier or a retriever needs explicit `allow_skip`. The verifier
  pass needs every output unchanged. The retrieval pass needs every later call
  to add nothing within one authorization and freshness scope, with no other
  step consuming its output. Candidates record the affected calls, savings
  labelled as an estimate, the declarations used and validation obligations.
  Optimization sessions bind them to findings through `passes` stage
  declarations.

  On a fresh workload where the check was needed only on held-out tasks, the
  session proposed switching the check off, then rejected it on quality
  despite a speedup of nearly 100%.
- Optimization sessions (#437). `agentloop session run` takes
  an agent from a baseline to a reviewable verdict from one host config: no
  pass requests or evaluation callback to write. It freezes the config,
  source revision, workload, runner and pass versions; captures a baseline in
  a temporary worktree; maps real findings to registered passes using
  host-declared effects and pass settings (keeping abstentions and
  unsupported findings with reasons); searches candidate combinations, each
  in its own worktree; and judges the selection on held-out tasks against a
  frozen acceptance contract. `report.json` and `report.md` hold the verdict,
  evidence, diffs, receipts and how to apply or undo a change. Nothing is
  applied. Every attempt is journalled with a hash chain, so an interrupted
  session resumes (`agentloop session resume`) without rerunning recorded
  attempts; edited configs, candidates, journals, traces or a moved checkout
  are refused. `agentloop session verify DIR` checks a session directory.
- Acceptance contracts for optimization decisions (#435). A positive mean
  gain is not an improvement: `AcceptanceContract` is frozen into the search
  specification and requires every held-out candidate run to complete, reach
  an absolute quality floor (an equally wrong baseline doesn't excuse it),
  stay within the allowed drop and pass its declared checks. Its primary gain
  must clear a minimum practical improvement across repeated, counterbalanced
  pairs: averaged per case, then bootstrapped over cases, so repetitions
  aren't counted as tasks. Secondary metrics and tail latency stay within
  limits. Decisions can now be `indeterminate` when evidence is missing or
  insufficient. Without a contract, decisions are unchanged and say so
  (`policy: legacy_positive_mean_gain`).

### Performance

- `import agentloop` takes 7 ms instead of 380 ms, and `import agentloop.tracer`
  70 ms instead of 340 ms. The package now loads each public name on first
  use, and the tracer loads the analysis engine only when `trace.report()` is
  called. Applications that only record traces no longer load the HTTP
  client, store, doctor or rules at startup. Public names, `dir(agentloop)`
  and `from agentloop import *` are unchanged.
- Every `agentloop` command starts about twice as fast: importing the CLI
  takes 0.36 s instead of 0.75 s, most of what remains being Typer and Rich.
  Command groups (`improve`, `aggregate`, `drift`, `harbor`, `hermes`,
  `telemetry`, `omnigent`, `harness`) load only when invoked, and commands
  import their analysis engine, store or HTTP client only when they run.
  Commands, options, defaults, help text and help order are unchanged.

### Fixed

- `agentloop session review` and `session status` no longer report a
  finished session's records as changed once the checkout moves to another
  commit, such as after its recommendation is applied and committed. Status
  shows `checkout_moved`; resuming still needs the frozen commit.
- Pressing Ctrl+C during `agentloop session run` or `resume`, or any other
  interruption of a candidate or session run, now stops the runner's whole
  process tree. On Linux and macOS the runner has its own session, so the
  terminal's interrupt never reached it, and it kept running unattended.
- `agentloop session review` no longer crashes when the held-out
  improvement interval wasn't computed; it says so.
- A session killed between finishing its search and saving it no longer
  reports `incomplete` forever. The search result is saved before the state
  advances, and a resumed session searches again from its journal without
  rerunning attempts.
- Content capture no longer fingerprints only the first items of a generator
  that yields more than 64. That made two streams sharing a prefix look
  equal; such a step is now skipped as `too_large`.
- The MCP server confines a session config's scorer modules to the
  workspace root, as it already did the repo and workload.
- `stage.skip_redundant_retrieval` counts a later retrieval that returned no
  results as adding nothing, instead of abstaining.
- The optimization search counts what it can't see (#434). Failed, errored
  and interrupted attempts now count toward `max_cost_usd`; a failure of
  unknown cost used to count as zero. With a cost budget and no declared
  per-attempt bound, unknown cost stops the search (`cost_unknown`). Reports
  are schema v2, with a `budget` block that states each limit's use,
  overshoot, enforcement and whether it was hard, plus `planned_attempts`.
  An `Evaluator` can declare `enforces_deadline` and `max_attempt_cost_usd`
  to make limits hard: it receives the deadline, cancellation and remaining
  budget, and the search reserves the bound before each attempt.
  `process_evaluator` runs a command per attempt and stops it, with its child
  processes, at the deadline or on cancellation.
- Candidate execution and caching no longer overreach (#436):
  - The memoize pass proposed an unbounded, process-lifetime
    `functools.cache` from "pure and deterministic" alone. Version 2 proposes a
    bounded `lru_cache` only when the request declares size, process scope,
    static freshness, hashable arguments and immutable returns. It abstains on
    unhashable or mutable annotations, mutable literal returns and global
    state.
  - Validation commands inherited every environment variable, credentials
    included. They now get a minimal environment plus what you pass in `env=`
    (`inherit_env=True` restores the old behaviour).
  - `validation_passed` is now separate from `verified_improvement`, which is
    always false: execution doesn't measure.
  - A checkout whose `HEAD` or files change during the run gives `invalid`.
  - A `cleanup` receipt reports whether the worktree was removed.
  - The runner is recorded: the trusted host (not a sandbox) or an external
    `isolation` provider. `untrusted=True` refuses to run without one.
- `agentloop mcp` stops work it is asked to stop, and a bad request can no
  longer take it down (#433):
  - A request id that is a list or object crashed the server; ids must now be
    strings or integers, and an id still in use by a running call is refused.
  - `execute_candidate` stops its validation command *and the processes it
    started* on cancellation or timeout, removes its worktree, and reports how
    it stopped them and whether they are gone (`termination`). It used to stop
    only the direct child; on Linux and macOS a surviving child could also hold
    the call open past its time limit.
  - On Windows, `execute_candidate` hung until the client sent another
    message, because its `git` commands inherited the server's input pipe.
  - Other tools are in-process analyses that cannot be interrupted. A timed-out
    one is now reported as such (`stoppable: false, stopped: false`) instead of
    implied stopped, and it keeps its slot until it finishes.
  - At most `--max-inflight` calls (default 4) run at once; more are refused
    as busy instead of queueing behind stuck calls, whose wait used to count
    against their own time limit. A broken output stream cancels running
    calls.
- The CLI no longer crashes at startup when an older Typer is installed
  with click 8.2 or newer ("Secondary flag is not valid for non-boolean
  flag"). AgentLoop allowed Typer 0.12 to 0.15.3, which break with current
  click; it now requires `typer>=0.16.0`, and every Typer release from 0.16.0
  to 0.29.3 was checked against the newest click it allows. CI now also
  smoke-tests the CLI with the lowest allowed Typer and Rich on Python 3.11.
- `agentloop mcp` now honours `notifications/cancelled` for a running tool call.
  The stdio loop used to run each call to completion before reading the next
  message, so a cancellation arrived only after the call had finished. Tool
  calls now run alongside the reader, other requests such as `ping` are
  answered meanwhile, and a cancelled request gets no response, as the MCP
  specification asks.
- CLI input errors now state the problem before the file path. Rich's error box
  can't wrap a long path, so with a deep path the reason, such as "must contain
  at least one case" or the JSON error position, was cut off with an ellipsis.

### Changed

- Every top tab on the documentation site now has an icon, not just Home.
- Documentation pages keep a wider side margin on every page: 24px on phones,
  32px on tablets and 36px on desktops. The header, tabs and footer line up
  with it. Code blocks on phones stay inside that margin instead of running to
  the screen edge, and the home page no longer sits flush against the left
  edge on phones.
- Headings and body text on the documentation site step down on tablets and
  phones, so titles wrap less on small screens.
- `timing_sensitivity` no longer reruns its model for operations with slack:
  their gains are exactly zero. It simulates operations without slack longest
  first, up to `max_simulations` (default 64), and lists any others as not
  simulated instead of estimating them. A 2,000-span trace takes 0.8 s instead
  of 22 s, so `agentloop mcp` no longer times out on it. The execution IR's
  duplicate-ID check is now linear.

## [0.3.0] - 2026-11-26

### Added

- Opt-in content fingerprints and two deterministic finding rules that use them.
  `record_content(input=..., output=...)` attaches keyed digests of a step's
  input and output to its span, with no text. The key is random per trace and
  never saved, so digests can't be reversed by hashing guesses. They only show
  which values in one trace were equal.
  - `unchanged_output` 1.0 flags a model call, such as a final "verify the
    answer" call, that returned its input unchanged.
  - `repeated_result` 1.0 flags a retrieval or other tool call that found
    nothing new for a different input, plus a rephrase step that only fed it.

  Confidence depends on how often the pattern held in the trace and is at most
  `medium`. Traces without fingerprints get the same findings as before. A new
  labelled corpus of 15 synthetic cases, with its own CI gate, covers both rules
  without changing the existing corpus or its baseline. The benchmark protocol
  accepts a `content` evidence requirement. See
  [Content fingerprints](docs/CONTENT_FINGERPRINTS.md).
- An optimization benchmark and first-use pilot
  ([#406](https://github.com/dipeshbabu/agentloop/issues/406)). It ran three
  agents (math, extraction and coding) on local Qwen models against
  independently labelled GSM8K, SQuAD v2 and HumanEval tasks, plus a negative
  control. It compares no optimization, the existing top-ranked finding, a
  manual switch to the smaller model, and the guarded optimization search, on 25
  held-out tasks each. The top-ranked finding, a smaller model, cut quality on
  31 of 75 tasks. The search rejected that change and recommended none, and no
  finding caught the agents' redundant verification steps. One first-use pilot,
  run by an AI coding agent at the maintainer's request, reached an accepted
  change in 8.8 minutes. See [Optimization benchmark](docs/OPTIMIZATION_BENCHMARK.md)
  and `research/optimization-benchmark-2026-11`.
- `agentloop.system_telemetry`, optional and dependency-free:
  - `resource_span` records process CPU, resident memory and I/O per span,
    where the platform exposes them, with deterministic sampling.
  - `run_subprocess` records a command's lifecycle without its arguments.
  - `StreamTimer` measures time to first token.
  - `cached_input_tokens` reads provider-reported cached tokens.

  Unavailable values are `None` with a reason. Default spans are unchanged.
  See [System telemetry](docs/SYSTEM_TELEMETRY.md)
  ([#405](https://github.com/dipeshbabu/agentloop/issues/405)).
- `agentloop mcp` runs a local, dependency-free MCP server over stdio for
  coding agents. Read-only tools list traces, summarize them, rank findings,
  build patch plans, the execution IR, and timing sensitivity, and propose
  transformations. `execute_candidate` exists only with `--allow-execution` and
  needs `confirm: true`. Paths are confined to `--root`, recorded model text is
  redacted by default, results are marked as untrusted content, and every call
  has a time limit and can be cancelled. An example agent skill is in
  `examples/agent_skills/agentloop`. See [Coding agents (MCP)](docs/MCP.md)
  ([#404](https://github.com/dipeshbabu/agentloop/issues/404)).
- `agentloop.conditioned_calibration` fits median measured-to-predicted ratios
  with bootstrap intervals per pass and task cluster, falling back to coarser
  strata. Only observed outcomes are fitted. Estimated, missing and stale rows
  are counted, and negative results and confounders are kept. `evaluate`
  compares calibrated and raw predictions on held-out task clusters, reporting
  MAE, relative error, interval coverage and abstentions. Fitted models stay
  inactive until `approve` records a review. See
  [Conditioned calibration](docs/CONDITIONED_CALIBRATION.md)
  ([#403](https://github.com/dipeshbabu/agentloop/issues/403)).
- `agentloop.optimization_search` runs a bounded, seeded search over candidate
  interventions using a host-supplied `evaluate` callback. It measures the
  baseline, then each single intervention, then greedily combines compatible
  ones while reporting their interaction. It finishes with one held-out
  evaluation. Budgets cover attempts, elapsed time and measured cost, and it
  stops rather than guess at unknown cost. Cancellation and interruption stop
  it too. Every attempt is retained; the report includes the Pareto set, net
  gain and search overhead, and a decision for review. Nothing is deployed. See
  [Optimization search](docs/OPTIMIZATION_SEARCH.md)
  ([#402](https://github.com/dipeshbabu/agentloop/issues/402)).
- `agentloop.retry_passes` labels each retry group's cause (transport, schema,
  semantic, tool or unknown) and keeps transport and semantic retries as
  legitimate. It flags retries of tools not declared idempotent as
  `unsafe_retry`, and finds repeated identical calls and oscillation.
  `propose_limits` proposes bounded `LoopLimits` only where there is evidence of
  waste, and never tighter than a completed run needed. `shadow_policy` returns
  a shadow-mode harness config, and `compare_runs` rejects a faster candidate
  that completes less often. See [Retry and loop passes](docs/RETRY_PASSES.md)
  ([#401](https://github.com/dipeshbabu/agentloop/issues/401)).
- `agentloop.schedule_compiler` compiles groups of sibling tool calls from a
  recorded run into the existing tool scheduler's plan. It uses only declared
  dependencies, effects and state reads and writes. Groups with unknown or
  unsupported evidence abstain, and timing alone never implies independence.
  Candidate groups report the scheduler's effective dependencies, resource
  conflicts, and a simulated makespan under `max_concurrency`. `tool_calls`
  binds a group to callables for `ToolScheduler.execute`. See
  [Compiling a schedule](docs/SCHEDULE_COMPILER.md)
  ([#400](https://github.com/dipeshbabu/agentloop/issues/400)).
- `agentloop.request_reuse`: request-local reuse of tool results declared
  `read` or `none`, inside a `request_scope`. A key covers the tool, its version,
  the auth scope, an optional data version and the canonical input, and a hit
  compares the stored input in full. Nothing crosses requests or tenants, and
  inputs that aren't plain JSON bypass the cache. Results are deep copied, and
  errors aren't cached. Model output reuse is a separate opt-in.
  `deduplicate_context` never removes protected segments, and `compare_reuse`
  compares measured runs while keeping failed correctness and unknown costs.
  See [Request-local reuse](docs/REQUEST_REUSE.md)
  ([#399](https://github.com/dipeshbabu/agentloop/issues/399)).
- `agentloop.pilot_records` validates first-use pilot records, which carry an
  opaque participant ID and a consent reference and refuse personal fields,
  and summarizes them with denominators. It also compares optimization methods
  with a no-optimization baseline on held-out workloads, reporting quality
  regressions, unknown costs and improved negative controls. This is part of
  [#406](https://github.com/dipeshbabu/agentloop/issues/406). No participant data
  is included.
- `agentloop.transformations`, a registry of executable transformation passes.
  Each pass declares what it applies to, the evidence it needs, the effects it
  tolerates, its objective, validation and rollback. `propose` is a dry run that
  returns a unified diff and a deterministic receipt, or abstains with reasons.
  `execute_candidate(..., allow_execution=True)` applies a candidate in a
  temporary git worktree of `HEAD`, runs a host-supplied validation command
  without a shell, removes the worktree, and checks that the original checkout
  is unchanged. Two passes ship: `config.json_set` and
  `ast.memoize_pure_function`, which needs an exactly resolved source receipt
  and a declared pure, deterministic operation. See
  [Transformation registry](docs/TRANSFORMATIONS.md)
  ([#398](https://github.com/dipeshbabu/agentloop/issues/398)).
- `agentloop.timing_sensitivity` simulates, on a recorded run, how much sooner
  it would have finished if one operation were removed or made faster. It
  reports critical-path slack, the simulated gain for each leaf operation, and
  where the bottleneck moves. It abstains on missing or inconsistent timing,
  unsupported IR evidence, or a model that can't reproduce the observed
  runtime. `compare_prediction` sets a simulated gain against measured baseline
  and candidate runtimes, with a reproducible bootstrap interval, and labels the
  two kinds of evidence separately. See
  [Timing sensitivity](docs/TIMING_SENSITIVITY.md)
  ([#397](https://github.com/dipeshbabu/agentloop/issues/397)).
- A versioned execution IR (`agentloop.ir/v1`, `agentloop.execution_ir`) over
  the execution graph. It covers typed operations with effect, idempotency,
  determinism, state reads and writes, and authorization and freshness scopes.
  Each property records whether it was declared, observed, inferred or unknown.
  Edges record their kind: containment, data, state or sequence. Write
  conflicts, cycles and malformed declarations are reported under
  `unsupported`. `independence()` never treats inferred ordering or unknown
  effects as proof that work can be reordered. Serialization is canonical, and
  legacy report graphs migrate on load. See
  [Execution IR](docs/EXECUTION_IR.md)
  ([#396](https://github.com/dipeshbabu/agentloop/issues/396)).
- Opt-in source provenance for traced functions. `traceable(capture_source=True)`,
  or `AGENTLOOP_CAPTURE_SOURCE=1`, records each span's relative path, qualified
  name, line range and file digest under `agentloop.source`. It records no source
  text and no absolute paths. Patch plans resolve these receipts against the
  checkout: only an exact match is `rewrite_eligible`, and moved, stale,
  ambiguous, missing or unverified locations are reported explicitly. Name
  matches remain as leads, and traces without receipts plan as before. See
  [Source provenance](docs/SOURCE_PROVENANCE.md)
  ([#395](https://github.com/dipeshbabu/agentloop/issues/395)).

### Changed

- "Route to a smaller model" no longer ranks above other findings without
  quality evidence. In the [optimization benchmark](docs/OPTIMIZATION_BENCHMARK.md)
  it ranked first on every agent and cut answer quality on 31 of 75 held-out
  tasks. Rule `route_to_smaller_model` 1.3 keeps the finding and its ID, but it
  is now titled "Check quality before routing `step` to a smaller model", and its
  rewrite hint says a quality check is required first. It declares the new
  quality prerequisite `smaller_model_quality_check`: until that is declared
  `passed` with a source reference, the finding ranks after every other finding
  and needs evidence or review. Ranking schema 1.1 adds
  `quality_prerequisites`; stored 1.0 rankings sort as before. Not evaluated on
  the benchmark's held-out tasks, which informed it. See
  [quality prerequisites](docs/FINDING_RANKING.md#quality-prerequisites).
- The roadmap records the outcome of the quality-constrained optimization
  roadmap ([#394](https://github.com/dipeshbabu/agentloop/issues/394)). It maps
  each workstream to its guide and checks each exit criterion against the
  evidence. It also states that AgentLoop is neither a runtime enforcement layer,
  a sandbox, nor an agent framework.
- `agentloop/improvement.py` is split by stage into `improvement_capture`,
  `improvement_planning`, `improvement_decision` (`finish`) and
  `improvement_compare`. `agentloop.improvement` re-exports every name as the
  same object, and `improvement_cli` still calls each stage through it. Code
  that patched `agentloop.improvement._invoke` should patch
  `improvement_capture._invoke`. This completes the modularization in
  [#407](https://github.com/dipeshbabu/agentloop/issues/407).
- `dashboard/app.py` keeps page setup, sign-in and navigation. Shared data
  access, caching and rendering helpers moved to `dashboard/common.py`, and
  each of the 14 pages moved to its own `dashboard/views/` module with a
  `render(ctx)` function. `recent_traces` and `select_trace` now take the store
  and project explicitly instead of reading script globals, so concurrent
  sessions can't share them. `tests/test_dashboard_surface.py` renders every
  page and checks its structure against a snapshot recorded before the split
  ([#407](https://github.com/dipeshbabu/agentloop/issues/407)).
- `agentloop/cli.py` keeps the Typer app, shared helpers and sub-app wiring.
  Its commands now live in `cli_onboarding`, `cli_analysis`, `cli_setup`,
  `cli_store`, `cli_remote` and `cli_runtime`. Command names, order, options,
  defaults and help are unchanged, and `tests/test_cli_surface.py` checks
  them against a snapshot of all 89 commands. Helpers such as `console` and
  `AgentLoopClient` are still looked up through `agentloop.cli`
  ([#407](https://github.com/dipeshbabu/agentloop/issues/407)).
- `agentloop/store.py` is split into `store_types` (constants, errors and the
  `TraceStore` protocol), `store_common` (shared helpers and the optimization
  queue), `store_sqlite` and `store_postgres`. `agentloop.store` re-exports every
  public name as the same object, so imports don't change. Code that
  monkeypatched implementation details on `agentloop.store`, such as
  `apply_sqlite_migrations`, must patch the implementing module instead
  ([#407](https://github.com/dipeshbabu/agentloop/issues/407)).
- API key generation, hashing and verification moved from `agentloop/store.py`
  to `agentloop/store_keys.py`, the first step in splitting the store
  ([#407](https://github.com/dipeshbabu/agentloop/issues/407)).
  `agentloop.store` still exports every public name, as the same objects, and
  `tests/test_store_public_surface.py` pins that contract.
- The finding benchmark guide now reports the archived baseline (source revision
  `41e0cc5`, precision 8 / 10) and the current rules (8 / 8) separately, with
  their counts and denominators. Before, the guide described the corrected rules
  but used the present tense for the baseline's 0.5 per-rule precision.
  `tests/test_finding_benchmark_docs.py` regenerates both tables from the
  checked-in baseline and a fresh evaluation, and fails if the guide drifts
  ([#408](https://github.com/dipeshbabu/agentloop/issues/408)).

## [0.2.10] - 2026-11-25

### Added

- `release-npm.yml` creates a "TypeScript SDK X.Y.Z" GitHub release for each
  published SDK version, with the exact tarball npm serves and its SHA-256.
  Until now only 0.1.0 had a GitHub release; 0.1.1 to 0.1.3 were published to
  npm and tagged, but not released on GitHub.
- A redesigned dashboard: light and dark themes in the AgentLoop brand colours
  (`.streamlit/config.toml`, copied into the container image), the project
  logo, sidebar navigation with icons, page headers with a one-line
  description, metric cards, readable table columns, Overview charts of runtime
  over time and runs by agent, an event waterfall for each trace, severity and
  readiness badges in the Optimization Queue, aligned cards on the Ingest and
  API Keys pages, and a centred sign-in screen for shared dashboards.
- A reusable `application-performance-comment.yml` workflow posts the
  comparison report on the pull request and updates the same comment on later
  pushes. Callers opt in with a separate job that alone receives
  `pull-requests: write`; forked and Dependabot pull requests are skipped. This
  repository's smoke workflow uses it on every pull request.
- `scripts/benchmark_scale.py` fills a fresh store and times every store query,
  API route, upload and dashboard page. CI runs it with 2,000 traces against
  SQLite and Postgres and fails on errors, operations over 15 seconds, or API
  responses over 5 MB.
- `scripts/load_test.py` runs a real multi-worker server under concurrent
  uploads, reads and a retention purge, and fails on any failed request, lost
  upload or failed purge. CI runs it against SQLite and Postgres.

### Changed

- Documentation fixes from a full pass over every page: the home page is one
  centred column instead of running against the left edge, the search field
  no longer shows the query twice, code copy buttons are centred on the first
  line, the mobile menu drops its divider lines, and the not-found page has a
  title, an explanation and links to the usual starting points.
- The documentation site and the dashboard use the exact colours of the
  AgentLoop logo: violet `#7038c9` / `#c7a1ff` for accents and links, coral
  `#d96559` / `#ff9c8f` for the active tab and second chart series, and the
  logo's ink `#30263d` / `#f5efff` for text. A test pins them to the logo files.
- The documentation site shows previous and next pages under each page's
  content: a tinted tray with "Previous" on the left and a white panel holding
  the next page's title, a one-line summary and "Next". Code blocks have an
  always-visible copy button, and the home page's workflow diagram is smaller.
- The dashboard's Optimization Queue reuses its queue for 30 seconds instead of
  rebuilding it on every click, and rebuilds it after changes made from the
  dashboard or with the new Refresh button. Re-sorting the queue at 2,000
  traces went from 1.5 s to 0.6 s.
- SQLite stores now use WAL mode, so reads no longer wait for each upload's
  commit. Under four API workers with concurrent uploads and reads, about 80%
  more reads completed in the same time. Store connections are now closed
  after each operation instead of when garbage collected, and a trace's report
  and diagnosis are built before the write transaction opens.
- Optimization queue groups list only their 25 newest members in full
  (`ranking.members`, `ranking.estimate_provenance`), with new
  `ranking.member_count` and `ranking.members_truncated` fields. Savings, impact
  and readiness still use every member. At 2,000 traces the queue response fell
  from 13 MB to 476 KB.
- The dashboard Overview and trace pickers show the newest 200 runs, with an
  "older run ID" box for the rest, and the Optimization Queue page no longer
  loads every finding.
- Trace uploads through the API are about 4.7 times faster (82 ms to 17 ms each
  locally). The API reuses one store per configuration and checks migrations
  once rather than on every call, a trace's report is built once per save, and
  an API key that has passed scrypt verification is not re-hashed on later
  requests while its stored hash exists, so revoking a key still takes effect
  immediately.

## [0.2.9] - 2026-11-24

### Fixed

- The dashboard in the published container image failed on every page with
  `PermissionError: 'runs'`: it created its demo-trace directory in the
  read-only `/app` working directory. It now uses
  `AGENTLOOP_DASHBOARD_RUNS_DIR` (set to `/data/runs` in the image) and falls
  back to a temporary directory when `./runs` cannot be created. CI renders
  every dashboard page inside the deployment container, since Streamlit's
  health endpoint stays healthy when the app script fails.

### Added

- The TypeScript SDK client covers the newer API routes: `listTraces({ label })`,
  `deleteTrace`, `listCiRuns`, `compareCiRun`, and with the admin key
  `listApiKeys`, `revokeApiKey` and `listAuditEvents`. The SDK's interop check
  exercises them against a real API server. They ship in the next npm release.
- Kubernetes manifests in `deploy/kubernetes/` for `kubectl apply -k`: the API
  (two replicas), the dashboard with project sign-in, a daily retention CronJob
  and an evaluation Postgres, with settings and secrets generated from local
  `config.env` and `secrets.env` files and an example HTTPS Ingress. Containers
  run as a non-root user with a read-only root filesystem and no capabilities.
  A NetworkPolicy lets only AgentLoop's pods reach Postgres. CI deploys them to
  a kind cluster and checks the API, every dashboard page, the hardening, the
  retention job and that other pods cannot reach Postgres. See
  `docs/KUBERNETES.md`.
- CI runs can be compared in one step. A dashboard **CI Runs** page groups
  uploaded traces by their `workflow_run` label and compares a run's newest
  baseline and candidate with the Replay Proof gates and PR comment.
  `GET /v1/ci-runs`, `GET /v1/ci-runs/{workflow_run}/comparison`,
  `AgentLoopClient.list_ci_runs` and `compare_ci_run` do the same with a
  project key; runs missing either trace return a clear 404.
- The API sends `Cache-Control: no-store`, `X-Content-Type-Options: nosniff`
  and `Referrer-Policy: no-referrer` on every response, including 413 and CORS
  preflight responses, without a proxy. `AGENTLOOP_API_DOCS=false` stops serving
  `/docs`, `/redoc` and `/openapi.json`; the cloud stack sets it, CI checks both,
  and `production-check` warns while the docs are public.

## [0.2.8] - 2026-11-23

### Changed

- `agentloop production-check` checks shared-server settings: non-HTTPS CORS
  origins fail, an invalid request-size limit or retention period fails, and a
  disabled request limit, missing retention, dashboards without project sign-in
  and a shared `AGENTLOOP_API_KEY` warn. CI runs it inside the cloud stack.
  `doctor` and `production-check` now state the actual minimum, Python 3.11.
- The API refuses request bodies larger than `AGENTLOOP_MAX_REQUEST_BYTES`
  (default 16 MiB, `0` disables the limit) with `413`, before reading them into
  memory. Bodies without a declared length are counted as they arrive. Earlier
  versions accepted any size unless a proxy limited it. The cloud stack passes
  the setting through so it can be raised together with the proxy limit.

### Added

- An audit log of access and deletion actions. Migration 6 adds an
  `audit_events` table recording API keys created and revoked, traces deleted
  and retention purges, with the project, target, counts and acting identity
  (admin API, project key prefix, CLI, dashboard or retention schedule), written
  in the same transaction as the action. Admins read it with
  `GET /v1/audit-events`, `AgentLoopClient.list_audit_events`,
  `agentloop audit-log` or `agentloop remote-audit-log`. Key values are never
  recorded. The dashboard's Audit Log page shows the current project's events,
  including to signed-in project users.
- Trace labels are visible and searchable. Paginated trace listings include
  each trace's `metadata.labels`, and `GET /v1/traces?label=KEY=VALUE`,
  `AgentLoopClient.list_traces(label=...)`, `agentloop list-stored-traces --label`
  and a dashboard Traces filter return only traces with that label, in SQLite
  and Postgres.
- CI can send traces to an AgentLoop server. `agentloop upload` accepts
  several `--path` values and directories, validates every file before sending,
  and adds `--label KEY=VALUE` pairs under `metadata.labels`. The reusable
  `application-performance.yml` workflow takes an optional `agentloop_api_url`
  input and `agentloop_api_key` secret, and uploads the compared baseline and
  candidate traces labelled with the repository, commit, ref and workflow run.
- The container image is published for `linux/arm64` as well as `linux/amd64`
  under the same tag, so ARM cloud servers can run AgentLoop. Each architecture
  is built natively, checked, and combined into one multi-architecture tag; CI
  builds the ARM64 image and runs the API and dashboard from it.

## [0.2.7] - 2026-11-20

### Added

- Stored traces can be deleted, and a retention period enforced. Deleting a
  trace also removes its findings, usage records and interventions that compare
  it. Use `DELETE /v1/traces/{run_id}` with a project key (own project only),
  `AgentLoopClient.delete_trace`, `agentloop delete-trace` /
  `remote-delete-trace`, or the dashboard's confirmed Delete control.
  `agentloop purge-traces --older-than-days N` (or `AGENTLOOP_RETENTION_DAYS`)
  removes older traces, and the cloud stack's new `retention` service runs it
  daily.
- Project API keys can be listed and revoked. Admin routes
  `GET /v1/api-keys?project_id=` and `DELETE /v1/api-keys/{prefix}?project_id=`,
  `AgentLoopClient.list_api_keys` / `revoke_api_key`, and the CLI commands
  `list-api-keys`, `revoke-api-key`, `remote-list-api-keys` and
  `remote-revoke-api-key` show prefixes and usage times, never key values. A
  revoked key is rejected immediately, and project-mode dashboard sessions
  re-check their key every minute. Shared dashboards no longer offer the demo
  generators that write files on the host.
- Shared dashboards can sign users in by project. With
  `AGENTLOOP_DASHBOARD_REQUIRE_KEY=true`, the dashboard asks for a project API
  key, verifies it like the HTTP API, and shows only that project; the project
  field, API-key creation and the host-file patch plan are unavailable, and
  repeated failed sign-ins wait a minute. The cloud deployment stack enables it.
- Cloud deployment. Releases publish a container image to
  `ghcr.io/dipeshbabu/agentloop` (version and `latest` tags), built from the
  validated tag and checked to report the release version as a non-root user.
  `deploy/` adds a production Compose stack for one Linux server: Postgres, the
  API, the dashboard behind a login, and Caddy with automatic HTTPS, publishing
  only ports 80 and 443. CI runs the stack over HTTPS and checks API key use,
  HTTPS redirects, the upload limit, the dashboard login and unpublished
  internal ports. `docs/CLOUD_DEPLOY.md` covers single-server and managed
  platform deployments.
- `agentloop improve init --language node` generates a Node.js adapter
  (`agentloop_runner.mjs`) for the guided workflow. It imports an agent from a
  relative `.mjs`, `.js` or `.cjs` module, calls it as `answer(input, trace)`
  with a TypeScript SDK trace, and writes a failed trace when the agent throws.
  It says how to install the npm package when it is missing and names the cause
  when the agent returns before a traced call finishes. Without `--agent` it
  creates an offline example and a `package.json`. CI runs the complete guided
  workflow against the packed SDK on Node.js 22 and 24.
- Evidence-strength notes cover the cost objective. `improve start` and
  `improve compare` flag a noisy baseline when estimated cost of the same task
  varies between repetitions by at least 10% and more than the required
  improvement, and report baseline attempts whose cost cannot be measured
  because of unknown pricing or estimated token counts.

### Documentation

- The README has an Install section covering the PyPI package, the npm
  TypeScript SDK and standalone executables, an npm badge, and a JavaScript
  tracing example verified against the published npm package. The
  installation guide documents `npm install agentloop-profiler` instead of
  saying npm publication is pending.
- The README integrations table lists the TypeScript SDK and the Codex and
  Claude Code runners. The API, upgrade and installation guides cover the
  npm package's client, upgrades and version check.
- The TypeScript SDK README says how to install the `agentloop` CLI that
  analyzes its traces.

## [0.2.6] - 2026-11-19

### Added

- The Codex and Claude Code runners ship in the package as
  `python -m agentloop.runners.codex` and
  `python -m agentloop.runners.claude_code`, so they work from a `pip` install
  without a repository checkout. `examples/codex_exec_runner.py` and
  `examples/claude_code_runner.py` forward to them. The installed-wheel smoke
  check starts both runners.

### Documentation

- The README points to the Codex and Claude Code runners, and its standalone
  executable download examples use 0.2.6.
- npm release instructions require allowing direct `npm publish` for the
  trusted publisher and explain the `E404` that npm returns when no trusted
  publisher matches the workflow run.

## [0.2.5] - 2026-11-18

### Added

- `examples/claude_code_runner.py` runs Claude Code (`claude -p --output-format
  stream-json`) on guided tasks with only read-only tools pre-approved. It
  records one model span per API response with per-request usage including
  cache tokens, and one tool span per tool use. `docs/CLAUDE_CODE.md` explains
  the mapping and a one-command comparison.
- `agentloop improve compare` runs a whole guided comparison in one command.
  It captures the baseline with the unchanged runner (`--before-arg`), freezes
  the session, captures the changed runner alternating with the unchanged one
  as an interleaved control, and writes the verdict. It checks inputs before
  any runner executes, stops if no baseline attempt completes, and defaults to
  the aggregate decision. `improvement.compare()` exposes the same workflow.
- `improve start` and `improve compare` warn when a plan is too weak to
  separate a change from noise: fewer than five pairs, one repetition per task,
  or baseline latency that varies between repetitions by at least 10% and more
  than the required improvement. Notes are recorded in the frozen session and
  listed under "Evidence strength" in `plan.md`; they do not change decisions.

## [0.2.4] - 2026-11-18

### Fixed

- Repeated-tool findings now ask developers to investigate when only the tool
  name repeats. Matching opaque input keys and declared read-only behavior can
  support testing request-local reuse ahead of concurrency. Plans and estimates
  identify which change the evidence supports.

### Added

- Guided comparisons show trace latency and runner wall time in the CLI, JSON,
  Markdown, and HTML. Per-attempt timing identifies the clock source. Paired
  summaries show medians and coverage for completed, correct attempts. The
  latency objective uses trace measurements.
- Guided comparisons can require a trusted local Python verifier selected by
  the developer. The frozen session binds the script and timeout, and both
  sides must pass the verifier and their built-in quality checks.
- `improve start --max-runner-regression-ms` freezes an optional per-pair limit
  on runner wall-time increases. A configured gate requires measured monotonic
  timings and works with interleaved controls and either decision mode.

## [0.2.3] - 2026-11-17

### Added

- `agentloop improve start --decision aggregate` judges speed or cost across
  all pairs: the median paired improvement must meet the frozen minimum and
  more pairs must improve than regress. Every pair must still complete and
  pass its quality and non-performance gates. Reports include the counts and
  a non-gating sign-test p-value. The default per-pair decision is unchanged.
- `improve start` compares repetitions of each task and reports a
  `repetition_detour` finding when an attempt took more model steps or tool
  calls than its typical repetition and used at least 25% more input tokens
  (runtime when tokens are unrecorded). Evidence lists the extra calls and
  intermediate model steps. Interleaved controls are diagnosed the same way.

### Fixed

- The CLI no longer crashes with `UnicodeEncodeError` when its output is piped
  or redirected on Windows and a task ID, trace name or other text falls
  outside the console code page. Redirected output is written as UTF-8.
- `improve finish` rejects an interleaved control captured before the session
  was frozen, matching the existing candidate check.
- In aggregate decisions, report headlines count pairs that passed correctness
  and completion checks instead of implying every pair passed overall.
- The Codex example runner records one model span per model round. A message
  followed by a tool call in the same round was counted as two model calls.
- `repetition_detour` compares completed attempts only, states observed and
  typical counts instead of fractional differences, and keeps diagnosis
  counts in step with the merged findings.
- The Codex runner closes a model round when a tool item arrives only on
  completion, and measures each round from its own start.
- `improve start` accepts `per-pair` as well as `per_pair` and names the CLI
  spelling in its error.
- `docs/CODEX.md` attributes the first run's token spikes to extra model
  steps. It previously attributed them to an instruction-file read, which cost
  nothing extra when it ran in the same step as the requested read.

## [0.2.2] - 2026-11-17

### Added

- `release-npm.yml` publishes the TypeScript SDK to npm from annotated
  `typescript-vX.Y.Z` tags on main, after Node.js 22/24 build and tests, using
  trusted publishing with provenance. The SDK installs with
  `npm install agentloop-profiler`.
- `agentloop improve capture --control-arg ...` captures an unchanged control
  runner alongside the candidate, alternating which runs first on each attempt.
  `improve finish` then measures the candidate against that control, keeping
  findings frozen from the original baseline, so cache warm-up and host drift
  affect both conditions.
- `examples/codex_exec_runner.py` runs OpenAI Codex CLI (`codex exec --json`)
  on guided tasks and converts its event stream into native traces, with a
  repository task set and a documented first run in `docs/CODEX.md`.

### Changed

- Development, CI, release workflows and the Docker image use uv 0.13.7.
  The supported uv range is now 0.11.8 through 0.13, which lets Dependabot
  propose Python dependency updates again.

## [0.2.1] - 2026-11-12

### Fixed

- Published README documentation and community links use absolute destinations
  that resolve from PyPI. Repository and installed-wheel checks reject relative
  file links in the package description.
- Installation guidance uses the supported `python -m pip show agentloop-profiler`
  command to inspect the installed version.
- README HTML images and responsive sources use absolute asset URLs for PyPI.
  The shared description check validates Markdown links and HTML destinations.

## [0.2.0] - 2026-11-12

### Added

- Reproducible guided repository, retrieval and tool-heavy pilot/held-out suite,
  with optional pinned local inference, real LangGraph execution, negative
  controls, native intervention/study artifacts and retained overhead controls.
- `improve init` generates a runnable offline example, independent task data,
  a sync/async Python adapter and a data-only project configuration.
- Guided plans show baseline quality, native finding rankings, estimate
  provenance, assumptions and missing evidence separately from measured results.
- Guided `improve capture`, `improve start`, and `improve finish` CLI workflow
  with fixed task inputs and quality checks, frozen baseline recommendations,
  content-hashed evidence, complete attempt inventories, native replay and
  intervention/study results, and readable Markdown/HTML comparisons.
- Reproducible Hermes repository-question workflow with pinned local CPU model
  inference and an incorrect-answer control evaluated through the guided CLI.
- Reproducible Hermes v0.22.7 runtime pilot and CI coverage for streamed requests,
  real file tools, retries, interruption, default privacy, and delegated child
  sessions, using an isolated profile and a deterministic local provider.
- Counterbalanced offline instrumentation controls retain recording, buffered
  JSON export and native analysis timings, with independent arithmetic checks,
  source provenance and failed/cancelled attempts.

### Changed

- Hermes observers accept `>=0.21.6,<0.24`. CI exercises pinned Hermes 0.22.7 and
  0.23.1 hosts with streaming, file tools, retries, cancellation, privacy and
  delegation. Evidence validation binds each run to one source pin.
  Published AgentLoop 0.1.1 retains its original Hermes 0.21.x compatibility range.

### Fixed

- Rejected guided comparisons also fail the linked intervention gates, including
  candidates with failed execution or no positive measured improvement.
- Guided CLI diagnostics identify failed tasks, missing traces and quality gates.
- Guided capture retains conventional child interrupt exits as cancelled attempts.
- Patch planning prunes generated build, dependency and environment directories,
  keeping recommendations scoped to application source.
- Installed-wheel validation exercises guided success and rejection paths outside
  the checkout. Local model studies run through an explicit manual CI input.
- Replay and CI comparisons reject incomplete, interrupted, or failed Hermes
  captures even when their shorter duration appears to improve performance.
- Schema-repair recommendations require a declared structured-output failure,
  preserving transport, rate-limit and unknown retries in the underlying metrics.
- TypeScript API requests bind fetch to its global receiver so native browser
  requests work. Installed-tarball checks exercise esbuild and Chromium,
  including concurrent spans, cancellation, privacy and redirect rejection.

## [0.1.1] - 2026-11-05

### Added

- TypeScript SDK for native model/tool/retry tracing and the API v1 routes, with
  explicit concurrent contexts, qualified usage, private credential scopes,
  cancellation, bounded responses, and Node/Python interoperability checks.
  The SDK is available from source; npm publication remains pending.
- Hermes 0.21.6 observer integration and a standalone directory-plugin exporter,
  with native turn traces, normalized request usage, retry and tool evidence,
  explicit incomplete capture, profile isolation, and opt-in output text.

### Changed

- Source builds require Python 3.11 or newer so all supported installations can
  use patched Pillow and filelock releases. Published 0.1.0 predates this change.

### Fixed

- Python 3.15 container installs use compatible binary dependencies and receive
  full CI coverage with released interpreters alongside the existing Python matrix.
- Updated Pillow, certifi, filelock, virtualenv, and setuptools to patched
  releases, with resolver floors to prevent vulnerable downgrades.
- Published optional-extra requirements and source dependency groups enforce
  security floors even when an installer does not read uv-specific constraints.
- Failed retry spans retain their error status, and exception formatting cannot
  replace the business failure when an exception's string conversion raises.
- Python API requests reject redirects, bound response reads, preserve credential
  scopes, and avoid exposing keys or error response bodies in diagnostics.
- TypeScript metadata copying validates and copies each value once, ignoring
  custom serializers and rejecting inherited values in sparse arrays.
- Package discovery prunes generated runs, SDK dependencies, tests, and build
  output before traversing their directory trees.
- Repository link checks exclude generated run artifacts, package smoke
  environments and JavaScript dependencies while retaining source documentation.
- CLI analysis, reports and study summaries reject destinations that alias source
  evidence or each other before writing, including symlinks and hard links.
- CI step-summary destinations are checked alongside reports so appending a
  summary cannot corrupt a trace, fixture or report.
- Release preparation restores the original version, changelog and lockfile bytes
  after a failed update or interrupted lock generation, so preparation can retry.
- Locked urllib3 and virtualenv dependencies now use patched versions for seven
  security advisories, with resolver constraints preventing vulnerable downgrades.

### Documentation

- Reorganized the README around installation, tracing, reports and quality gates,
  with executable examples and corrected availability notes for version 0.1.0.

## [0.1.0] - 2026-10-11

### Added

- Local tracing of model, tool and workflow operations, with dependency-free
  framework adapters, OpenTelemetry conversion and qualified usage provenance.
- Execution graphs, canonical findings, optimization estimates, local HTML and
  Markdown reports, sampling and incremental large-trace aggregation.
- Quality fixtures, replay gates, paired studies, intervention records, task-level
  uncertainty and reproducible offline optimization experiments.
- Optional dashboard, HTTP API, project-scoped authentication, SQLite/Postgres
  persistence, migrations, readiness checks and deployment scaffolding.
- Explicit wrapped-call harness controls, admission budgets, loop guards,
  completion checks, recorded decisions and optional pinned LangGraph adapters.
- Read-only Harbor ATIF/job/verifier and Omnigent telemetry imports, bounded OTLP
  JSONL, immutable source receipts, complete negative inventories and qualified
  session, policy, capability and coordination reports.
- Executable offline capability probes, external-quality cohort comparisons,
  synthetic examples and measured interoperability scalability results.
- Classified/routed/extracted AI workflow examples, frozen research evidence and
  calibrated finding evaluation with explicit source and measurement limits.
- Validated Python distributions and standalone CLI artifacts for Linux, Windows,
  macOS Intel and Apple silicon, with checksums and dependency notices.

### Fixed

- Interrupted artifact writes remove their new partial files so complete exports
  can retry. Existing and competing writers' artifacts stay unchanged.
- Harbor study writers validate every generated condition directory before
  exporting, including existing/dangling symlinks and junctions.

### Release process

- Release preparation validates the source and opens a reviewable version/changelog
  PR. Merging preparation does not automatically tag or publish a release.
- Explicit version tags validate the exact source commit before publishing the
  validated artifact bytes to GitHub and PyPI through trusted publishing.
- Optional live-provider validation, Harbor post-job plugins, active approval
  resolution and research trajectory export remain outside this release.

[Unreleased]: https://github.com/dipeshbabu/agentloop/compare/v0.3.2...HEAD
[0.3.2]: https://github.com/dipeshbabu/agentloop/compare/v0.3.1...v0.3.2
[0.3.1]: https://github.com/dipeshbabu/agentloop/compare/v0.3.0...v0.3.1
[0.3.0]: https://github.com/dipeshbabu/agentloop/compare/v0.2.10...v0.3.0
[0.2.10]: https://github.com/dipeshbabu/agentloop/compare/v0.2.9...v0.2.10
[0.2.9]: https://github.com/dipeshbabu/agentloop/compare/v0.2.8...v0.2.9
[0.2.8]: https://github.com/dipeshbabu/agentloop/compare/v0.2.7...v0.2.8
[0.2.7]: https://github.com/dipeshbabu/agentloop/compare/v0.2.6...v0.2.7
[0.2.6]: https://github.com/dipeshbabu/agentloop/compare/v0.2.5...v0.2.6
[0.2.5]: https://github.com/dipeshbabu/agentloop/compare/v0.2.4...v0.2.5
[0.2.4]: https://github.com/dipeshbabu/agentloop/compare/v0.2.3...v0.2.4
[0.2.3]: https://github.com/dipeshbabu/agentloop/compare/v0.2.2...v0.2.3
[0.2.2]: https://github.com/dipeshbabu/agentloop/compare/v0.2.1...v0.2.2
[0.2.1]: https://github.com/dipeshbabu/agentloop/compare/v0.2.0...v0.2.1
[0.2.0]: https://github.com/dipeshbabu/agentloop/compare/v0.1.1...v0.2.0
[0.1.1]: https://github.com/dipeshbabu/agentloop/compare/v0.1.0...v0.1.1
[0.1.0]: https://github.com/dipeshbabu/agentloop/releases/tag/v0.1.0
