"""Durable host-controlled rollout of a verified reversible configuration."""

from __future__ import annotations

import json
import re
import sqlite3
from collections.abc import Mapping
from contextlib import contextmanager
from dataclasses import asdict, dataclass
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from hashlib import sha256
from pathlib import Path
from typing import Any

from agentloop.ablation_protocol import timestamp
from agentloop.acceptance import AcceptanceContract
from agentloop.constrained_passes import BATCH_PASS
from agentloop.context_types import identifier
from agentloop.drift_windows import verify as verify_drift_receipt
from agentloop.experiment_types import canonical, fingerprint
from agentloop.policy_promotion import CanaryOutcome, canary_outcome_passes
from agentloop.promotion_types import CanaryLimits, OperatorApproval, digest, utc_now
from agentloop.transformations import candidate_json

SCHEMA = "agentloop.application_rollout/v1"
AUDIT_SCHEMA = "agentloop.application_rollout_audit/v1"
_GIT = re.compile(r"[a-f0-9]{40}")
_ACTIVE = {"shadow", "shadow_review", "canary"}


class RolloutError(ValueError):
    """The host's application rollout request cannot be authorized."""


@dataclass(frozen=True)
class RuntimeBinding:
    scope: str
    workload_sha256: str
    source_revision: str
    versions: Mapping[str, str]

    def __post_init__(self) -> None:
        identifier(self.scope, "rollout scope")
        digest(self.workload_sha256, "workload_sha256")
        if not isinstance(self.source_revision, str) or not _GIT.fullmatch(self.source_revision):
            raise RolloutError("a full immutable source revision is required")
        if not isinstance(self.versions, Mapping) or not 0 < len(self.versions) <= 16:
            raise RolloutError("declare bounded runtime versions")
        for key, value in self.versions.items():
            identifier(key, "version name")
            identifier(value, "version value")

    def snapshot(self) -> dict[str, Any]:
        return {
            "scope": self.scope,
            "workload_sha256": self.workload_sha256,
            "source_revision": self.source_revision,
            "versions": dict(self.versions),
        }


@dataclass(frozen=True)
class Exposure:
    limits: CanaryLimits
    shadow_attempts: int
    canary_basis_points: int
    max_in_flight: int
    lease_seconds: float
    total_cost_bound_usd: float

    def __post_init__(self) -> None:
        if (
            type(self.limits) is not CanaryLimits
            or type(self.shadow_attempts) is not int
            or not 2 <= self.shadow_attempts <= 100
            or type(self.canary_basis_points) is not int
            or not 1 <= self.canary_basis_points <= 1_000
            or type(self.max_in_flight) is not int
            or not 1 <= self.max_in_flight <= 32
            or type(self.lease_seconds) not in (int, float)
            or not 0 < self.lease_seconds <= self.limits.max_duration_s
            or type(self.total_cost_bound_usd) not in (int, float)
            or not 0 <= self.total_cost_bound_usd <= 1_000_000
        ):
            raise RolloutError("invalid bounded shadow, canary, lease or cost policy")


def _bound_candidate(candidate):
    payload = {
        key: value
        for key, value in candidate.items()
        if key != "receipt_sha256" and not key.startswith("_")
    }
    claimed = candidate.get("receipt_sha256")
    if sha256(candidate_json(payload).encode()).hexdigest() != claimed:
        raise RolloutError("candidate receipt digest differs")
    changes = candidate.get("changes", ())
    if (
        candidate.get("status") != "proposed"
        or candidate.get("dry_run") is not True
        or candidate.get("pass", {}).get("id") != BATCH_PASS
        or candidate["pass"].get("kind") != "config"
        or len(changes) != 1
    ):
        raise RolloutError("rollout supports one verified batch configuration change")
    change = changes[0]
    digest(change["before_sha256"], "baseline configuration hash")
    digest(change["after_sha256"], "candidate configuration hash")
    if change["before_sha256"] == change["after_sha256"]:
        raise RolloutError("candidate did not change its pinned baseline")
    return {
        "pass": dict(candidate["pass"]),
        "candidate_receipt_sha256": claimed,
        "source_path": change["path"],
        "baseline_sha256": change["before_sha256"],
        "candidate_sha256": change["after_sha256"],
        "diff_sha256": fingerprint(candidate["diff"]),
    }


def prepare_rollout(
    candidate: Mapping[str, Any],
    acceptance: Mapping[str, Any],
    binding: RuntimeBinding,
    exposure: Exposure,
    *,
    evidence_sha256: str,
    scorer_sha256: str,
    drift_baseline_sha256: str,
    evaluated_at: str,
    valid_until: str,
) -> dict[str, Any]:
    """Pin a trusted host's verified paired trial to one reversible configuration."""
    bound = _bound_candidate(candidate)
    digest(evidence_sha256, "evaluated evidence")
    digest(scorer_sha256, "independent scorer")
    digest(drift_baseline_sha256, "reviewed drift baseline")
    now, expiry = timestamp(evaluated_at), timestamp(valid_until)
    if not now < expiry <= now + timedelta(days=7):
        raise RolloutError("accepted trial evidence must expire within seven days")
    if acceptance.get("verdict") != "accepted":
        raise RolloutError("the paired acceptance verdict must be accepted")
    contract = acceptance.get("contract")
    if not isinstance(contract, Mapping):
        raise RolloutError("the frozen acceptance contract is missing")
    spec = AcceptanceContract(**{key: value for key, value in contract.items() if key != "schema"})
    interval = (acceptance.get("effect") or {}).get("interval") or {}
    if (
        type(acceptance.get("pairs")) is not int
        or acceptance["pairs"] < spec.min_tasks * spec.repetitions
        or spec.min_quality is None
        or spec.min_quality < exposure.limits.min_quality_score
        or type(interval.get("lower")) not in (float, int)
        or not 0 < interval["lower"] <= 100
    ):
        raise RolloutError(
            "paired evidence needs a positive lower bound and enough independently scored tasks"
        )
    artifact = {
        "schema": SCHEMA,
        "binding": binding.snapshot(),
        "configuration": bound,
        "rollback_sha256": bound["baseline_sha256"],
        "acceptance_sha256": fingerprint(acceptance),
        "evidence_sha256": evidence_sha256,
        "scorer_sha256": scorer_sha256,
        "drift_baseline_sha256": drift_baseline_sha256,
        "evaluated_at": now.isoformat(),
        "valid_until": expiry.isoformat(),
        "allowed_effects": ["none", "read"],
        "exposure": asdict(exposure),
    }
    return {**artifact, "artifact_sha256": fingerprint(artifact)}


def prepare_session_rollout(
    directory: str | Path,
    binding: RuntimeBinding,
    exposure: Exposure,
    *,
    drift_baseline_sha256: str,
    valid_until: str,
) -> dict[str, Any]:
    """Use the native persisted session and its single verified recommendation."""
    from agentloop.optimization_session import Session, _sha
    from agentloop.session_workflow import review_session

    root = Path(directory).resolve()
    session = Session(root)
    session.verify(check_revision=False)
    data = session.data()
    review = review_session(root)
    names = review["recommendation"]
    if not review["verified_improvement"] or len(names) != 1:
        raise RolloutError("one verified session recommendation is required")
    frozen = data["frozen"]
    if (
        binding.source_revision != frozen["source_revision"]
        or binding.workload_sha256 != frozen["manifest_sha256"]
    ):
        raise RolloutError("rollout source and workload must match the verified session")
    search = json.loads((root / "search.json").read_text(encoding="utf-8"))
    evidence_sha256 = data.get("search_sha256")
    if search["selected"] != names or _sha(search) != evidence_sha256:
        raise RolloutError("the verified search must select exactly the rollout candidate")
    scored = set(frozen["config"]["held_out"])
    scoping = {
        "scorers": {name: row["sha256"] for name, row in frozen.get("scorers", {}).items()},
        "tasks": {task["id"]: task.get("scorer") for task in frozen["workload"]["tasks"]
                  if task["id"] in scored},
    }  # fmt: skip
    latest = [row["at"] for row in data["history"] if row["state"] == "searched"]
    if not latest:
        raise RolloutError("the verified search completion time is missing")
    evaluated_at = datetime.fromtimestamp(latest[-1], UTC).isoformat()
    return prepare_rollout(
        session._candidates()[names[0]], search["held_out"]["acceptance"], binding, exposure,
        evidence_sha256=evidence_sha256, scorer_sha256=fingerprint(scoping),
        drift_baseline_sha256=drift_baseline_sha256, evaluated_at=evaluated_at, valid_until=valid_until,
    )  # fmt: skip


@dataclass(frozen=True)
class ApplicationLease:
    key: str
    phase: str
    matched_input_sha256: str
    configuration_sha256: str
    expires_at: str


@dataclass(frozen=True)
class MatchedOutcome:
    baseline: CanaryOutcome
    candidate: CanaryOutcome
    matched_input_sha256: str
    baseline_config_sha256: str
    candidate_config_sha256: str
    scorer_sha256: str
    checks_sha256: str
    required_checks_passed: bool | None
    effects: tuple[str, ...] | None

    def __post_init__(self) -> None:
        if type(self.baseline) is not CanaryOutcome or type(self.candidate) is not CanaryOutcome:
            raise RolloutError("matched outcomes need typed baseline and candidate observations")
        for name in (
            "matched_input_sha256", "baseline_config_sha256", "candidate_config_sha256",
            "scorer_sha256", "checks_sha256",
        ):  # fmt: skip
            digest(getattr(self, name), name)
        if (
            self.required_checks_passed is not None
            and type(self.required_checks_passed) is not bool
        ):
            raise RolloutError("required checks must be explicitly passed, failed, or unknown")
        if self.effects is not None:
            if not isinstance(self.effects, (tuple, list)) or len(self.effects) > 32:
                raise RolloutError("reported effects must be a bounded collection")
            for effect in self.effects:
                identifier(effect, "observed effect")
            object.__setattr__(self, "effects", tuple(sorted(set(self.effects))))


class ApplicationRollout:
    """Persist admission and rollback in a local database; the host executes every action."""

    def __init__(self, database: str | Path, artifact: Mapping[str, Any], *, expected_sha256: str,
                 clock=utc_now):  # fmt: skip
        body = {key: value for key, value in artifact.items() if key != "artifact_sha256"}
        if (
            artifact.get("schema") != SCHEMA
            or artifact.get("artifact_sha256") != expected_sha256
            or fingerprint(body) != expected_sha256
            or artifact.get("allowed_effects") != ["none", "read"]
        ):
            raise RolloutError("rollout artifact differs from the host's pinned digest or scope")
        self.database = Path(database).resolve()
        self._artifact = json.loads(canonical(artifact))
        self._sha = expected_sha256
        self._clock = clock
        self._config = self._artifact["configuration"]
        self._limits = self._artifact["exposure"]
        self._outcome_limits = self._limits["limits"]
        with self._transaction() as connection:
            connection.execute(
                "CREATE TABLE IF NOT EXISTS state (id INTEGER PRIMARY KEY, value TEXT, digest TEXT)"
            )
            connection.execute(
                "CREATE TABLE IF NOT EXISTS leases (id TEXT PRIMARY KEY, phase TEXT, value TEXT, "
                "digest TEXT, dispatched INTEGER, outcome TEXT)"
            )
            connection.execute(
                "CREATE TABLE IF NOT EXISTS audit (seq INTEGER PRIMARY KEY, value TEXT, digest TEXT)"
            )
            if connection.execute("SELECT COUNT(*) FROM state").fetchone()[0] == 0:
                initial = {
                    "artifact_sha256": self._sha,
                    "phase": "prepared",
                    "expires": None,
                    "shadow_sha256": None,
                    "shadow_completed_at": None,
                    "approval": None,
                    "shadow_review_ref": None,
                    "last_time": None,
                    "admissions": {"shadow": 0, "canary": 0},
                    "reserved_cost": "0",
                    "rollback_required": False,
                    "drift_sha256": None,
                    "drift_expires": None,
                }
                connection.execute("INSERT INTO state VALUES (1, ?, ?)",
                                   (canonical(initial), fingerprint(initial)))  # fmt: skip
                self._audit(connection, initial, "prepared")
            else:
                self._load(connection)

    @contextmanager
    def _transaction(self):
        connection = sqlite3.connect(self.database, timeout=5, isolation_level=None)
        try:
            connection.execute("BEGIN IMMEDIATE")
            yield connection
            connection.commit()
        finally:
            connection.close()

    def _load(self, connection):
        row = connection.execute("SELECT value, digest FROM state WHERE id = 1").fetchone()
        state = json.loads(row[0])
        if state["artifact_sha256"] != self._sha or fingerprint(state) != row[1]:
            raise RolloutError("persisted rollout state does not match the pinned artifact")
        tail = connection.execute(
            "SELECT value, digest FROM audit ORDER BY seq DESC LIMIT 1"
        ).fetchone()
        if (
            tail is None
            or fingerprint(json.loads(tail[0])) != tail[1]
            or json.loads(tail[0])["state_sha256"] != row[1]
        ):
            raise RolloutError("rollout state and audit trail differ")
        return state

    def _audit(self, connection, state, action, **detail):
        tail = connection.execute("SELECT digest FROM audit ORDER BY seq DESC LIMIT 1").fetchone()
        digest_now = fingerprint(state)
        body = {
            "schema": AUDIT_SCHEMA,
            "action": action,
            "detail": detail,
            "previous_sha256": tail[0] if tail else None,
            "state_sha256": digest_now,
            "at": state["last_time"],
        }
        connection.execute("INSERT INTO audit (value, digest) VALUES (?, ?)",
                           (canonical(body), fingerprint(body)))  # fmt: skip
        connection.execute("UPDATE state SET value = ?, digest = ? WHERE id = 1",
                           (canonical(state), digest_now))  # fmt: skip

    def _rollback(self, connection, state, reason):
        if state["phase"] in {"rollback_pending", "rolled_back"}:
            return
        state["rollback_required"] = state["phase"] in {"canary", "canary_complete"}
        state["phase"] = "rollback_pending" if state["rollback_required"] else "rolled_back"
        self._audit(connection, state, "rollback_requested", reason=reason,
                    baseline_sha256=self._config["baseline_sha256"])  # fmt: skip

    def _tick(self, connection, state):
        previous = state["last_time"]
        try:
            now = timestamp(self._clock())
        except Exception:  # noqa: BLE001 - a host clock failure must stop further admission
            self._rollback(connection, state, "clock_unavailable")
            return None
        if previous is not None and now < timestamp(previous):
            self._rollback(connection, state, "clock_reversed")
            return None
        state["last_time"] = now.isoformat()
        if state["phase"] in _ACTIVE:
            if now >= timestamp(state["expires"]):
                self._rollback(connection, state, "phase_expired")
            elif state["phase"] == "canary" and now >= timestamp(state["drift_expires"]):
                self._rollback(connection, state, "drift_evidence_expired")
            else:
                pending = connection.execute(
                    "SELECT value, digest FROM leases WHERE phase = ? AND outcome IS NULL",
                    (state["phase"],),
                )
                for raw, pinned in pending:
                    lease = self._read_lease(raw, pinned)
                    if now >= timestamp(lease["expires_at"]):
                        self._rollback(connection, state, "unreported_lease_expired")
                        break
        return now

    def _token(self, phase, state):
        return fingerprint(
            {
                "artifact": self._sha,
                "phase": phase,
                "shadow_sha256": state["shadow_sha256"] if phase == "canary" else None,
                "drift_sha256": state["drift_sha256"] if phase == "canary" else None,
            }
        )

    def challenge(self, phase: str) -> str:
        if phase not in {"shadow", "canary"}:
            raise RolloutError("approval must name shadow or canary")
        with self._transaction() as connection:
            return self._token(phase, self._load(connection))

    def approve(self, phase: str, approval: OperatorApproval, binding: RuntimeBinding) -> bool:
        required = {"shadow": "prepared", "canary": "shadow_review"}.get(phase)
        if required is None or type(approval) is not OperatorApproval:
            raise RolloutError("an explicit phase-specific operator approval is required")
        with self._transaction() as connection:
            state = self._load(connection)
            now = self._tick(connection, state)
            if (
                now is None
                or state["phase"] != required
                or not approval.approved
                or approval.proposal_hash != self._token(phase, state)
                or binding.snapshot() != self._artifact["binding"]
                or binding.scope not in approval.scopes
                or approval.review_ref == state["shadow_review_ref"]
                or not timestamp(self._artifact["evaluated_at"])
                <= timestamp(approval.approved_at)
                <= now
                < timestamp(approval.valid_until)
                or now >= timestamp(self._artifact["valid_until"])
                or (
                    phase == "canary"
                    and (
                        state["shadow_completed_at"] is None
                        or timestamp(approval.approved_at) < timestamp(state["shadow_completed_at"])
                        or state["drift_expires"] is None
                        or now >= timestamp(state["drift_expires"])
                    )
                )
            ):
                self._audit(
                    connection,
                    state,
                    "approval_refused",
                    phase=phase,
                    reference=approval.review_ref,
                )
                return False
            state["phase"] = phase
            state["expires"] = min(
                timestamp(approval.valid_until), timestamp(self._artifact["valid_until"]),
                now + timedelta(seconds=self._outcome_limits["max_duration_s"]),
            ).isoformat()  # fmt: skip
            state["approval"] = asdict(approval)
            if phase == "shadow":
                state["shadow_review_ref"] = approval.review_ref
            self._audit(
                connection, state, "phase_approved", phase=phase, reference=approval.review_ref
            )
            return True

    def record_drift(self, report: Mapping[str, Any]) -> bool:
        """Consume a fresh existing drift receipt for the reviewed baseline."""
        with self._transaction() as connection:
            state = self._load(connection)
            now = self._tick(connection, state)
            try:
                verify_drift_receipt(report, "agentloop.drift_report")
                window = report["current_window"]
                observed = timestamp(window["ended_at"])
                valid = (
                    now is not None
                    and report["baseline_sha256"] == self._artifact["drift_baseline_sha256"]
                    and window["workload_version"] == self._artifact["binding"]["workload_sha256"]
                    and report["status"] == "within_bounds"
                    and not report["potential_confounders"]
                    and report["quality_evidence"]["current"]["status"]
                    == "complete_for_declared_metrics"
                    and timestamp(self._artifact["evaluated_at"]) <= observed <= now
                    and now < observed + timedelta(hours=1)
                )
            except (AttributeError, KeyError, TypeError, ValueError):
                valid = False
            if not valid:
                state["drift_expires"] = None
                self._audit(connection, state, "drift_unverified_or_alerting")
                if state["phase"] == "canary":
                    self._rollback(connection, state, "drift_unverified_or_alerting")
                return False
            if state["drift_expires"] and observed < timestamp(state["drift_expires"]) - timedelta(
                hours=1
            ):
                return False
            state["drift_sha256"] = report["sha256"]
            state["drift_expires"] = (observed + timedelta(hours=1)).isoformat()
            self._audit(connection, state, "drift_checked", drift_sha256=state["drift_sha256"])
            return True

    def baseline_configuration(self) -> str:
        return self._config["baseline_sha256"]

    def reserve(self, *, request: str, subject: str, matched_input_sha256: str,
                binding: RuntimeBinding, opted_in: bool, mode: str) -> ApplicationLease | None:  # fmt: skip
        identifier(request, "stable request")
        identifier(subject, "stable assignment subject")
        digest(matched_input_sha256, "matched input")
        with self._transaction() as connection:
            state = self._load(connection)
            now = self._tick(connection, state)
            phase = state["phase"]
            if now is None or phase not in {"shadow", "canary"} or opted_in is not True:
                return None
            if binding.snapshot() != self._artifact["binding"]:
                self._rollback(connection, state, "incompatible_runtime")
                return None
            if mode not in ({"fixture", "read_only"} if phase == "shadow" else {"read_only"}):
                self._audit(connection, state, "unsafe_mode_refused", phase=phase)
                return None
            if phase == "canary":
                bucket = int(fingerprint([self._sha, binding.scope, subject])[:16], 16) % 10_000
                if bucket >= self._limits["canary_basis_points"]:
                    return None
            key = fingerprint([self._sha, phase, request])
            if connection.execute("SELECT 1 FROM leases WHERE id = ?", (key,)).fetchone():
                return None
            maximum = (
                self._limits["shadow_attempts"]
                if phase == "shadow"
                else self._outcome_limits["max_admissions"]
            )
            if state["admissions"][phase] >= maximum:
                return None
            count = connection.execute(
                "SELECT COUNT(*) FROM leases WHERE phase = ? AND outcome IS NULL", (phase,)
            ).fetchone()[0]
            reservation = Decimal(state["reserved_cost"]) + Decimal(
                str(self._outcome_limits["max_cost_usd"])
            )
            if count >= self._limits["max_in_flight"]:
                return None
            if reservation > Decimal(str(self._limits["total_cost_bound_usd"])):
                self._rollback(connection, state, "cost_budget_exhausted")
                return None
            expires = min(
                timestamp(state["expires"]), now + timedelta(seconds=self._limits["lease_seconds"])
            ).isoformat()
            lease = ApplicationLease(
                key, phase, matched_input_sha256, self._config["candidate_sha256"], expires
            )
            body = asdict(lease)
            connection.execute("INSERT INTO leases VALUES (?, ?, ?, ?, 0, NULL)",
                               (key, phase, canonical(body), fingerprint(body)))  # fmt: skip
            state["reserved_cost"] = str(reservation)
            state["admissions"][phase] += 1
            self._audit(connection, state, "lease_reserved", lease=key, phase=phase)
            return lease

    @staticmethod
    def _read_lease(value, pinned):
        body = json.loads(value)
        if fingerprint(body) != pinned:
            raise RolloutError("lease receipt digest differs")
        return body

    def _lease_row(self, connection, lease):
        row = connection.execute(
            "SELECT value, digest, dispatched, outcome FROM leases WHERE id = ?", (lease.key,)
        ).fetchone()
        if row is None or self._read_lease(row[0], row[1]) != asdict(lease):
            raise RolloutError("unknown or modified application lease")
        return row

    @staticmethod
    def _read_outcome(raw):
        stored = json.loads(raw)
        pinned = stored.pop("outcome_sha256", None)
        if fingerprint(stored) != pinned:
            raise RolloutError("persisted outcome receipt digest differs")
        return {**stored, "outcome_sha256": pinned}

    def begin(self, lease: ApplicationLease, binding: RuntimeBinding) -> bool:
        """Claim the lease once immediately before the host chooses a configuration."""
        with self._transaction() as connection:
            state = self._load(connection)
            now = self._tick(connection, state)
            row = self._lease_row(connection, lease)
            if binding.snapshot() != self._artifact["binding"]:
                self._rollback(connection, state, "incompatible_runtime")
                return False
            if now is None or state["phase"] != lease.phase or row[2] or row[3] is not None:
                return False
            connection.execute("UPDATE leases SET dispatched = 1 WHERE id = ?", (lease.key,))
            self._audit(connection, state, "lease_claimed", lease=lease.key)
            return True

    def report(self, lease: ApplicationLease, outcome: MatchedOutcome) -> bool:
        with self._transaction() as connection:
            state = self._load(connection)
            now = self._tick(connection, state)
            row = self._lease_row(connection, lease)
            observed = asdict(outcome)
            if row[3] is not None:
                previous = self._read_outcome(row[3])
                if fingerprint(previous["observed"]) != fingerprint(observed):
                    raise RolloutError("an outcome was already recorded for this lease")
                return previous["passed"]
            if not row[2]:
                raise RolloutError("lease must be claimed before reporting outcomes")
            passed = (
                now is not None
                and now < timestamp(lease.expires_at)
                and outcome.matched_input_sha256 == lease.matched_input_sha256
                and outcome.baseline_config_sha256 == self._config["baseline_sha256"]
                and outcome.candidate_config_sha256 == self._config["candidate_sha256"]
                and outcome.scorer_sha256 == self._artifact["scorer_sha256"]
                and outcome.required_checks_passed is True
                and outcome.effects is not None
                and set(outcome.effects) <= set(self._artifact["allowed_effects"])
                and outcome.baseline.status == "completed"
                and outcome.baseline.quality_score is not None
                and outcome.baseline.quality_score >= self._outcome_limits["min_quality_score"]
                and outcome.baseline.latency_ms is not None
                and outcome.baseline.cost_known
                and outcome.baseline.cost_usd is not None
                and outcome.candidate.quality_score is not None
                and outcome.candidate.quality_score >= outcome.baseline.quality_score
                and canary_outcome_passes(outcome.candidate, self._outcome_limits)
                and outcome.candidate.latency_ms is not None
                and outcome.candidate.latency_ms <= outcome.baseline.latency_ms
            )
            stored = {"observed": observed, "passed": passed}
            stored["outcome_sha256"] = fingerprint(stored)
            connection.execute("UPDATE leases SET outcome = ? WHERE id = ?",
                               (canonical(stored), lease.key))  # fmt: skip
            self._audit(connection, state, "outcome_recorded", lease=lease.key, passed=passed,
                        outcome_sha256=stored["outcome_sha256"])  # fmt: skip
            if not passed:
                self._rollback(connection, state, "regression_or_missing_evidence")
            elif state["phase"] == lease.phase:
                self._seal(connection, state)
            return passed

    def _seal(self, connection, state):
        phase = state["phase"]
        maximum = (
            self._limits["shadow_attempts"]
            if phase == "shadow"
            else self._outcome_limits["max_admissions"]
        )
        rows = connection.execute(
            "SELECT id, outcome FROM leases WHERE phase = ? ORDER BY id", (phase,)
        ).fetchall()
        if len(rows) != maximum or not all(
            raw and self._read_outcome(raw)["passed"] for _, raw in rows
        ):
            return
        if phase == "shadow":
            state["shadow_sha256"] = fingerprint([[key, self._read_outcome(raw)["outcome_sha256"]]
                                                  for key, raw in rows])  # fmt: skip
            state["shadow_completed_at"] = state["last_time"]
            state["phase"] = "shadow_review"
            self._audit(connection, state, "shadow_requires_canary_review")
        else:
            state["phase"] = "canary_complete"
            self._audit(connection, state, "canary_complete_requires_review")

    def tick(self) -> str:
        with self._transaction() as connection:
            state = self._load(connection)
            self._tick(connection, state)
            if state["phase"] in _ACTIVE:
                # Persist the latest observed time even during idle periods.
                self._audit(connection, state, "clock_checked")
            return state["phase"]

    def rollback(self, reason: str) -> str:
        identifier(reason, "rollback reason")
        with self._transaction() as connection:
            state = self._load(connection)
            self._rollback(connection, state, reason)
        return self.baseline_configuration()

    def confirm_rollback(self, *, success: bool, configuration_sha256: str) -> bool:
        digest(configuration_sha256, "restored configuration")
        if type(success) is not bool:
            raise RolloutError("rollback result must be explicit")
        with self._transaction() as connection:
            state = self._load(connection)
            healthy = success and configuration_sha256 == self.baseline_configuration()
            if state["phase"] == "rolled_back":
                return healthy
            if state["phase"] != "rollback_pending":
                raise RolloutError("there is no application rollback to confirm")
            if healthy:
                state["phase"] = "rolled_back"
            self._audit(
                connection, state, "rollback_confirmed" if healthy else "rollback_retry_needed"
            )
            return healthy

    def export_evidence(self) -> dict[str, Any]:
        with self._transaction() as connection:
            state = self._load(connection)
            records = []
            previous = None
            for value, pinned in connection.execute("SELECT value, digest FROM audit ORDER BY seq"):
                body = json.loads(value)
                if fingerprint(body) != pinned or body["previous_sha256"] != previous:
                    raise RolloutError("rollout audit hash chain differs")
                records.append({**body, "receipt_sha256": pinned})
                previous = pinned
            leases = []
            for raw, pinned, dispatched, outcome in connection.execute(
                "SELECT value, digest, dispatched, outcome FROM leases ORDER BY id"
            ):
                lease = self._read_lease(raw, pinned)
                leases.append({**lease, "dispatched": bool(dispatched),
                               "outcome": self._read_outcome(outcome) if outcome is not None else None})  # fmt: skip
            return {
                "artifact_sha256": self._sha,
                "state": state,
                "audit": records,
                "leases": leases,
                "missing_outcomes": sum(lease["outcome"] is None for lease in leases),
            }
