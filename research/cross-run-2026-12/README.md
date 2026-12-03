# Cross-run evidence evaluation, December 2026

The evidence for the [cross-run evidence evaluation](../../docs/CROSS_RUN_EVIDENCE.md#evaluation)
([#443](https://github.com/dipeshbabu/agentloop/issues/443)).

| File | Contents |
| --- | --- |
| `protocol.json` | Frozen before any run: seed, task IDs per split, the 210 excluded tasks from the November and December benchmarks, role declarations, the step-to-role mapping, the thresholds, the label rule, and source, model and code SHA-256 |
| `features.json` | Each task's declared `size` feature |
| `evaluation/{extraction,math,coding}.json` | Every run: configuration, quality, runtime and trace path |
| `results.json` | What `run.py report` computed from the files above |
| `traces.zip` | The 96 discovery baseline traces both methods read |

Confirmation-task traces aren't included; the labels need only their quality
and runtime, which are in `evaluation/`. The dataset text (GSM8K, HumanEval,
SQuAD v2) isn't included either. `protocol.json` records each source file's
SHA-256, so `run.py freeze` rebuilds the same tasks. Traces record no model
inputs. They do keep each run's final output in `metadata.output`, and keyed
content digests that can't be reversed.

`results.json` records the SHA-256 of `agentloop/cross_run.py` at report time.
It differs from the one in `protocol.json`: after freezing, the drift window,
type annotations and span-name validation changed, before any result was
computed. The thresholds didn't change, and
`tests/test_cross_run_eval.py` checks that.
