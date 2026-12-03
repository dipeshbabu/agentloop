# Independent developer pilots

The records for [independent developer pilots](../../docs/HUMAN_PILOTS.md)
([#444](https://github.com/dipeshbabu/agentloop/issues/444)).

**No independent developer has taken part yet.** No participant has been
recruited, so there are no records here. `status.json` is the cohort report
over the one existing pilot, run by an AI coding agent
([`../optimization-benchmark-2026-11/pilot/pilot-record.json`](../optimization-benchmark-2026-11/pilot/pilot-record.json)).
It's reported as its own kind: independent participants 0, and the goal of an
externally owned application completing the workflow is `open`.

Add one sanitized `agentloop.pilot_record/v2` file per consenting participant,
named by the opaque participant id, such as `p01.json`, only with their
permission to keep it. Then regenerate the report:

```bash
python -m agentloop.pilot_records report ../optimization-benchmark-2026-11/pilot/pilot-record.json p*.json > status.json
```

`tests/test_human_pilots.py` checks that `status.json` recomputes from the
records.
