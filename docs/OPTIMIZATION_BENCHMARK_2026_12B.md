# Second fresh benchmark (December 2026)

The [first December 2026 benchmark](OPTIMIZATION_BENCHMARK_2026_12.md) left two
of the v0.4 roadmap's questions open:

- **Its sessions ran out of budget.** The frozen 40-attempt budget was below the
  68 runs the baseline and held-out evaluation need, so two sessions ended
  `incomplete` before they could verify the change they had chosen.
- **Its harmful-change control never ran.** The agents' model wrapper recorded no
  token counts, so the finding that control binds to never appeared.

This second run asks the same question on **new tasks**, with the same agents,
methods, ablations, pass declarations, acceptance contract and harness code. The
evidence is in
[`research/optimization-benchmark-2026-12b`](../research/optimization-benchmark-2026-12b/README.md),
and the code is in
[`examples/optimization_benchmark_v04_second`](../examples/optimization_benchmark_v04_second/run.py).

## Short answer

- **Two optimizations were verified on fresh tasks.** On 16 held-out tasks, each
  run twice in a shuffled order:
  - **Coding:** skipping the review step was 43.1% faster (interval 34.7% to
    49.9%), and no answer got worse.
  - **Extraction:** skipping the second retrieval round was 30.3% faster
    (interval 19.6% to 39.5%), and no answer got worse.

  In both cases `session review` reported `verified_improvement`, and the
  benchmark's own comparison with the unchanged agent confirmed it.
- **Changes that didn't help weren't recommended.**
  - **Lookup:** the session rejected running the paragraph checks concurrently.
    Measured, that change was 25% slower. The v0.3 heuristic applied it anyway.
  - **Math:** the session found no improvement. Removing the check showed no
    measurable gain.
- **The harmful control ran and was refused.** The session proposed switching
  the extraction agent to the small model, measured it, and didn't recommend
  it. Switching to the small model made 4 to 7 answers worse per workload.
- **Identical configurations were never accepted,** although repeated runs of
  the same configuration drifted by up to 47% on average (math).
- **The concurrency simulation was wrong again.** It predicted a 62% gain for
  lookup, against a measured 12% to 40% loss.

These are four small agents on one machine, with local models. Read the results
as evidence that the workflow can find, verify and refuse changes, not as an
expected speed-up for other agents.

## What changed from the first run

Three things changed, all frozen before any run:

| | First run | Second run |
| --- | --- | --- |
| Tasks | 80, seed 442 | 80 new ones, seed 445. None of the 306 tasks used by the November and December benchmarks or the cross-run evaluation. |
| Attempt budget | 40, below the 68 the plan needs | 200 |
| Token counts | Not recorded (`unavailable`) | Reported with [`record_model_usage`](PRICING.md#replay-gates-and-unevaluable-cost) |

The agents are otherwise byte-identical to the first run's, a test checks that,
and so is the harness code: this run only sets December's harness to the new
seed, budget, exclusions and model wrapper. The first run's held-out tasks are
spent; running sessions on them again would be a claim made after seeing the
results.

The first attempt to start the evaluation stopped when its first tuning run hung
past the 900-second limit, before any result was recorded. The rerun with the
same frozen protocol completed every run.

## Held-out results

Paired with `none` on the same 16 tasks: mean quality, tasks whose answer got
worse or better, and the mean per-task runtime saving with a 95% bootstrap
interval.

| Workload | Method | Quality | Worse | Better | Saving |
| --- | --- | --- | --- | --- | --- |
| Extraction | none | 0.647 | | | |
| | heuristic | 0.647 | 0 | 0 | same settings as `none` |
| | manual | 0.576 | 7 | 4 | not comparable (CPU) |
| | v04 | 0.647 | 0 | 0 | **30.3% [19.6, 39.5]** |
| Math | none | 0.688 | | | |
| | heuristic | 0.688 | 0 | 0 | same settings as `none` |
| | manual | 0.500 | 4 | 1 | not comparable (CPU) |
| | v04 | 0.688 | 0 | 0 | nothing recommended |
| Lookup | none | 0.675 | | | |
| | heuristic | 0.675 | 0 | 0 | −25.4% [−36.6, −15.3] |
| | manual | 0.495 | 5 | 2 | not comparable (CPU) |
| | v04 | 0.675 | 0 | 0 | nothing recommended |
| Coding | none | 1.000 | | | |
| | heuristic | 1.000 | 0 | 0 | same settings as `none` |
| | manual | 0.688 | 5 | 0 | not comparable (CPU) |
| | v04 | 1.000 | 0 | 0 | **43.1% [34.7, 49.9]** |

The small model ran on the CPU, as in the first run, so the `manual` method's
runtimes aren't comparable, but its answers are.

### Ablations: the independent labels

| Workload | Step switched off | Worse | Saving | Label | Flagged on tuning traces |
| --- | --- | --- | --- | --- | --- |
| Extraction | Final check | 1 | 16.7% [2.5, 29.3] | needed | 3 of 4 |
| Extraction | Second retrieval round | 0 | 30.3% [19.6, 39.5] | removable | 2 of 4 |
| Math | Final check | 0 | −9.3% [−49.1, 24.6] | no measured gain | 3 of 4 |
| Lookup | Concurrency 1 → 4 | 0 | −25.4% [−36.6, −15.3] | no measured gain | 4 of 4 |
| Coding | Review | 0 | 43.1% [34.7, 49.9] | removable | 4 of 4 |

Detection flagged all five steps and two were removable: precision 0.4,
recall 1.0. Detection only proposes. The sessions picked the right step where
there was one, and found nothing to recommend elsewhere.

## What the workflow did

| Workload | Candidates | Verdict | Attempts | Session time |
| --- | --- | --- | --- | --- |
| Extraction | Skip the second round; skip the check | `recommend_for_review`: skip the second round | 76 | 10 min |
| Math | Skip the check | `no_improvement`: rejected on the tuning tasks | 8 | 2 min |
| Lookup | Concurrency 4 | `rejected`: interval −39.7% to −11.9%, below the required 10% | 72 | 22 min |
| Coding | Skip the review | `recommend_for_review` | 72 | 60 min |

In extraction, the session chose skipping the second round over skipping the
check, which the ablation then showed was needed. Every session stayed within
the budget. Bindings to passes the config didn't declare abstained, as before.

**Break-even.** Counting the whole session's time, the measured saving pays it
back after about 377 extraction runs and 175 coding runs on this machine.

**Estimates against measurements.** A candidate's estimate is the duration of
the calls it removes in one baseline run. Against the median baseline runtime
times the measured saving:

| Candidate | Estimate | Measured, about | Ratio |
| --- | --- | --- | --- |
| Extraction: skip second round | 1,658 ms | 1,640 ms | 1.0 |
| Coding: skip review | 23,909 ms | 20,620 ms | 1.16 |
| Lookup: concurrency 4 (simulated) | 62% faster | 12% to 40% slower | wrong direction |

The simulation assumes each call takes as long concurrently as alone. On this
GPU, four parallel slots slow each call by more than the overlap saves, as in
the first run.

## Negative controls

- **Harmful candidate.** With token counts recorded, the smaller-model finding
  appeared on the extraction tuning traces. The control session bound it to its
  `config.json_set` request, which switches the agent to the small model. It
  measured the candidate on the tuning tasks, found no improvement without a
  quality regression, and recommended nothing. **This control was exercised.**
- **Identical configuration.** Each workload's baseline, repetition 0 against
  repetition 1 under the same contract, was never accepted:
  - extraction, coding and lookup: indeterminate;
  - math: rejected.

  Quality was identical every time, but runtime drifted a lot. Math's second
  repetition averaged 47% slower (interval 15% to 81%), and single tasks
  differed by up to 200%. That's why one repetition's difference says nothing
  alone, and why the contract requires an interval above a practical threshold.

## Costs

All inference was local, so every cost is unknown, not zero. No paid provider
was called.

## Limits

- Four small agents, 16 held-out tasks each, two repetitions, one machine. The
  same author wrote the agents, the pass declarations and AgentLoop.
- The sessions judge their candidates on the same 16 held-out tasks the
  benchmark then compares the methods on, as in the first run. The benchmark's
  comparison uses its own fresh, shuffled runs of those tasks, but not new task
  inputs.
- Each recommendation is about this agent's own optional step. Whether a review
  or a second retrieval round helps another agent has to be measured on that
  agent.
- Timing drifts a lot between repetitions on this machine (see the controls).
- The small model ran on the CPU.
- HumanEval's hidden tests run in a child process with a time limit, which isn't
  a security sandbox.

## Reproduce

As for the [first run](OPTIMIZATION_BENCHMARK_2026_12.md#reproduce), with this
run's module:

```bash
python -m examples.optimization_benchmark_v04_second.run freeze --sources SRC --out OUT --large-model LARGE.gguf --small-model SMALL.gguf --server llama-server
python -m examples.optimization_benchmark_v04_second.run evaluate --out OUT
python -m examples.optimization_benchmark_v04_second.run report --out OUT
```
