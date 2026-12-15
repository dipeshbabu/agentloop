# Reviewed optimizer strategies

The strategy registry governs candidate ordering in a project and one explicit
scope. [Runtime policy promotion](POLICY_PROMOTION.md) governs reviewed target
harness budgets and canaries. Both workflows keep independent correctness
verification and hard limits under host control.

## Review and activate an ordering

Start with an approved [learning round](LEARNING_ROUNDS.md) whose prospective
comparison verified a changed strategy. Supply a [reviewed drift baseline](DRIFT.md)
that contains compatible model and quality observations.

```python
from agentloop.strategy_versions import StrategyRegistry, propose_strategy

registry = StrategyRegistry("runs/strategies", project_id="project_1", scope="retrieval")
proposal = propose_strategy(
    round_, scope="retrieval", baseline=reviewed_baseline, max_age_s=3600
)
receipt = registry.activate(
    round_,
    baseline=reviewed_baseline,
    max_age_s=3600,
    approval=operator_approval,
    expected_active=None,
)
```

Use the existing `OperatorApproval` contract. The operator approves the exact
proposal hash, learning-round review reference, scope, and validity period.
For later activations, supply the expected current version. The registry
keeps immutable versions and records each activation in its local audit chain.

`registry.select(...)` accepts the host's eligible actions, remaining attempts,
and current context. The proposal lists the required context values, including
the source, model, framework, strategy, feature schema, scorer, and runtime
versions. Expired evidence, unsupported contexts, and paused strategies use
static host ordering. The selection receipt still records the requested and
applied policy. A reviewed strategy carries the estimate for the action that
passed its prospective comparison. A host approval governs the ordering only.

## Observe and roll back

Supply fresh trace windows through `registry.observe` using the expected active
version. It uses the existing drift comparison, records each report, and pauses
ordering after an adverse or incomplete observation. A later healthy window is
recorded for review. Resuming learned ordering requires an explicit decision.

```bash
python -m agentloop.strategy_versions --root runs/strategies --project project_1 --scope retrieval audit
python -m agentloop.strategy_versions --root runs/strategies --project project_1 --scope retrieval rollback --expected-active VERSION_SHA256 --review-ref REVIEW_ID
```

Rollback restores the exact previous version. Scope, evidence age, and approval
are validated when that version is used. When there is no prior compatible
version, the host's static ordering is available.

The registry is an opt-in local store. Existing selector receipts can still
be replayed directly. Keep version hashes and audit records with protected
project evidence. Use `python -m pytest -q tests/test_strategy_versions.py` to
check approvals, freshness, scope, drift fallback, and rollback with local
fixtures.
