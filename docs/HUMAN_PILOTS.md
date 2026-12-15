# Independent developer pilots

Does a developer who didn't build AgentLoop get from installation to a
verified, or rejected, change on their own application? Only consenting
developers can show that. This page is the protocol for running those pilots
and recording them so they can't be confused with anything else.

**Status:** no independent developer has taken part yet. The published cohort
contains a pilot run by the AI coding agent that built AgentLoop
([November 2026](OPTIMIZATION_BENCHMARK.md#first-use-pilot)). It shows the
workflow works, not that others can adopt it. The goal of at least one
externally owned application completing the workflow is **open**. See
[`research/human-pilots`](../research/human-pilots/README.md) for the current
records.

## Who takes part

- **Proposed initial cohort:** 3 to 5 developers. Nobody has been recruited
  yet; this is a target, not a claim.
- **Independent:** not a maintainer or contributor, and not an AI agent.
  Maintainer-run and AI-run pilots are welcome, but they're recorded as their
  own kinds and never counted here.
- **Their own application:** an existing agent they run, preferably coding,
  retrieval or tool-heavy work, with tasks and acceptance criteria they own.
- **Consent:** the maintainer documents it privately before anything starts.
  It covers what is observed, that a sanitized record is kept, and whether
  anything else, such as traces, may be kept. The record only names where the
  consent is filed (`consent_ref`), never the person.

## The pilot

| Step | What the participant does | What the facilitator records |
| --- | --- | --- |
| 1. Fresh installation | `pip install agentloop-profiler` in a new environment, following the [installation docs](installation.md) | `started_at`, `installation`, `agentloop_version`, every setup failure by step |
| 2. Baseline and frozen checks | Instruments their agent, records a baseline, and writes their own quality checks. Freezes them, with held-out tasks kept apart, before seeing any candidate. | `first_valid_trace_at`, `quality_checks` |
| 3. Optimization | Uses [guided optimization](GUIDED_OPTIMIZATION.md) or an [optimization session](OPTIMIZATION_SESSION.md), approving every candidate run themselves | `first_useful_finding_at`, `workflow` |
| 4. Outcome | Accepts, rejects or abandons, on their own checks | `outcome`, `outcome_at`, `verified_outcome`, `savings`, `abandoned_at` |
| 5. Follow-up | Where it can be observed, whether they kept using it | `continued_use` |

**Facilitation rules:**

- Help only when asked, and log each request with its step and source
  (`documentation`, `maintainer`, `ai_assistant` or `other`).
- Never apply a change for the participant. Candidate execution stays theirs,
  as in every AgentLoop workflow.
- A rejected or abandoned pilot is a complete observation. Record it the same
  way.
- Savings are `measured` only from the participant's paired run on held-out
  tasks. A finding's or simulation's figure is `estimated`. Without either,
  they're `unknown`, not zero.

## The record

Copy [`pilot-record.template.json`](../examples/human_pilot/pilot-record.template.json)
and fill it in. Version 2 of the [pilot record](ADOPTION_GAPS.md#recording-pilot-observations)
adds:

| Field | Values |
| --- | --- |
| `participant_kind` | `independent_developer`, `maintainer`, `ai_coding_agent` |
| `retention_permission` | Must be `true`: keep only records you have permission to keep |
| `application_owner` | `participant` (only for an independent developer's own app), `maintainer`, `public_dataset` |
| `installation` | `fresh_package`, `existing_environment`, `source_checkout` |
| `workflow` | `guided`, `session`, `findings_only` |
| `quality_checks` | `owner_defined`, `frozen_before_candidate`, `held_out_separate`, each true or false |
| `verified_outcome` | `verified_improvement`, `rejected_by_checks`, `no_candidate`, `not_reached` |
| `savings` | `basis` (`measured`, `estimated`, `unknown`), `runtime_pct`, `cost_pct` |
| `continued_use` | `yes`, `no`, `unknown` |
| `setup_failures`, `assistance` | Lists of `{step, detail}` and `{step, source, detail}` |
| `abandoned_at` | The step an abandoned pilot stopped at |

Validation refuses a record that contradicts itself. Examples:

- an accepted change needs owner-defined checks, frozen before the candidate,
  on held-out tasks;
- only a measured candidate can have measured savings;
- personal fields such as `name` or `email`, email addresses and links in any
  text are refused, including in nested observations;
- savings and effort use finite numbers or explicit unknowns;
- the outcome timestamp follows any recorded trace or finding.

Version 1 records stay valid for historical summaries. A claim of independent
participation requires a version 2 record with permission to retain it.

```bash
python -m agentloop.pilot_records check records/p01.json
python -m agentloop.pilot_records report records/*.json
```

`report` (or `pilot_cohort_report(records)` in Python) summarizes each kind of
participant separately, with denominators:

- milestones, outcomes and the acceptance rate;
- externally owned applications, and how many completed the workflow (an
  independent developer's own app, a fresh install and first valid trace, a
  guided or session run with owner-defined checks frozen before the candidate,
  and a candidate accepted or rejected on separate held-out tasks);
- verified outcomes and the basis of every saving, with measured savings
  listed, slowdowns included;
- continued use, and where help came from;
- `friction_by_step`: how many independent participants hit a setup failure,
  needed help or gave up at each step. Fix the most frequent first.

`goal.status` is `met` once one externally owned application has completed the
workflow. A rejected observation without a tested candidate still contributes
to the pilot's outcome counts and setup evidence. Until an independent developer
has taken part, `gap` says so.

## What is kept

Only the sanitized record is published, and only with permission. Traces,
task sets, code and the participant's checks stay with the participant unless
they agree otherwise. The consent log, with identities, stays private.

## Limits

- 3 to 5 volunteers aren't a population. Report counts with their
  denominators, not rates as if they generalize.
- Volunteers who agree to a pilot likely differ from typical users.
- A facilitator watching changes what people do. Log every intervention.
