# Optimization benchmark, December 2026

The evidence for the [December 2026 optimization benchmark](../../docs/OPTIMIZATION_BENCHMARK_2026_12.md)
([#442](https://github.com/dipeshbabu/agentloop/issues/442)).

| File | Contents |
| --- | --- |
| `protocol.json` | Frozen before any run: seed, task IDs per split, the 130 excluded November tasks, settings, ablations, mapping, pass declarations, acceptance contract, budget, and source, model, server and code SHA-256 |
| `evaluation/{extraction,math,lookup,coding}.json` | Every run: tuning baselines, the heuristic's derivation, both session runs (plan id, review, report) and all held-out runs per configuration and repetition |
| `sessions/*-session/` | Each session's `report.json`, `search.json`, hash-chained `journal.jsonl` and candidates |
| `results.json` | What `run.py report` computed from the files above |
| `traces-evaluation.zip` | The 432 traces from tuning baselines and held-out runs |
| `traces-sessions.zip` | The 112 session baseline and attempt traces |

The dataset text (GSM8K, HumanEval, SQuAD v2) isn't included: no task inputs,
no gold answers. `protocol.json` records each source file's SHA-256, so
`run.py freeze` rebuilds the same tasks. Traces record no model inputs. They
do keep each run's final output, such as a short answer or generated code,
in `metadata.output`, and keyed content digests that can't be reversed.

`tests/test_optimization_benchmark_v04.py` checks the analysis on synthetic
evidence. With the sources available, it also checks that no task reuses the
November benchmark.
