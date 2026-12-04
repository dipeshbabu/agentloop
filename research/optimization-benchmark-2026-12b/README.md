# Second fresh benchmark, December 2026

The evidence for the [second fresh benchmark](../../docs/OPTIMIZATION_BENCHMARK_2026_12B.md),
which reruns the [first December 2026 design](../optimization-benchmark-2026-12/README.md)
on new tasks with a budget the plan covers and token counts recorded.

| File | Contents |
| --- | --- |
| `protocol.json` | Frozen before any run: seed 445, task IDs per split, the 306 excluded earlier tasks, settings, ablations, mapping, pass declarations, acceptance contract, the 200-attempt budget, and source, model, server and code SHA-256. `second_run` lists what differs from the first run and the harness files' SHA-256. |
| `evaluation/{extraction,math,lookup,coding}.json` | Every run: tuning baselines, the heuristic's derivation, both session runs (plan id, review, report) and all held-out runs per configuration and repetition |
| `sessions/*-session/` | Each session's `report.json`, `search.json`, hash-chained `journal.jsonl` and candidates |
| `results.json` | What `run.py report` computed from the files above |
| `traces-evaluation-1.zip`, `traces-evaluation-2.zip` | The 432 traces from tuning baselines and held-out runs, split to keep each file small |
| `traces-sessions.zip` | The 252 session baseline and attempt traces |

The dataset text (GSM8K, HumanEval, SQuAD v2) isn't included: no task inputs and
no gold answers. `protocol.json` records each source file's SHA-256, so
`run.py freeze` rebuilds the same tasks. Traces record no model inputs. They do
keep each run's final output in `metadata.output`, token counts, and keyed
content digests that can't be reversed.

`tests/test_optimization_benchmark_v04_second.py` recomputes `results.json` from
these files and checks that the agents differ from the first run's only in
reporting token usage.
