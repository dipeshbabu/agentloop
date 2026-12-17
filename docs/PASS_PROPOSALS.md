# Review smaller memoization caches

`review_cache_sizes` prepares a review for a bounded set of smaller cache sizes
on an unapplied `ast.memoize_pure_function` request. Use it when a memoization
candidate may retain too many entries and you want to decide which changes to
test. The API reads the checkout and trace and returns an inactive review.

```python
from agentloop.pass_proposals import review_cache_sizes

request = {
    "span_id": span_id,
    "cache": {"maxsize": 256, "scope": "process", "freshness": "static"},
    "arguments": "hashable",
    "returns": "immutable",
}
review = review_cache_sizes(
    request, allowed_maxsizes=[64, 128], repo=checkout, trace=trace
)
```

Supply `span_id` from the captured trace and `checkout` from the corresponding
source tree. The trace must carry the host's effect and determinism
declarations. The native pass resolves the exact source and checks its
existing restrictions on effects, static freshness, process-wide sharing,
hashability and immutable results. An existing cache decorator, stale source,
unknown effects or conflicting source annotations can make the reference
abstain. Its reasons are retained and its alternatives stay unevaluated.

The allowlist permits up to eight distinct positive integer sizes within the
native pass's limits. Each alternative must be smaller than the reference.
Proposals insert alternate decorators at the same function definition and
conflict in the existing registry. Evaluate one size per candidate. A smaller entry limit
can cause earlier eviction and more recomputation. Measure peak memory
separately because entry capacity does not establish memory usage.

## Review and verify

`agentloop.cache_size_review/v1` records the pass version and contract, the
reference and alternatives, source file digests, native receipt digests,
registry conflicts, and the review digest. The review contains no source text
or patch. The relative path and file digest identify the source used for the
dry run. Record the checkout revision with the original trace or session.
Regenerate a candidate through `agentloop.transformations.propose` on the
same checkout and trace when ready to inspect its patch. Check the regenerated
receipt against the selected alternative before running validation. A new
pass version needs a fresh proposal and validation.

Use a fresh, independently scored held-out task set with representative
repeated and distinct inputs, compare the original and proposed cache sizes
under the same conditions, and use the existing acceptance and isolation
contracts. Record task quality, latency and peak memory. Keep quality and
measured resource changes unknown until that experiment completes. A prior
acceptance applies to its exact native receipt. Discard the candidate worktree
to roll back a trial, or revert the candidate patch if a reviewed change was
subsequently applied.

```bash
uv run --frozen pytest -q tests/test_transformations.py tests/test_optimization_session.py \
  -k 'review_cache_sizes or frozen_session_verdict_applies'
```

The integration fixture uses an independently scored local agent and six
frozen held-out tasks to check the provenance of the tested size. It makes
the smaller alternative available for review with verification still unknown.
This interface covers one memoization parameter. Other pass families,
existing source decorators and cross-pass composition require separate
assessment.

## Use prior session outcomes to choose the next trial

Pass a saved dry-run review and pinned search receipts to `review_cache_history`.
The history reader checks the native session, source revision, runner,
task and scorer manifest, and acceptance contract. Save each search digest
when capturing the original evidence.

```python
from agentloop.pass_proposals import cache_trial_scope, review_cache_history

history = review_cache_history(
    review,
    [(reference_session, pinned_search_sha256)],
    scope=cache_trial_scope(reference_session),
)
next_trials = history["next_trials"]
```

An accepted or rejected result applies to the exact candidate receipt
evaluated on its own. Combination trials, interrupted trials, and candidates
seen only during tuning stay visible with their evidence limits. Duplicate
receipts count once. Unverified sizes remain unverified, including sizes
close to an accepted one.

The history suggests untried allowlisted sizes close to a verified reference
as an order for new experiments. Independent quality, latency, and memory
checks still apply to a fresh held-out set. Keep the original native evidence
with the project so its scope and provenance can be rechecked.
