"""Review host-allowlisted memoization parameter changes without executing them."""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Mapping, Sequence
from os import PathLike
from typing import TYPE_CHECKING, Any

from agentloop.acceptance import AcceptanceContract
from agentloop.experiment_artifacts import local_path
from agentloop.experiment_types import fingerprint
from agentloop.interoperability.validation import ImportLimits, parse_json_bytes
from agentloop.transformations import (
    MAX_CACHE_SIZE,
    MEMOIZE,
    PassRegistry,
    TransformationError,
    conflicts,
    propose,
)

if TYPE_CHECKING:
    from agentloop.optimization_session import Session

SCHEMA = "agentloop.cache_size_review/v1"
HISTORY_SCHEMA = "agentloop.cache_size_history/v1"
MAX_ALTERNATIVES = 8
MAX_HISTORY = 16
_JSON_LIMITS = ImportLimits(max_json_bytes=32 * 1024 * 1024, max_nodes=2_500_000)


def _host_sequence(value: object) -> bool:
    return isinstance(value, Sequence) and not isinstance(value, (str, bytes, bytearray))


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
    if not _host_sequence(allowed_maxsizes) or not 1 <= len(allowed_maxsizes) <= MAX_ALTERNATIVES:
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


def _trial_scope(frozen: dict[str, Any]) -> dict[str, str]:
    acceptance = AcceptanceContract(**frozen["config"]["acceptance"])
    return {
        "source_revision": frozen["source_revision"],
        "runner_sha256": frozen["runner_sha256"],
        "manifest_sha256": frozen["manifest_sha256"],
        "acceptance_sha256": fingerprint(acceptance.frozen()),
    }


def cache_trial_scope(session: Session) -> dict[str, str]:
    """Identify the original source, runner, task manifest, and acceptance contract."""
    session.verify(check_revision=False)
    return _trial_scope(session.data()["frozen"])


def _read_search(session: Session, state: dict[str, Any], expected: str) -> dict[str, Any]:
    from agentloop.optimization_session import _sha

    if (
        not isinstance(expected, str)
        or len(expected) != 64
        or any(char not in "0123456789abcdef" for char in expected)
    ):
        raise TransformationError("cache history needs a pinned search SHA-256")
    final = state.get("search_sha256") == expected and state["state"] in {"searched", "reported"}
    checkpoint = state.get("last_search_checkpoint") or {}
    if final:
        name = "search.json"
    elif (
        checkpoint.get("sha256") == expected
        and checkpoint.get("path") == f"checkpoints/{expected}.json"
    ):
        name = checkpoint["path"]
    else:
        raise TransformationError("the session does not reference the pinned search evidence")
    try:
        with local_path(session.root, name).open("rb") as stream:
            encoded = stream.read(_JSON_LIMITS.max_json_bytes + 1)
        parsed = parse_json_bytes(encoded, _JSON_LIMITS)
        digest = _sha(parsed) if final else _sha(encoded.removesuffix(b"\n"))
    except (OSError, ValueError) as error:
        raise TransformationError("cannot read the pinned cache evidence") from error
    if not isinstance(parsed, dict) or digest != expected:
        raise TransformationError("cache search evidence changed after capture")
    specification = parsed.get("specification")
    if specification is not None or parsed.get("attempts"):
        config = state["frozen"]["config"]
        if not isinstance(specification, dict) or any(
            specification.get(field) != frozen
            for field, frozen in {
                "tuning_cases": config["tuning"],
                "held_out_cases": config["held_out"],
                "acceptance": AcceptanceContract(**config["acceptance"]).frozen(),
            }.items()
        ):
            raise TransformationError(
                "cache search evidence does not match its frozen workload or contract"
            )
    return parsed


def _observed_trial(search: dict[str, Any], name: str) -> dict[str, Any]:
    attempts = sum(name in row.get("interventions", ()) for row in search.get("attempts", []))
    selection = search.get("selected", [])
    held = search.get("held_out") or {}
    acceptance = held.get("acceptance") or {}
    verified = (
        selection == [name]
        and search.get("stop_reason") is None
        and search.get("decision", {}).get("policy") == "acceptance_contract"
    )
    if verified and acceptance.get("verdict") in {"accepted", "rejected", "indeterminate"}:
        status = acceptance["verdict"]
    elif name in selection and len(selection) > 1:
        status = "combined_evidence"
    elif attempts:
        status = "incomplete" if search.get("stop_reason") else "tuning_only"
    else:
        status = "untried"
    return {
        "status": status,
        "attempts": attempts,
        "held_out_pairs": held.get("pairs") if verified else None,
        "observed_gain_pct": acceptance.get("effect", {}).get("case_summary", {}).get("mean")
        if verified
        else None,
        "primary_metric": acceptance.get("primary", {}).get("metric") if verified else None,
    }


def review_cache_history(
    review: dict[str, Any],
    sessions: Sequence[tuple[Session, str | None]],
    *,
    scope: Mapping[str, str],
) -> dict[str, Any]:
    """Prioritize new cache trials using verified session history in one exact scope."""
    if (
        not isinstance(review, dict)
        or review.get("schema") != SCHEMA
        or review.get("review_sha256")
        != fingerprint({name: value for name, value in review.items() if name != "review_sha256"})
    ):
        raise TransformationError("cache-size review is invalid or changed after freezing")
    if (
        not _host_sequence(sessions)
        or len(sessions) > MAX_HISTORY
        or any(not isinstance(item, tuple) or len(item) != 2 for item in sessions)
    ):
        raise TransformationError(f"cache history accepts up to {MAX_HISTORY} sessions")
    if set(scope) != {"source_revision", "runner_sha256", "manifest_sha256", "acceptance_sha256"}:
        raise TransformationError(
            "cache history needs the full source, runner, manifest and acceptance scope"
        )

    variants = [
        row for row in [review["reference"], *review["alternatives"]] if row["status"] == "proposed"
    ]
    exact = {row["candidate_receipt_sha256"]: row for row in variants}
    observations: dict[str, list[dict[str, Any]]] = defaultdict(list)
    summaries = []
    seen = set()
    for session, expected in sessions:
        session_status = session.verify(check_revision=False)
        data = session.data()
        source = _trial_scope(data["frozen"])
        item = {
            "source_scope": source,
            "search_sha256": expected,
            "attempts": session_status["attempts"],
        }
        if source != scope:
            summaries.append({**item, "status": "incompatible_scope"})
            continue
        if expected is None:
            summaries.append({**item, "status": "unpinned_search"})
            continue
        if expected in seen:
            continue
        search = _read_search(session, data, expected)
        seen.add(expected)
        matched = 0
        for name, candidate in session._candidates().items():
            receipt = candidate["receipt_sha256"]
            if receipt in exact:
                matched += 1
                observations[receipt].append(
                    {
                        "search_sha256": expected,
                        "candidate_id": name,
                        **_observed_trial(search, name),
                    }
                )
        summaries.append({**item, "status": "matched" if matched else "no_exact_candidate"})

    rows = []
    for variant in variants:
        receipt = variant["candidate_receipt_sha256"]
        trials = observations[receipt]
        statuses = {trial["status"] for trial in trials}
        final = statuses & {"accepted", "rejected"}
        if len(final) == 2:
            status = "mixed"
        elif final:
            status = next(iter(final))
        elif statuses - {"untried"}:
            status = "incomplete_evidence"
        else:
            status = "untried"
        rows.append(
            {
                "maxsize": variant["maxsize"],
                "candidate_receipt_sha256": receipt,
                "status": status,
                "observations": trials,
            }
        )
    verified = [row["maxsize"] for row in rows if row["status"] == "accepted"]
    suggestions = [
        row
        for row in rows
        if row["status"] == "untried" and row["maxsize"] != review["reference"]["maxsize"]
    ]
    suggestions.sort(
        key=lambda row: (
            min((abs(row["maxsize"] - size) for size in verified), default=0),
            -row["maxsize"],
        )
    )
    result = {
        "schema": HISTORY_SCHEMA,
        "state": "inactive",
        "cache_review_sha256": review["review_sha256"],
        "scope": dict(scope),
        "sessions": summaries,
        "variants": rows,
        "next_trials": [
            {
                "maxsize": row["maxsize"],
                "candidate_receipt_sha256": row["candidate_receipt_sha256"],
                "reason": "near_verified_size" if verified else "untested_allowlisted_size",
            }
            for row in suggestions
        ],
        "limits": {"quality_of_new_variants": None, "memory_change_bytes": None, "billing": None},
    }
    return {**result, "history_sha256": fingerprint(result)}
