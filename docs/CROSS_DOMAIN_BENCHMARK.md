# Cross-domain optimization benchmark

This study measures where a constrained optimization helps and where
verification rejects it. The protocol fixes the inputs, expected outputs,
development and selection cases, independent held-out groups, checks, minimum
gain, tail limit, and repetitions before executing the workloads.

| Workload | Independent check |
| --- | --- |
| Repository navigation | Expected source paths for classes in the AgentLoop repository |
| Research and retrieval | Expected document IDs for a frozen synthetic corpus |
| Local LangGraph tool workflow | Exact ordered results from the collector and auditor nodes |
| Non-agent classifier | Expected labels for a fixed local linear classifier |
| Stateful SQLite workflow | Matching confirmation, committed balance, approval order, and exactly one write |

The baseline repeats work as the fixture's original implementation does.
The static comparator applies a fixed rule. The handwritten comparator is
an alternate implementation authored with the fixtures. AgentLoop's bounded
search chooses between an explicit reuse candidate and a grouped-work
candidate using only development and selection cases. The holdout judges
the frozen choice. A no-change control repeats the baseline implementation.
A harmful control changes an output or commits a second write while leaving
the confirmation text intact.

All comparators use the same machine, inputs, runtime, scorers, and matched
case repetitions. The script rotates their execution order, retains failed
and unrun attempts, and bootstraps across task groups. Net observations
charge the measured development-search time against held-out gains.
Break-even uses the observed median gain. Process CPU and RSS are sampled at
process scope. Provider tokens and costs are unknown because the workloads
use local tools. No human participant effort is inferred from the setup
timer.

## Reproduce

```bash
uv run --isolated --frozen --with langgraph==1.2.11 python -m scripts.benchmark_cross_domain \
  --out runs/cross-domain/results.json --trace-directory runs/cross-domain/traces
```

The graph uses LangGraph's compiled Python graph runtime and local tools.
The command uses the dependency version pinned in the AgentLoop CI workflow.
When it is unavailable, the script retains the planned graph comparisons as
unrun. [LangGraph Graph API](https://docs.langchain.com/oss/python/langgraph/graph-api)

Use `--repo` to supply the repository snapshot for the navigation tasks.
The archived source digests correspond to the rollout PR's first commit.
[Repository source snapshot](https://github.com/dipeshbabu/agentloop/tree/a3553d533963ccee8843a6a7a87e3f349ef7ef0e)

The report stores the frozen inputs and source hashes, raw attempts, timing
and tail comparisons, recommendation errors, side-effect receipts, and
instrumentation overhead. The optional trace directory contains the native
traces and AgentLoop study manifests. Where the baseline raises a matching
finding, it also contains an intervention receipt for one observed trace pair.
The family-level acceptance in the report is based on all held-out pairs.

## Observed results

The final run used Windows 11, Python 3.13.12, and LangGraph 1.2.11.
Each nominated family had 12 held-out pairs across four task groups.
Times below reflect the measured sample on that host.

| Workload | Mean paired improvement | 95% interval | Net over the observed holdout after search | Estimated break-even runs |
| --- | ---: | ---: | ---: | ---: |
| Repository navigation | 76.68% | 69.46%–82.51% | −3,408 ms | 20 |
| Research and retrieval | 80.95% | 75.66%–85.72% | −6.29 ms | 13 |
| LangGraph tool workflow | 59.32% | 58.58%–60.34% | −123.95 ms | 22 |
| Non-agent classifier | 94.89% | 94.10%–95.42% | +36.81 ms | 7 |
| Stateful SQLite workflow | Abstained | Unknown | Unknown | Unknown |

The selected changes cleared the frozen gates in four families. Only the
classifier recovered the development-search time within the observed
holdout. That comparison excludes the shared fixture setup, which took
3.76 seconds. The first pilot nominated a stateful change that failed its
held-out gain gate. The final run abstained during selection and retained
its 12 unrun AgentLoop comparisons. All 12 stateful harmful controls returned
the expected confirmation while violating the committed effect checks.

Every harmful arm was rejected. No no-change comparison qualified as an
improvement, and the retrieval no-change comparison was indeterminate.
All four final nominations verified, and no additional family had a
verified comparator. The first pilot verified four of five nominations.
The small number of families limits precision and recall as estimates.
The report retains tail latencies, site-specific overhead, and the negative
and inconclusive results alongside the complete measurements.
[Raw attempts and receipt digests](evidence/cross-domain-windows-2026-12-15.json)

Human developer adoption and deployment evidence are tracked separately
under [#444](https://github.com/dipeshbabu/agentloop/issues/444).
