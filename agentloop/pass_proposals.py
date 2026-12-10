"""Review host-allowlisted memoization parameter changes without executing them."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from os import PathLike
from typing import Any

from agentloop.experiment_types import fingerprint
from agentloop.transformations import (
    MAX_CACHE_SIZE,
    MEMOIZE,
    PassRegistry,
    TransformationError,
    conflicts,
    propose,
)

SCHEMA = "agentloop.cache_size_review/v1"
MAX_ALTERNATIVES = 8


def _summary(candidate: dict[str, Any], maxsize: int | None) -> dict[str, Any]:
    source = None
    if candidate["status"] == "proposed":
        source = {
            **candidate["evidence"]["source"],
            "file_sha256": candidate["changes"][0]["before_sha256"],
        }
    return {
        "maxsize": maxsize,
        "status": candidate["status"],
        "reasons": candidate["reasons"],
        "candidate_receipt_sha256": candidate["receipt_sha256"],
        "source": source,
    }


def review_cache_sizes(
    request: Mapping[str, Any],
    *,
    allowed_maxsizes: Sequence[int],
    repo: str | PathLike[str],
    trace: Any,
) -> dict[str, Any]:
    """Review smaller sizes for an unapplied memoization request on exact source.

    The host supplies finite alternatives. The registered pass checks the same
    trace, effect, cache declarations and source for each dry run.
    """
    if (
        not isinstance(allowed_maxsizes, Sequence)
        or isinstance(allowed_maxsizes, (str, bytes, bytearray))
        or not 1 <= len(allowed_maxsizes) <= MAX_ALTERNATIVES
    ):
        raise TransformationError(f"supply between 1 and {MAX_ALTERNATIVES} allowed cache sizes")
    sizes = tuple(allowed_maxsizes)
    if any(type(size) is not int or not 1 <= size <= MAX_CACHE_SIZE for size in sizes):
        raise TransformationError(
            f"allowed cache sizes must be integers from 1 to {MAX_CACHE_SIZE}"
        )
    if len(set(sizes)) != len(sizes):
        raise TransformationError("allowed cache sizes must be distinct")

    registry = PassRegistry([MEMOIZE])
    original = propose(registry, MEMOIZE.pass_id, request, repo=repo, trace=trace)
    original_cache = original["request"].get("cache")
    original_size = original_cache.get("maxsize") if isinstance(original_cache, dict) else None
    reference = _summary(original, original_size if type(original_size) is int else None)
    comparisons = []
    proposals = []
    if original["status"] == "proposed":
        reference_size = original["evidence"]["cache"]["maxsize"]
        if any(size >= reference_size for size in sizes):
            raise TransformationError("each alternative must be smaller than the reference size")
        proposals.append(original)
        for size in sorted(sizes):
            candidate = propose(
                registry,
                MEMOIZE.pass_id,
                {**original["request"], "cache": {**original["request"]["cache"], "maxsize": size}},
                repo=repo,
                trace=trace,
            )
            row = _summary(candidate, size)
            if candidate["status"] == "proposed":
                if row["source"] == reference["source"]:
                    proposals.append(candidate)
                else:
                    row.update(status="abstained", reasons=["the source changed during review"])
            comparisons.append(row)

    report = {
        "schema": SCHEMA,
        "state": "inactive",
        "allowed_maxsizes": sorted(sizes),
        "pass_contract": MEMOIZE.contract(),
        "reference": reference,
        "alternatives": comparisons,
        "conflicts": conflicts(proposals),
        "risk": "A smaller cache can evict entries sooner and increase repeated work.",
        "validation": {
            "status": "requires_independent_validation" if proposals else "blocked_by_reference",
            "quality_verified": None,
            "latency_change_ms": None,
            "peak_memory_change_bytes": None,
        },
    }
    return {**report, "review_sha256": fingerprint(report)}
