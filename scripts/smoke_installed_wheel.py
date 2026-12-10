"""Exercise an installed wheel's evidence workflow outside the source checkout.

Run with the wheel environment's Python: python -I scripts/smoke_installed_wheel.py
--expected-version X.Y.Z. Only the synthetic example is read from the checkout.
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess  # nosec B404 - fixed Python argv, no shell
import sys
from email import message_from_string
from importlib.metadata import distribution, version
from pathlib import Path
from tempfile import TemporaryDirectory

import agentloop
from agentloop.interoperability.contracts import ImportReceipt, summarize_receipts
from agentloop.interoperability.validation import ImportValidationError, load_json_artifact
from agentloop.version import __version__


def require(condition: bool, message: str) -> None:
    if not condition:
        raise RuntimeError(message)


def read_json(path: Path) -> dict:
    return json.loads(path.read_text(encoding="utf-8"))


def smoke_offline_policy(work: Path) -> None:
    from agentloop.offline_policy import (
        FIXTURE_SCHEMA,
        freeze_offline_policy,
        freeze_offline_protocol,
    )

    protocol = freeze_offline_protocol(
        project="wheel-smoke",
        splits={"fit": {}, "validation": {}, "evaluation": {"group": ["case"]}},
        metric="gain_ms",
        scorer_sha256="0" * 64,
    )
    policy = freeze_offline_policy(protocol, policy_id="wheel-smoke", decisions={"case": "reuse"})
    evidence = {
        "schema": FIXTURE_SCHEMA,
        "protocol_hash": protocol["protocol_hash"],
        "rows": [
            {
                "case_id": "case",
                "group_id": "group",
                "eligible_actions": ["reuse"],
                "outcomes": {"reuse": 3},
            }
        ],
    }
    for label, payload in {"protocol": protocol, "policy": policy, "evidence": evidence}.items():
        (work / f"policy-{label}.json").write_text(json.dumps(payload), encoding="utf-8")
    launcher = Path(sys.executable).with_name("agentloop.exe" if os.name == "nt" else "agentloop")
    result = subprocess.run(  # nosec B603 - fixed installed launcher and synthetic artifact names
        [
            str(launcher),
            "policy",
            "evaluate",
            "--protocol",
            "policy-protocol.json",
            "--policy",
            "policy-policy.json",
            "--evidence",
            "policy-evidence.json",
        ],
        cwd=work,
        capture_output=True,
        encoding="utf-8",
        timeout=30,
        check=True,
    )
    report = json.loads(result.stdout)
    require(
        report["estimate"] == 3, "Offline policy fixture must evaluate through the installed CLI"
    )
    require(report["promotion_evidence"] is False, "Offline report must stay inactive")


def smoke(expected_version: str) -> None:
    require(sys.flags.isolated == 1, "Run this check with python -I")
    require(
        Path(agentloop.__file__).resolve().is_relative_to(Path(sys.prefix).resolve()),
        "AgentLoop must be installed in this environment, not imported from the checkout",
    )
    require(
        version("agentloop-profiler") == __version__ == expected_version,
        "Installed distribution and import versions must match the release",
    )
    package_metadata = distribution("agentloop-profiler").read_text("METADATA")
    require(package_metadata is not None, "Installed distribution metadata is missing")
    description = message_from_string(package_metadata).get_payload()
    require(isinstance(description, str) and bool(description.strip()), "Package README is missing")
    # Load the sibling validator after verifying installed package ownership.
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    from check_repo import local_link_target, readme_link_targets

    for target in readme_link_targets(description):
        require(
            local_link_target(Path("README.md"), target) is None,
            "Package README has a repository-relative link that breaks on PyPI: " + target,
        )
    example = Path(__file__).resolve().parents[1] / "examples" / "intervention_study.py"
    external_fixtures = Path(__file__).resolve().parents[1] / "tests" / "fixtures" / "external"
    artifact = load_json_artifact(external_fixtures, "expected/imported_receipts.json")
    receipts = [ImportReceipt.from_dict(payload) for payload in artifact.payload]
    inventory = summarize_receipts(receipts)
    require(inventory["without_native_traces"] == 2, "Missing native traces were lost")
    require(inventory["quality_indeterminate"] == 2, "Unknown external quality was promoted")
    invalid = receipts[1].to_dict()
    invalid["outcome"]["quality_pass"] = True
    try:
        ImportReceipt.from_dict(invalid)
    except ImportValidationError:
        pass
    else:
        raise RuntimeError("Positive external rewards must not imply quality pass")
    require(
        not any(name.split(".")[0] in {"harbor", "omnigent"} for name in sys.modules),
        "Core wheel smoke must not load external runtimes",
    )
    with TemporaryDirectory(prefix="agentloop-wheel-smoke-") as temporary:
        work = Path(temporary)
        env = {
            **os.environ,
            "AGENTLOOP_STORE_BACKEND": "sqlite",
            "AGENTLOOP_SQLITE_PATH": str(work / "evidence" / "ledger.db"),
        }

        def run(*args: str) -> None:
            subprocess.run(  # nosec B603 - fixed interpreter and synthetic local arguments
                [sys.executable, "-I", *args], cwd=work, env=env, check=True
            )

        def cli(*args: str) -> None:
            run("-c", "from agentloop.entrypoint import app; app()", *args)

        smoke_offline_policy(work)
        run(str(Path(__file__).resolve().parent / "smoke_guided_wheel.py"))
        # The coding-agent runners ship in the wheel and start without a checkout.
        for runner in ("agentloop.runners.codex", "agentloop.runners.claude_code"):
            run("-m", runner, "--help")

        fixture = external_fixtures / "harbor" / "atif_v18_multimodal.json"
        cli("harbor", "import-atif", str(fixture), "--out", "atif", "--synthetic")
        atif_trace = next((work / "atif" / "traces").glob("*.json"))
        cli("analyze", str(atif_trace), "--html", "atif.html", "--json-out", "atif-analysis.json")
        atif_report = read_json(work / "atif-analysis.json")["report"]
        require(atif_report["total_runtime_ms"] is None, "Missing ATIF latency became zero")
        require(atif_report["estimated_cost_usd"] is None, "Source counts became priced usage")
        require(
            atif_report["token_status"] == "external_reported", "External usage provenance lost"
        )
        require(
            "SYNTHETIC_REASONING_MUST_BE_OMITTED"
            not in (work / "atif.html").read_text(encoding="utf-8"),
            "Reasoning leaked into HTML",
        )

        cli("quickstart", "--out", "quickstart.json")
        cli("hermes", "export-plugin", "hermes-plugin")
        hermes_smoke = Path(__file__).resolve().parent / "smoke_hermes_plugin.py"
        subprocess.run(  # nosec B603 - own exported plugin, fixed interpreter, no shell
            [
                sys.executable,
                "-I",
                "-S",
                str(hermes_smoke),
                "--plugin",
                str(work / "hermes-plugin"),
                "--out",
                str(work / "hermes-traces"),
            ],
            cwd=work,
            check=True,
        )
        hermes_trace = next((work / "hermes-traces").glob("run_hermes_*.json"))
        cli(
            "analyze",
            str(hermes_trace),
            "--html",
            "hermes.html",
            "--json-out",
            "hermes-analysis.json",
        )
        require(
            read_json(work / "hermes-analysis.json")["report"]["model_call_count"] == 1,
            "Hermes native traces must analyze through the installed wheel",
        )
        cli("analyze", "quickstart.json", "--html", "analysis.html", "--json-out", "analysis.json")
        analysis = read_json(work / "analysis.json")
        require(bool(analysis["diagnosis"]["findings"]), "Quickstart must produce findings")
        require((work / "analysis.html").stat().st_size > 0, "HTML report must be nonempty")

        run(str(example), "--out", "evidence")
        cli(
            "study",
            "summarize",
            "evidence/study.json",
            "--out",
            "study.md",
            "--json-out",
            "study.json",
        )
        study = read_json(work / "study.json")
        comparison = study["comparisons"]["candidate"]
        require(comparison["pair_count"] == 6, "All six synthetic pairs must be retained")
        require(comparison["metrics"]["cost_usd"]["missing_count"] == 1, "Unknown cost was lost")

        outcomes = read_json(work / "evidence" / "outcomes.json")
        require(outcomes["configured_gates_passed_count"] == 5, "Quality failure was lost")
        for request in sorted((work / "evidence" / "requests").glob("*.json")):
            cli("intervention-create", str(request), "--out", "created.json")
            created = read_json(work / "created.json")
            cli("intervention-get", created["intervention_id"], "--out", "retrieved.json")
            original = read_json(
                work / "evidence" / "interventions" / f"{created['intervention_id']}.json"
            )
            require(created == original == read_json(work / "retrieved.json"), "Ledger changed")
        records = [read_json(path) for path in (work / "evidence" / "interventions").glob("*.json")]
        rejected = [record for record in records if not record["gates_passed"]]
        require(len(rejected) == 1, "Expected one retained rejected intervention")
        require(rejected[0]["measured"]["quality"]["passed"] is False, "Quality failure missing")
        require(rejected[0]["measured"]["deltas"]["cost_usd_delta"] is None, "Unknown cost missing")
    print(
        f"Installed wheel {expected_version}: quickstart, HTML, study, ledger, and policy smoke passed"
    )


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--expected-version", required=True)
    smoke(parser.parse_args().expected_version)
