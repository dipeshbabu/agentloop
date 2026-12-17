# Profile the AgentLoop analysis pipeline

The opt-in self-profile benchmark exercises AgentLoop from a pinned local
checkout. It reuses the deterministic trace generator from
[`benchmark_graph.py`](../scripts/benchmark_graph.py), adds repeated tool names,
and checks the analysis against the normal `analyze` payload builder.

Run from the target checkout with a new output directory. Replace `COMMIT` with
the full hash of the checked-out commit.

```bash
uv run --frozen python -m scripts.benchmark_self_profile --source-revision COMMIT --sizes 32 128 512 --repetitions 4 --memory --out runs/self-profile
```

The command checks the source revision and verifies a clean runtime package
before starting. The benchmark loads frozen native trace bytes into the API,
constructs the execution IR, computes timing sensitivity, derives findings and
an optimization plan, and renders HTML. The instrumented arm writes a native
AgentLoop trace with these stages as spans. Memory samples run separately and
track peak Python allocations.

To time the analyzer on existing native captures, repeat `--trace` for two to
eight distinct JSON files. Each file can contain up to 2,048 events and occupy
up to 8 MiB. The driver copies the exact bytes and records their hashes before
running the comparison. Keep the output private if the traces contain
application data.

```bash
uv run --frozen python -m scripts.benchmark_self_profile --source-revision COMMIT --trace first.json --trace second.json --repetitions 8 --memory --out runs/self-profile-recorded
```

## The comparison

Each input has three comparison arms and one profiling arm.

| Arm | Behavior |
| --- | --- |
| Baseline | Build the trace report and let the diagnosis build its own report as the current analysis payload does. |
| No-op control | Repeat the baseline behavior under a separate condition. |
| Reuse proposal | Pass the first report through the existing `build_diagnosis(trace, report=report)` input. |
| Instrumented | Time the baseline again with a native trace around its analysis stages. |

Serial and fan-out traces at each selected size use fixed source bytes and
reversed arm order on alternating repetitions. The report reuse is performed
only by the benchmark driver. Applying it to the project would be a separate
one-line change to `agentloop/entrypoint.py` for normal review.

The held-out acceptance contract requires full analysis, IR, timing-result
and HTML equivalence, a complete trace/analysis, and a practical gain of at
least 5% supported by the paired interval. The no-op must also retain equivalent
output and remain unaccepted for the benchmark to mark the reuse proposal
verified. A fast run with a changed result fails the equivalence check.

## Read the artifacts

The versioned `agentloop.self_profile/v1` protocol records the revision,
runtime and driver hashes, input trace hashes, environment, arm order and
frozen acceptance contract. `proposal.diff` holds the reviewable source change.
`fixtures/` holds the exact trace inputs.
`references/` holds the expected hashes from the standard analyzer.
`attempts/` records timings, result hashes, check outcomes and native profile
traces, including failures up to interruption. `memory/` is available when
requested. `summary.json` contains the full paired decisions and the
instrumented-minus-baseline overhead distribution.

This covers a bounded source-checkout analysis path on one host. Recorded
traces exercise the analyzer and preserve the original workload's evidence
class. The revision mode below adds local SQLite and search bookkeeping
measurements. Full service overhead, process RSS, operating costs, and
application-owned workloads need their own measurements. The profiler samples
bracket the same work as the uninstrumented timing samples. Artifact writing
and memory instrumentation have separate scopes. An accepted proposal
establishes this fixture's timing and output equivalence. See the
[self-profiling issue](https://github.com/dipeshbabu/agentloop/issues/460).

## Compare two source revisions

For a real code change, run the benchmark from the trusted baseline checkout
and pass a second trusted checkout and its exact commit. Use a new output
directory. Both runtime packages must match their pins.

```bash
uv run --frozen python -m scripts.benchmark_self_profile \
  --source-revision BASELINE_COMMIT --candidate-checkout ../candidate \
  --candidate-revision CANDIDATE_COMMIT --sizes 32 128 --repetitions 4 \
  --memory --out runs/self-profile-revisions
```

One worker from the baseline runs each revision in an isolated Python
process. The driver pins both runtime trees and the worker, and captures
the baseline reference for every input before any candidate runs. The
revision trial profiles trace decoding, SQLite ingestion and retrieval,
execution IR, timing sensitivity, the actual analysis and HTML paths, and
a finite search bookkeeping probe with fixed evaluator responses.

Read stage timings and subprocess wall time separately. The instrumented
baseline records profiling overhead. Optional memory trials measure peak
Python allocations separately from latency trials. Acceptance requires
output equivalence, the storage and search contracts, a practical paired
gain, and a qualified no-op control. Failed attempts and the original
worker reports stay in the output directory. Use trusted local code for
both revisions. Host operating cost and external application performance
remain unknown.
