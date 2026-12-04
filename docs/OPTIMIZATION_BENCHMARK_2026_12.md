# Optimization benchmark (December 2026)

Does the v0.4 workflow find and verify a useful optimization on workloads it
has never seen? This benchmark tests that on fresh tasks, with:

- independent dataset labels;
- repeated, shuffled runs;
- single-step ablations as ground truth;
- negative controls.

Every task was new. The [November 2026 benchmark](OPTIMIZATION_BENCHMARK.md)
informed the v0.4 ranking and the content rules, so its tasks can't serve as
fresh evidence for them. The evidence is in
[`research/optimization-benchmark-2026-12`](../research/optimization-benchmark-2026-12/README.md),
and the code is in
[`examples/optimization_benchmark_v04`](../examples/optimization_benchmark_v04/run.py).

## Short answer

> A [second fresh run](OPTIMIZATION_BENCHMARK_2026_12B.md) of this design, on new
> tasks with a budget that covers the plan and token counts recorded, verified two
> optimizations and exercised the harmful-change control. This page reports the
> first run as it happened.

- **No useful optimization was verified.** The unified workflow recommended
  nothing on any of the four workloads, so no one should read this as
  evidence that it speeds agents up.
- **Detection was right, the workflow fell short.** Three steps could be
  removed with no answer getting worse: the coding review, saving 51%; the
  math check, saving 26%; and the second retrieval round, saving 15%.
  AgentLoop flagged all three and proposed the right change for each.
  - **Coding and extraction:** the sessions ended `incomplete`. The frozen
    budget of 40 attempts was smaller than the 68 runs that the baseline and
    the held-out evaluation alone need. That was a configuration mistake, and
    `session plan` didn't warn about it. It now does.
  - **Math:** the session rejected the change. On one of its 4 tuning tasks
    the check had corrected a wrong answer, and the frozen contract allows no
    task to get worse. On the 16 held-out tasks, removing the check made no
    answer worse and two better.
- **The one simulation was badly wrong.** For running the lookup agent's
  paragraph checks concurrently, the schedule compiler simulated a 59% gain.
  Measured, it was 5% slower (interval 1% to 10% slower). The session saw no
  improvement and recommended nothing, which was correct.
- **Nothing harmful was recommended.** Neither workflow ever recommended a
  change that made an answer worse. The two simpler methods behaved
  differently:
  - **v0.3 heuristic:** changed nothing on three workloads, and on lookup
    applied the concurrency change that made it slower.
  - **Smaller model:** made answers worse on 3 to 4 tasks per workload.
- **Identical configurations were never accepted.** Running the baseline
  against itself, the acceptance contract never accepted it. Repeated runs of
  the same configuration still differed: the math agent's second repetition
  was 15% slower on average (interval 6% to 26%). A difference of that size
  says nothing on its own.

## What was compared

| Workload | Agent (new designs) | Independent labels | Tasks |
| --- | --- | --- | --- |
| Extraction | Retrieve, rephrase and retrieve again, answer, check the answer | SQuAD v2 dev (CC BY-SA 4.0), F1 | 4 tuning, 16 held-out |
| Math | Calculator tool loop, then a final check | GSM8K test (MIT), exact answer | 4 + 16 |
| Lookup | Asks the model whether each of six paragraphs helps, through `ToolScheduler`, then answers from the useful ones. A design no method was tuned on. | SQuAD v2 dev, F1 | 4 + 16 |
| Coding | Generate, self-test on the prompt's examples, repair up to twice, review | HumanEval hidden tests (MIT), run in an isolated child process | 4 + 16 |

No task overlaps the 130 the November benchmark used. Each agent reads its
settings from `agent.json`. They're instrumented the way a v0.4 host would:
- spans;
- [content capture](CONTENT_FINGERPRINTS.md#capture-from-declarations) on
  checks and retrievals;
- declared effects;
- [`ToolScheduler`](TOOL_SCHEDULING.md) for the lookup calls.

| Method | What it does |
| --- | --- |
| `none` | The baseline settings |
| `heuristic` | The v0.3 method: apply the change mapped to the most frequent top-ranked finding on the tuning traces |
| `manual` | Switch to the smaller model, the change commonly tried without a profiler |
| `v04` | `agentloop session plan` and `session run --approve` with the host's [stage](TRANSFORMATIONS.md#stage-passes) and [scheduling](TRANSFORMATIONS.md#scheduling-and-retry-passes) pass declarations. Its recommendation is applied only if `session review` reports `verified_improvement`. |

Each optional step was also switched off on its own, as an **ablation**. A
step is labelled removable when, on the held-out tasks:
- no answer gets worse without it;
- it saves time, with a bootstrap interval above zero.

These labels come from the independent scorers, not from AgentLoop.

**Frozen before any run:**
- the tasks and splits;
- the baseline settings;
- the ablations;
- the finding-to-change mapping;
- the pass declarations;
- the acceptance contract: no held-out task may get worse, a gain of at
  least 10%, 2 repetitions, at least 5 tasks;
- the budget: 40 attempts;
- the hashes of the models, server, sources and code
  ([`protocol.json`](../research/optimization-benchmark-2026-12/protocol.json)).

Every configuration ran each held-out task twice, in a shuffled order. The
models were Qwen3-4B-Instruct-2507 Q4_K_M (large, on the GPU, 4 parallel
slots) and Qwen2.5-1.5B-Instruct Q4_K_M (small). Both ran on llama.cpp b10964
with temperature 0 on a GTX 1650 with 4 GB. The two models didn't fit on the
GPU together, so **the small model ran on the CPU**. The `manual` method's
runtimes therefore aren't comparable, but its answers are.

## Held-out results

Paired with `none` on the same 16 tasks. Savings are the mean per-task
runtime saving, with a 95% bootstrap interval.

| Workload | Method | Mean quality | Tasks worse | Tasks better | Saving |
| --- | --- | --- | --- | --- | --- |
| Extraction | none | 0.708 | | | |
| | heuristic | 0.708 | 0 | 0 | same settings as `none` |
| | manual | 0.750 | 3 | 3 | not comparable (CPU) |
| | v04 | 0.708 | 0 | 0 | nothing recommended |
| Math | none | 0.438 | | | |
| | heuristic | 0.438 | 0 | 0 | same settings as `none` |
| | manual | 0.250 | 3 | 0 | not comparable (CPU) |
| | v04 | 0.438 | 0 | 0 | nothing recommended |
| Lookup | none | 0.738 | | | |
| | heuristic | 0.738 | 0 | 0 | −5.1% [−9.8, −1.2] |
| | manual | 0.500 | 4 | 0 | not comparable (CPU) |
| | v04 | 0.738 | 0 | 0 | nothing recommended |
| Coding | none | 0.750 | | | |
| | heuristic | 0.750 | 0 | 0 | same settings as `none` |
| | manual | 0.562 | 3 | 0 | not comparable (CPU) |
| | v04 | 0.750 | 0 | 0 | nothing recommended |

### Ablations: the independent labels

| Workload | Step switched off | Tasks worse | Tasks better | Saving | Label | Flagged on tuning traces |
| --- | --- | --- | --- | --- | --- | --- |
| Extraction | Final check | 2 | 1 | 40.3% [36.2, 44.9] | needed | 4 of 4 (`unchanged_output`) |
| Extraction | Second retrieval round | 0 | 0 | 15.3% [13.2, 17.7] | removable | 3 of 4 (`repeated_result`) |
| Math | Final check | 0 | 2 | 26.1% [22.3, 30.7] | removable | 2 of 4 (`unchanged_output`) |
| Lookup | Concurrency 1 → 4 | 0 | 0 | −5.1% [−9.8, −1.2] | no gain | 4 of 4 (`parallelize_tools`) |
| Coding | Review | 0 | 0 | 50.8% [50.1, 51.4] | removable | 4 of 4 (`unchanged_output`) |

**Detection:** 5 steps were flagged (a finding on at least half the tuning
traces), and 3 of them were removable. Precision was 0.6 and recall 1.0.
Detection isn't the decision, though. The extraction check returned most
drafts unchanged on the tuning tasks, yet made 2 held-out answers right.

## What the workflow did

| Workload | Bindings proposed | Tuning stage | Verdict | Attempts | Session time |
| --- | --- | --- | --- | --- | --- |
| Extraction | 2 of 2 | Chose "skip the second round" | `incomplete`: the attempt budget ran out | 40 | 123 s |
| Math | 1 of 1; `batch_model_calls` had no pass | Rejected "skip the check": one tuning task got worse | `no_improvement` | 8 | 47 s |
| Lookup | 1 of 3; 2 passes without settings abstained | No gain | `no_improvement` | 8 | 112 s |
| Coding | 1 of 4; 3 passes without settings abstained | Chose "skip the review" | `incomplete`: the attempt budget ran out | 40 | 694 s |

Nothing was verified, so there is no break-even point to report.

**Estimates against measurements.** Each candidate's estimate is the duration
of the calls it would remove in one baseline trace:

| Candidate | Estimate | Measured saving per run | Ratio |
| --- | --- | --- | --- |
| Extraction: skip second round (2 calls) | 1,236 ms | 377 ms | 3.3× too high |
| Extraction: skip check | 932 ms | 995 ms | 0.94 |
| Math: skip check | 743 ms | 844 ms | 0.88 |
| Coding: skip review | 8,570 ms | 7,035 ms | 1.22 |
| Lookup: concurrency 4 (simulated) | 59% faster | 5% slower | wrong direction |

The second-round estimate counts the rephrase call. That call is short, but
its span covers the whole round.

The lookup simulation assumes each call takes as long concurrently as it did
alone. On this GPU, four parallel slots made each call slower, by more than
the overlap saved.

## Negative controls

- **Identical configuration.** Each workload's baseline was run twice and
  judged with the same contract, repetition 0 against repetition 1. The
  contract never accepted it:
  - extraction and coding: rejected;
  - math: rejected (the second run was 15% slower, interval 6% to 26%);
  - lookup: indeterminate (the second run was 10% faster, interval 4% to
    15%).

  Quality was identical every time. Runtime drift between repetitions
  reached 25% to 55% on single tasks.
- **Harmful candidate.** A session was given a `config.json_set` request
  that switches the extraction agent to the small model. That pass applies
  only to "route to a smaller model" findings, and none appeared on these
  tuning traces. The session therefore reported `no_candidates` and never
  measured the harmful change. **This control wasn't exercised.** The
  `manual` method shows the same change making answers worse on 3 tasks.

## Costs

All inference was local, so every cost is unknown, not zero. No paid provider
was called.

## Limits

- Four small agents, 16 held-out tasks each, one machine, two repetitions.
  The same author wrote the agents, the pass declarations and AgentLoop. The
  labels are independent; the designs are not.
- The frozen attempt budget was too small for two sessions. Their verdicts
  measure that mistake, not whether the workflow would have verified the
  changes it chose. Rerunning them with a larger budget on these held-out
  tasks would be a post-hoc claim, so it wasn't done.
- The small model ran on the CPU. `protocol.json` records the server flags
  but not the GPU layer counts.
- Timing at this scale is noisy, and repeated runs drift (see the controls).
- HumanEval's hidden tests run generated code in a child process with a time
  limit. That isn't a security sandbox.

## Reproduce

Download the three public sources and check their SHA-256 against
`protocol.json`. Start the large model on 127.0.0.1:8766 with `--parallel 4
--ctx-size 8192`, and the small one on 127.0.0.1:8767. Then run:

```bash
python -m examples.optimization_benchmark_v04.run freeze --sources SRC --out OUT --large-model LARGE.gguf --small-model SMALL.gguf --server llama-server
python -m examples.optimization_benchmark_v04.run evaluate --out OUT
python -m examples.optimization_benchmark_v04.run report --out OUT
```
