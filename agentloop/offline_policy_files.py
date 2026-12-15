"""Bounded artifact loading shared by the offline policy front ends."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from agentloop.interoperability.validation import (
    ImportLimits,
    ImportValidationError,
    parse_json_bytes,
)
from agentloop.offline_policy import (
    FIXTURE_SCHEMA,
    LOG_SCHEMA,
    OfflinePolicyError,
    evaluate_logged_policy,
    replay_fixture_policy,
)

_LIMITS = ImportLimits()
_EVALUATORS = {FIXTURE_SCHEMA: replay_fixture_policy, LOG_SCHEMA: evaluate_logged_policy}


class PolicyArtifactError(OfflinePolicyError):
    def __init__(self, field: str, message: str) -> None:
        super().__init__(message)
        self.field = field


def _read_artifact(path: Path, field: str) -> dict[str, Any]:
    try:
        if not path.is_file():
            raise PolicyArtifactError(field, "Choose an existing regular JSON file.")
        with path.open("rb") as stream:
            payload = parse_json_bytes(stream.read(_LIMITS.max_json_bytes + 1), _LIMITS)
    except OSError:
        raise PolicyArtifactError(field, "Could not read the JSON file.") from None
    except ImportValidationError as error:
        raise PolicyArtifactError(field, str(error)) from None
    if not isinstance(payload, dict):
        raise PolicyArtifactError(field, "Expected a JSON object.")
    return payload


def evaluate_policy_files(protocol: Path, policy: Path, evidence: Path) -> dict[str, Any]:
    """Evaluate three caller-resolved artifact paths without changing them."""
    frozen = _read_artifact(protocol, "protocol")
    decision_table = _read_artifact(policy, "policy")
    observed = _read_artifact(evidence, "evidence")
    schema = observed.get("schema")
    if not isinstance(schema, str) or schema not in _EVALUATORS:
        raise PolicyArtifactError(
            "evidence", f"Evidence schema must be {FIXTURE_SCHEMA} or {LOG_SCHEMA}."
        )
    return _EVALUATORS[schema](frozen, decision_table, observed)
