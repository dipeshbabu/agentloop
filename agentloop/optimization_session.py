"""One resumable session from a baseline to a reviewable verdict (issue #437).

Each component already existed: findings, source receipts, the execution IR,
transformation passes, a bounded search, and acceptance contracts. A
developer still had to pick pass IDs, write pass requests and hand-write an
evaluate callback. A session does that from one host config:

1. **Freeze.** The config, source revision, workload, runner and pass versions
   are hashed into ``session.json``, with the tuning and held-out task
   manifests, before anything runs.
2. **Baseline.** Each tuning task runs once in a temporary worktree of the
   frozen revision, through the guided runner protocol (a JSON request on
   stdin, a native trace written to ``trace_path``).
3. **Bind.** Host-declared effects are attached to matching spans. Each
   finding is mapped to the registered passes that apply to its rule, with a
   request built from the finding's evidence and the host's pass settings.
   Unsupported findings and abstentions are kept, with reasons.
4. **Search.** The bounded search runs candidate combinations, each in its own
   worktree, on the tuning tasks, then judges the selection on held-out tasks
   against the frozen acceptance contract. The evaluator is built in.
5. **Report.** ``report.json`` and ``report.md`` hold the verdict, gates,
   uncertainty, every diff, receipts and how to apply or undo a change.
   Nothing is ever applied to the checkout.

New sessions reserve each search attempt before dispatch and keep its
outcome in ``journal.jsonl``. On resume, recorded outcomes are replayed in
order. A reservation without an outcome becomes an interrupted attempt with
unknown cost. Resuming refuses a changed config, a moved or edited source
revision, tampered candidates, or a broken journal.

The runner runs on this machine as this user, in temporary worktrees: they
are not a sandbox. Like ``execute_candidate``, it gets a minimal environment
plus the config's ``env``.
"""

from __future__ import annotations

import hashlib
import importlib.util
import json
import os
import re
import shutil
import sys
import tempfile
import threading
import time
from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager
from pathlib import Path
from typing import Any

from agentloop.acceptance import AcceptanceContract
from agentloop.experiment_artifacts import write_bytes_once
from agentloop.experiment_types import canonical, fingerprint
from agentloop.optimization_search import (
    AttemptContext,
    AttemptFailedError,
    Evaluator,
    Intervention,
    Objective,
    SearchBudget,
    SearchSpec,
    _AttemptIntegrityError,
    run_search,
)

CONFIG_SCHEMA = "agentloop.session_config/v1"
SESSION_SCHEMA = "agentloop.optimization_session/v1"
STATES = ("frozen", "baseline_captured", "candidates_bound", "searched", "reported")
DISPATCH_ACCOUNTING = "write_ahead/v1"
_JOURNAL_START = "0" * 64
OBJECTIVES = {"runtime_ms", "cost_usd"}
_CONFIG_KEYS = {
    "schema", "repo", "workload", "tuning", "held_out", "runner", "objective", "effects",
    "passes", "acceptance", "budget", "timeout_s", "env", "inherit_env", "seed", "scorers",
}  # fmt: skip
_SCORER_NAME = re.compile(r"^[A-Za-z_][A-Za-z0-9_]{0,63}$")


class SessionError(ValueError):
    """The session can't start or continue; nothing further was run."""


class _SessionJournalError(SessionError, _AttemptIntegrityError):
    """The search must stop before evaluating any more attempts."""


# Small helpers --------------------------------------------------------------------------


def _canonical(value: Any) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def _sha(value: Any) -> str:
    data = value if isinstance(value, bytes) else _canonical(value).encode("utf-8")
    return hashlib.sha256(data).hexdigest()


def _write_atomic(path: Path, value: Any) -> None:
    """Write JSON so a crash leaves either the old file or the new one."""
    path.parent.mkdir(parents=True, exist_ok=True)
    handle, temporary = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.")
    try:
        with os.fdopen(handle, "w", encoding="utf-8", newline="\n") as stream:
            json.dump(value, stream, indent=2, sort_keys=True, default=str)
            stream.write("\n")
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
    except BaseException:
        Path(temporary).unlink(missing_ok=True)
        raise


def _read(path: Path) -> Any:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as error:
        raise SessionError(f"cannot read {path.name} ({type(error).__name__})") from None


@contextmanager
def _session_lock(root: Path) -> Iterator[None]:
    """Serialize session writers with a lock released when the process exits."""
    try:
        stream = (root / "session.lock").open("a+b")
    except OSError as error:
        raise SessionError(f"cannot open the session lock ({type(error).__name__})") from None
    with stream:
        try:
            stream.seek(0)
            if sys.platform == "win32":
                import msvcrt

                msvcrt.locking(stream.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl

                fcntl.flock(stream.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            raise SessionError(
                "the session is already running or its lock is unavailable"
            ) from None
        yield


def _dispatch_record(
    plan_id: str, index: int, key: Mapping[str, Any] | None, previous: str
) -> dict[str, Any]:
    body = {"plan_id": plan_id, "index": index, "key": key, "previous_sha256": previous}
    return {**body, "sha256": _sha(body)}


def _interrupted_attempt(key: Mapping[str, Any], cost: float | None = None) -> dict[str, Any]:
    reason = "the reserved runner attempt was interrupted before its outcome was recorded"
    result = {"status": "failed", "reason": reason, "cost_usd": cost}
    return {"key": key, "result": result, "status": "interrupted"}


def _git(args: list[str], cwd: Path) -> str:
    from agentloop.transformations import _git as run_git

    completed = run_git(args, cwd)
    if completed.returncode != 0:
        raise SessionError(f"git {' '.join(args[:2])} failed: {completed.stderr.strip()[:200]}")
    return completed.stdout


# Config ---------------------------------------------------------------------------------


def load_config(path: str | os.PathLike[str]) -> tuple[dict[str, Any], Path]:
    """Read and validate a session config; paths in it are relative to its folder."""

    config_path = Path(path).resolve()
    config = _read(config_path)
    base = config_path.parent
    if not isinstance(config, dict) or config.get("schema") != CONFIG_SCHEMA:
        raise SessionError(f"config schema must be {CONFIG_SCHEMA}")
    unknown = set(config) - _CONFIG_KEYS
    if unknown:
        raise SessionError(f"unknown config fields: {sorted(unknown)}")
    for key in ("repo", "workload", "tuning", "held_out", "runner", "acceptance"):
        if key not in config:
            raise SessionError(f"config needs {key!r}")
    runner = config["runner"]
    if (
        not isinstance(runner, list)
        or not runner
        or not all(isinstance(part, str) and part for part in runner)
    ):
        raise SessionError("runner must be a non-empty argv list of strings")
    scorers = _scorer_files(config.get("scorers", {}), base)
    try:
        workload = _read_workload(base / config["workload"], scorers)
    except ValueError as error:
        raise SessionError(f"workload: {error}") from None
    ids = [task["id"] for task in workload["tasks"]]
    for key in ("tuning", "held_out"):
        chosen = config[key]
        if not isinstance(chosen, list) or not chosen or len(set(chosen)) != len(chosen):
            raise SessionError(f"{key} must list unique task ids")
        missing = set(chosen) - set(ids)
        if missing:
            raise SessionError(f"{key} names tasks not in the workload: {sorted(missing)}")
    if set(config["tuning"]) & set(config["held_out"]):
        raise SessionError("a task can't be both a tuning and a held-out task")
    workflows = _workflow_split(workload, config["tuning"], config["held_out"])
    if config.get("objective", "runtime_ms") not in OBJECTIVES:
        raise SessionError(f"objective must be one of {sorted(OBJECTIVES)}")
    effects = config.get("effects", {})
    if not isinstance(effects, dict) or not all(
        isinstance(key, str) and ":" in key and isinstance(value, dict)
        for key, value in effects.items()
    ):
        raise SessionError("effects maps 'path:qualname' to an effect declaration")
    if not isinstance(config.get("passes", {}), dict):
        raise SessionError("passes maps pass ids to their host settings")
    timeout = config.get("timeout_s", 120)
    if isinstance(timeout, bool) or not isinstance(timeout, int | float) or not 0 < timeout <= 3600:
        raise SessionError("timeout_s must be from 0 to 3600 seconds")
    try:
        acceptance = AcceptanceContract(**config["acceptance"])
        SearchBudget(**config.get("budget", {}))
    except (TypeError, ValueError) as error:
        raise SessionError(f"acceptance or budget: {error}") from None
    if workflows:
        from agentloop.workflow_contract import REQUIRED_CHECK

        checks = list(acceptance.required_checks)
        if REQUIRED_CHECK not in checks:
            checks.append(REQUIRED_CHECK)
        config["acceptance"] = {
            **config["acceptance"],
            "min_quality": acceptance.min_quality if acceptance.min_quality is not None else 1.0,
            "required_checks": checks,
            "required_baseline_checks": list(
                dict.fromkeys((*acceptance.required_baseline_checks, REQUIRED_CHECK))
            ),
        }
    repo = (base / config["repo"]).resolve()
    if not (repo / ".git").exists():
        raise SessionError("repo must be a git checkout")
    return {**config, "_workload": workload}, repo


def _scorer_files(declared: Any, base: Path) -> dict[str, Path]:
    """Host scorer modules: ``{"name": "path/to/scorers.py"}``, relative to the config."""
    if not isinstance(declared, dict):
        raise SessionError("scorers maps module names to Python files")
    files = {}
    for name, relative in declared.items():
        if not isinstance(name, str) or not _SCORER_NAME.match(name):
            raise SessionError(f"scorer module name {name!r} must be a Python identifier")
        path = (base / str(relative)).resolve() if isinstance(relative, str) else None
        if path is None or path.suffix != ".py" or not path.is_file():
            raise SessionError(f"scorer module {name!r} must name an existing .py file")
        files[name] = path
    return files


def _read_workload(path: Path, scorers: Mapping[str, Path]) -> dict[str, Any]:
    """The workload; tasks may use ``{"type": "custom", "callable": "module:function"}``
    only for a module declared under ``scorers``."""
    import copy

    from agentloop.improvement_capture import load_json, validate_workload
    from agentloop.workflow_contract import validate_contract

    raw = load_json(path)
    custom: dict[int, dict[str, Any]] = {}
    checked = copy.deepcopy(raw)
    for index, task in enumerate(checked.get("tasks") or [] if isinstance(checked, dict) else []):
        scorer = task.get("scorer") if isinstance(task, dict) else None
        if isinstance(scorer, dict) and scorer.get("type") == "custom":
            target = scorer.get("callable")
            module, _, function = target.partition(":") if isinstance(target, str) else ("", "", "")
            version = scorer.get("checks_version")
            keys = {"type", "callable", "checks_version"}
            if type(version) is int and version == 2:
                keys |= {"observer", "contract"}
            if module not in scorers or not function.isidentifier() or set(scorer) - keys:
                raise ValueError(
                    f"task {task.get('id')!r} uses a custom scorer that isn't a declared "
                    "'module:function'"
                )
            if "checks_version" in scorer and (type(version) is not int or version not in (1, 2)):
                raise ValueError(f"task {task.get('id')!r} uses an unsupported checks_version")
            if version == 2:
                observer = scorer.get("observer")
                owner, _, name = (
                    observer.partition(":") if isinstance(observer, str) else ("", "", "")
                )
                if owner not in scorers or not name.isidentifier() or observer == target:
                    raise ValueError(f"task {task.get('id')!r} needs a separate declared observer")
                scorer["contract"] = validate_contract(scorer.get("contract"))
            custom[index] = dict(scorer)
            task["scorer"] = {"type": "exact_match"}  # validated as built-in, restored below
    workload = validate_workload(checked)
    for index, scorer in custom.items():
        workload["tasks"][index]["scorer"] = scorer
    return workload


def _workflow_split(workload, tuning, held_out) -> bool:
    tasks = {task["id"]: task for task in workload["tasks"]}
    phases = [[tasks[name] for name in chosen] for chosen in (tuning, held_out)]
    checked = [
        task.get("scorer", {}).get("checks_version") == 2 for group in phases for task in group
    ]
    if not any(checked):
        return False
    if not all(checked):
        raise SessionError("use workflow checks for every selected task in a stateful session")
    tuning_tasks, held_out_tasks = phases
    for key, title in (
        (lambda task: fingerprint(task["input"]), "task inputs"),
        (lambda task: task["scorer"]["contract"]["group"], "scenario groups"),
    ):
        if {key(task) for task in tuning_tasks} & {key(task) for task in held_out_tasks}:
            raise SessionError(f"stateful tuning and held-out {title} overlap")
    return True


def _host_callable(frozen: Mapping[str, Any], target: str):
    """Load a module from its frozen source bytes, bypassing bytecode and import caches."""
    module_name, _, function = target.partition(":")
    declared = frozen["scorers"][module_name]
    path = Path(declared["path"])
    data = path.read_bytes() if path.is_file() else b""
    if hashlib.sha256(data).hexdigest() != declared["sha256"]:
        raise SessionError(f"scorer module {module_name} changed after the session was frozen")
    spec = importlib.util.spec_from_file_location(f"agentloop_session_scorer_{module_name}", path)
    if spec is None or spec.loader is None:
        raise SessionError(f"cannot load scorer module {module_name}")
    module = importlib.util.module_from_spec(spec)
    # Execute the source bytes already checked against the frozen plan.
    exec(compile(data, str(path), "exec"), module.__dict__)  # nosec B102 - trusted host scorer
    return getattr(module, function)


def _host_score(
    frozen: Mapping[str, Any], output: Any, task: Mapping[str, Any], *, checkout: Path | None = None
) -> dict:
    """Run the frozen host output scorer, including legacy workflow checks."""
    target = task["scorer"]["callable"]
    scorer = _host_callable(frozen, target)
    uses_checks = task["scorer"].get("checks_version") == 1
    if uses_checks and checkout is None:
        raise SessionError("workflow checks need the runner checkout")
    raw = scorer(output, dict(task), checkout) if uses_checks else scorer(output, dict(task))
    score = raw.get("score") if isinstance(raw, dict) else raw
    if isinstance(score, bool) or not isinstance(score, int | float) or not 0 <= score <= 1:
        raise SessionError(f"scorer {target} must return a score from 0 to 1")
    result: dict[str, Any] = {"score": float(score), "passed": score >= 1.0,
                             "detail": str(raw.get("detail", "")) if isinstance(raw, dict) else ""}  # fmt: skip
    if uses_checks:
        checks = raw.get("checks", {}) if isinstance(raw, dict) else {}
        if not isinstance(checks, dict) or not all(
            isinstance(name, str)
            and name.strip()
            and name != "completed"
            and (passed is None or type(passed) is bool)
            for name, passed in checks.items()
        ):
            raise SessionError(
                "workflow checks must map nonempty names to true, false or null; "
                "'completed' is reserved for the runner"
            )
        result["checks"] = {name: passed for name, passed in checks.items() if passed is not None}
    return result


def _observe_workflow(frozen, task, checkout, phase, attempt):
    from copy import deepcopy

    from agentloop.workflow_contract import capture_observation

    try:
        observer = _host_callable(frozen, task["scorer"]["observer"])
        return capture_observation(observer(phase, deepcopy(task), checkout, attempt), phase=phase)
    except Exception as error:  # noqa: BLE001 - preserve missing evidence and retain the attempt
        return {"error": type(error).__name__}


def _runner_argv(runner: list[str]) -> list[str]:
    # "{python}" stands for the interpreter running AgentLoop, so a config can
    # name a Python runner portably.
    return [sys.executable if part == "{python}" else part for part in runner]


# Session --------------------------------------------------------------------------------

#: The fields an approval covers: what will run, on what, with what limits, and where.
PLAN_FIELDS = (
    "config_sha256", "repo", "source_revision", "workload_sha256", "runner_sha256",
    "pass_versions", "manifest_sha256", "scorers", "out", "reserve_held_out_attempts",
    "dispatch_accounting",
    "workflow_checker_sha256",
)  # fmt: skip


def _freeze(config_path: str | os.PathLike[str], root: Path) -> dict[str, Any]:
    """Everything a session freezes, and the plan id an approval must match."""
    from agentloop.transformations import default_registry

    config, repo = load_config(config_path)
    workload = config.pop("_workload")
    head = _git(["rev-parse", "HEAD"], repo).strip()
    tasks = {task["id"]: task for task in workload["tasks"]}
    manifest = {
        key: [{"id": task_id, "input_sha256": fingerprint(tasks[task_id]["input"])}
              for task_id in config[key]]
        for key in ("tuning", "held_out")
    }  # fmt: skip
    frozen = {
        "schema": SESSION_SCHEMA,
        "config": config,
        "config_sha256": _sha(config),
        "repo": str(repo),
        "source_revision": head,
        "workload": workload,
        "workload_sha256": _sha(workload),
        "runner_sha256": _sha(config["runner"]),
        "pass_versions": {c["id"]: c["version"] for c in default_registry().contracts()},
        "manifest": manifest,
        "manifest_sha256": _sha(manifest),
        "out": str(root),
        "reserve_held_out_attempts": True,
        "dispatch_accounting": DISPATCH_ACCOUNTING,
    }
    declared = _scorer_files(config.get("scorers", {}), Path(config_path).resolve().parent)
    if declared:  # only sessions with host scorers carry them, so older plan ids still hold
        frozen["scorers"] = {
            name: {"path": str(path), "sha256": hashlib.sha256(path.read_bytes()).hexdigest()}
            for name, path in declared.items()
        }
    if _workflow_split(workload, config["tuning"], config["held_out"]):
        from agentloop.workflow_contract import checker_sha256

        frozen["workflow_checker_sha256"] = checker_sha256()
    frozen["plan_id"] = _sha({key: frozen[key] for key in PLAN_FIELDS if key in frozen})
    return frozen


class Session:
    """A session directory: frozen state, attempt journal, artifacts and report."""

    def __init__(self, root: Path) -> None:
        self.root = root
        self.state_path = root / "session.json"
        self.journal_path = root / "journal.jsonl"
        self.dispatch_path = root / "dispatch.json"

    # Freezing ----------------------------------------------------------------------

    @classmethod
    def create(
        cls,
        config_path: str | os.PathLike[str],
        root: str | os.PathLike[str],
        *,
        approval: str | None = None,
    ) -> Session:
        """Freeze a new session. With ``approval``, it must be the current plan's id."""
        root = Path(root).resolve()
        if root.exists() and any(path.name != "session.lock" for path in root.iterdir()):
            raise SessionError(f"{root} is not empty; resume it, or choose a new directory")
        frozen = _freeze(config_path, root)
        if approval is not None and approval != frozen["plan_id"]:
            raise SessionError(
                f"the approval {approval[:16]}… doesn't match the current plan "
                f"{frozen['plan_id'][:16]}…; the config, checkout, runner, budget or output "
                "changed since it was approved. Review the plan again"
            )
        root.mkdir(parents=True, exist_ok=True)
        session = cls(root)
        with _session_lock(root):
            if any(path.name != "session.lock" for path in root.iterdir()):
                raise SessionError(f"{root} is not empty; resume it, or choose a new directory")
            session.journal_path.touch()
            _write_atomic(
                session.dispatch_path, _dispatch_record(frozen["plan_id"], -1, None, _JOURNAL_START)
            )
            _write_atomic(session.state_path, {"frozen": frozen, "state": "frozen", "history": []})
        return session

    @classmethod
    def open(cls, root: str | os.PathLike[str]) -> Session:
        session = cls(Path(root).resolve())
        if not session.state_path.is_file():
            raise SessionError(f"{root} has no session.json")
        session.verify()
        return session

    def data(self) -> dict[str, Any]:
        return _read(self.state_path)

    def _advance(self, state: str, **extra: Any) -> None:
        data = self.data()
        data["history"].append({"state": state, "at": time.time()})
        data.update(state=state, **extra)
        _write_atomic(self.state_path, data)

    # Integrity ---------------------------------------------------------------------

    def verify(self, *, check_revision: bool = True) -> dict[str, Any]:
        """Check the frozen state, journal chain and candidates; raise on tampering.

        ``check_revision`` also requires the checkout to be at the frozen
        commit, which running and resuming need. A finished session's records
        stay valid after the checkout moves on, for example once its
        recommendation is applied and committed.
        """
        data = self.data()
        frozen = data.get("frozen") or {}
        if frozen.get("schema") != SESSION_SCHEMA:
            raise SessionError("not an optimization session")
        for key, field in (("config", "config_sha256"), ("workload", "workload_sha256"),
                           ("manifest", "manifest_sha256")):  # fmt: skip
            if _sha(frozen.get(key)) != frozen.get(field):
                raise SessionError(f"the frozen {key} was changed after the session started")
        if "plan_id" in frozen and frozen["plan_id"] != _sha(
            {key: frozen[key] for key in PLAN_FIELDS if key in frozen}
        ):
            raise SessionError("the frozen plan was changed after the session started")
        if data.get("search_sha256") is not None:
            search_path = self.root / "search.json"
            if search_path.is_file():
                if _sha(_read(search_path)) != data["search_sha256"]:
                    raise SessionError("the completed search report was changed")
            elif data["state"] == "reported":
                raise SessionError("the completed search report is missing")
        if check_revision and "workflow_checker_sha256" in frozen:
            from agentloop.workflow_contract import checker_sha256

            if checker_sha256() != frozen["workflow_checker_sha256"]:
                raise SessionError(
                    "the installed workflow checker changed after the plan was frozen"
                )
        repo = Path(frozen["repo"])
        if (
            check_revision
            and _git(["rev-parse", "HEAD"], repo).strip() != frozen["source_revision"]
        ):
            raise SessionError(
                "the checkout moved from the frozen source revision; start a new session"
            )
        entries, pending = self._search_records(frozen)
        for name, candidate in {**self._candidates(), **self._candidates("shadow")}.items():
            if _sha(_strip(candidate)) != candidate.get("_session_sha256"):
                raise SessionError(f"candidate {name} was changed after it was proposed")
        return {"state": data["state"], "attempts": len(entries) + (pending is not None)}

    def _journal(self) -> list[dict[str, Any]]:
        entries: list[dict[str, Any]] = []
        previous = _JOURNAL_START
        text = self.journal_path.read_text(encoding="utf-8") if self.journal_path.exists() else ""
        for number, line in enumerate(text.splitlines(), start=1):
            if not line.strip():
                continue
            try:
                entry = json.loads(line)
            except ValueError:
                raise SessionError(f"journal line {number} is not JSON") from None
            if not isinstance(entry, dict):
                raise SessionError(f"journal line {number} is not an object")
            body = {key: value for key, value in entry.items() if key != "entry_sha256"}
            if (
                body.get("index") != len(entries)
                or body.get("previous_sha256") != previous
                or _sha(body) != entry.get("entry_sha256")
            ):
                raise SessionError(f"journal line {number} was changed or reordered")
            previous = entry["entry_sha256"]
            entries.append(entry)
        return entries

    def _append(self, record: dict[str, Any], entries: list[dict[str, Any]]) -> None:
        body = {
            **record,
            "index": len(entries),
            "previous_sha256": entries[-1]["entry_sha256"] if entries else _JOURNAL_START,
        }
        entry = {**body, "entry_sha256": _sha(body)}
        try:
            with self.journal_path.open("a", encoding="utf-8", newline="\n") as stream:
                stream.write(_canonical(entry) + "\n")
                stream.flush()
                os.fsync(stream.fileno())
        except OSError as error:
            raise _SessionJournalError(
                f"cannot save the attempt outcome ({type(error).__name__})"
            ) from None
        entries.append(entry)

    def _reserve(
        self, frozen: Mapping[str, Any], entries: list[dict[str, Any]], key: Mapping[str, Any]
    ) -> None:
        previous = entries[-1]["entry_sha256"] if entries else _JOURNAL_START
        try:
            _write_atomic(
                self.dispatch_path, _dispatch_record(frozen["plan_id"], len(entries), key, previous)
            )
        except OSError as error:
            raise _SessionJournalError(
                f"cannot reserve the search attempt ({type(error).__name__})"
            ) from None

    def _search_records(
        self, frozen: Mapping[str, Any]
    ) -> tuple[list[dict[str, Any]], dict[str, Any] | None]:
        accounting = frozen.get("dispatch_accounting")
        if accounting is None:
            return self._journal(), None
        if accounting != DISPATCH_ACCOUNTING:
            raise SessionError("unsupported session dispatch accounting")
        if not self.journal_path.is_file():
            raise SessionError("the search attempt journal is missing")
        # A status reader can overlap a writer. Read the journal between two
        # matching dispatch snapshots before judging their relationship.
        for _ in range(3):
            dispatch = _read(self.dispatch_path)
            entries = self._journal()
            if dispatch == _read(self.dispatch_path):
                break
        else:
            raise SessionError("the search journal changed while reading it; retry status")
        if not isinstance(dispatch, dict):
            raise SessionError("the search dispatch record is invalid")
        index = dispatch.get("index")
        key = dispatch.get("key")
        if type(index) is int and index == len(entries) and isinstance(key, dict):
            previous = entries[-1]["entry_sha256"] if entries else _JOURNAL_START
            if dispatch == _dispatch_record(frozen["plan_id"], index, key, previous):
                return entries, key
        if type(index) is int and index == len(entries) - 1:
            last: dict[str, Any] = (
                entries[-1] if entries else {"key": None, "previous_sha256": _JOURNAL_START}
            )
            if dispatch == _dispatch_record(
                frozen["plan_id"], index, last.get("key"), last["previous_sha256"]
            ):
                return entries, None
        raise SessionError("the search dispatch record changed or does not match the journal")

    def _candidates(self, folder: str = "candidates") -> dict[str, dict[str, Any]]:
        path = self.root / folder
        if not path.is_dir():
            return {}
        return {item.stem: _read(item) for item in sorted(path.glob("*.json"))}

    # Running -----------------------------------------------------------------------

    def run(
        self,
        *,
        cancel: threading.Event | None = None,
        progress: Callable[[str], None] | None = None,
    ) -> dict[str, Any]:
        """Advance the session as far as it goes; returns the report when it gets there."""
        with _session_lock(self.root):
            self.verify(check_revision=self.data()["state"] != "reported")
            return self._run(cancel=cancel, progress=progress)

    def _run(
        self,
        *,
        cancel: threading.Event | None,
        progress: Callable[[str], None] | None,
    ) -> dict[str, Any]:
        notify = progress or (lambda message: None)
        data = self.data()
        frozen = data["frozen"]
        repo = Path(frozen["repo"])
        status_before = _git(["status", "--porcelain=v1", "--untracked-files=all"], repo)
        workspace = _Workspaces(repo, frozen)
        try:
            if data["state"] == "searched" and not (self.root / "search.json").is_file():
                # Interrupted between finishing the search and saving it: the
                # journal replays every attempt, so search again from it.
                self._advance("candidates_bound", last_stop="search_not_saved")
            if self.data()["state"] == "frozen":
                notify("Capturing the baseline on the tuning tasks")
                try:
                    baseline = self._baseline(workspace, cancel)
                except KeyboardInterrupt:
                    # A cancelled baseline run: nothing is recorded, so resuming
                    # captures the baseline again from the start.
                    if cancel is None or not cancel.is_set():
                        raise
                    self._advance("frozen", last_stop="cancelled")
                    return {"status": "interrupted", "resume": str(self.root)}
                self._advance("baseline_captured", baseline=baseline)
            if self.data()["state"] == "baseline_captured":
                notify("Mapping findings to transformation passes")
                bindings = self._bind(workspace)
                self._advance("candidates_bound", bindings=bindings)
            if self.data()["state"] == "candidates_bound":
                notify("Searching candidate combinations")
                search = self._search(workspace, cancel)
                if search["stop_reason"] in {"cancelled", "interrupted"}:
                    try:
                        encoded = canonical(search).encode("utf-8")
                        digest = _sha(encoded)
                        relative = f"checkpoints/{digest}.json"
                        write_bytes_once(self.root, relative, encoded + b"\n")
                    except (OSError, ValueError):
                        raise SessionError(
                            "could not save the interrupted search checkpoint"
                        ) from None
                    checkpoint = {"path": relative, "sha256": digest}
                    self._advance(
                        "candidates_bound",
                        last_stop=search["stop_reason"],
                        last_search_checkpoint=checkpoint,
                    )
                    return {
                        "status": "interrupted",
                        "resume": str(self.root),
                        "search_checkpoint": checkpoint,
                    }
                _write_atomic(self.root / "search.json", search)
                self._advance("searched", search_sha256=_sha(search))
            notify("Writing the report")
            status_after = _git(["status", "--porcelain=v1", "--untracked-files=all"], repo)
            report = self._report(checkout_unchanged=status_after == status_before)
            self._advance("reported")
            return report
        finally:
            workspace.close()

    def _baseline(
        self, workspace: _Workspaces, cancel: threading.Event | None
    ) -> list[dict[str, Any]]:
        frozen = self.data()["frozen"]
        tasks = {task["id"]: task for task in frozen["workload"]["tasks"]}
        rows = []
        for task_id in frozen["config"]["tuning"]:
            result = workspace.run_task((), tasks[task_id], cancel=cancel, label="baseline")
            if result["status"] == "interrupted":
                self._advance(
                    "frozen", last_workflow_cancellation={"task": task_id, **result["result"]}
                )
                raise KeyboardInterrupt
            if result.get("trace_file"):
                kept = self.root / "baseline" / f"{task_id}.json"
                kept.parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(result["trace_file"], kept)
                result["trace_file"] = kept.relative_to(self.root).as_posix()
                result["trace_sha256"] = _sha(kept.read_bytes())
            rows.append({"task": task_id, **result})
        if not any(row["status"] == "ok" for row in rows):
            raise SessionError("no baseline task completed; check the runner and the workload")
        return rows

    def _bind(self, workspace: _Workspaces) -> list[dict[str, Any]]:
        from agentloop.findings import build_diagnosis
        from agentloop.tracer import AgentTrace
        from agentloop.transformations import default_registry, propose

        data = self.data()
        config = data["frozen"]["config"]
        registry = default_registry()
        specs = [registry.get(name) for name in sorted(data["frozen"]["pass_versions"])]
        bindings: list[dict[str, Any]] = []
        seen: dict[str, str] = {}
        folder = self.root / "candidates"
        folder.mkdir(exist_ok=True)
        checkout = workspace.checkout(())
        for row in data["baseline"]:
            if row["status"] != "ok":
                continue
            trace = AgentTrace.from_json(self.root / row["trace_file"])
            declared = _declare_effects(trace, config.get("effects", {}))
            for finding in build_diagnosis(trace).get("findings", []):
                summary = {
                    "finding_id": finding["finding_id"],
                    "rule_id": finding["rule_id"],
                    "title": finding["title"],
                    "task": row["task"],
                }
                passes = [spec for spec in specs if finding["rule_id"] in spec.applies_to]
                if not passes:
                    bindings.append({**summary, "status": "unsupported",
                                     "reasons": ["no registered pass applies to this finding"]})  # fmt: skip
                    continue
                for spec in passes:
                    for request in _requests(spec.pass_id, finding, config, trace):
                        if request is None:
                            reason = (f"the config declares no {spec.pass_id} stage for the "
                                      "finding's calls"
                                      if (config.get("passes") or {}).get(spec.pass_id)
                                      else f"the config has no settings for {spec.pass_id}")  # fmt: skip
                            bindings.append({**summary, "pass": spec.pass_id, "status": "abstained",
                                             "reasons": [reason]})  # fmt: skip
                            continue
                        if spec.pass_id.startswith("retry."):
                            request = {**request, "completed": _completed(row, config)}
                        candidate = propose(registry, spec.pass_id, request, repo=checkout,
                                            trace=trace)  # fmt: skip
                        entry = {**summary, "pass": spec.pass_id, "request": request,
                                 "effects_declared_by_host": declared}  # fmt: skip
                        if candidate["status"] != "proposed":
                            bindings.append({**entry, "status": "abstained",
                                             "reasons": candidate.get("reasons", [])})  # fmt: skip
                            continue
                        change = _sha(
                            [c["after_sha256"] for c in candidate["changes"]]
                            + [c["path"] for c in candidate["changes"]]
                        )
                        shadow = (candidate.get("evidence") or {}).get("mode") == "shadow"
                        if change not in seen:
                            count = sum(1 for v in seen.values() if v.startswith("s") == shadow)
                            name = f"{'s' if shadow else 'c'}{count + 1}"
                            seen[change] = name
                            stored = {**candidate, "_session_name": name}
                            stored["_session_sha256"] = _sha(_strip(stored))
                            target = self.root / "shadow" if shadow else folder
                            target.mkdir(exist_ok=True)
                            _write_atomic(target / f"{name}.json", stored)
                        bindings.append({**entry, "status": "shadow" if shadow else "proposed",
                                         "candidate": seen[change],
                                         "receipt_sha256": candidate["receipt_sha256"]})  # fmt: skip
        return _grouped(bindings)

    def _search(self, workspace: _Workspaces, cancel: threading.Event | None) -> dict[str, Any]:
        from agentloop.transformations import conflicts

        data = self.data()
        frozen = data["frozen"]
        config = frozen["config"]
        journal, pending = self._search_records(frozen)
        durable = frozen.get("dispatch_accounting") == DISPATCH_ACCOUNTING
        candidates = self._candidates()
        if not candidates:
            if journal or pending is not None:
                raise SessionError("candidate receipts are missing from a started search")
            return {"stop_reason": None, "decision": {"status": "no_candidates",
                    "reason": "no finding produced an eligible candidate",
                    "recommendation": None}, "attempts": []}  # fmt: skip
        names = list(candidates)
        by_receipt = {candidates[name]["receipt_sha256"]: name for name in names}
        clashes: dict[str, set[str]] = {name: set() for name in names}
        for pair in conflicts([candidates[name] for name in names]):
            a, b = (by_receipt[receipt] for receipt in pair["candidates"])
            clashes[a].add(b)
            clashes[b].add(a)
        # Each candidate carries whole files, so two that edit the same file
        # can't be combined without one overwriting the other.
        files = {name: {c["path"] for c in candidates[name]["changes"]} for name in names}
        for index, a in enumerate(names):
            for b in names[index + 1 :]:
                if files[a] & files[b]:
                    clashes[a].add(b)
                    clashes[b].add(a)
        objective = config.get("objective", "runtime_ms")
        objectives = [Objective(objective, "min")]
        if objective != "cost_usd":
            objectives.append(Objective("cost_usd", "min"))
        spec = SearchSpec(
            interventions=[Intervention(name, frozenset(clashes[name])) for name in names],
            tuning_cases=config["tuning"],
            held_out_cases=config["held_out"],
            objectives=objectives,
            budget=SearchBudget(**config.get("budget", {})),
            acceptance=AcceptanceContract(**config["acceptance"]),
            seed=config.get("seed", 0),
            # Recorded attempts must follow the policy in use when the session was frozen.
            reserve_held_out_attempts=frozen.get("reserve_held_out_attempts", False),
        )
        tasks = {task["id"]: task for task in frozen["workload"]["tasks"]}
        if len(journal) + (pending is not None) > spec.budget.max_attempts:
            raise SessionError("the search journal exceeds the frozen attempt budget")
        if pending is not None:
            self._append(_interrupted_attempt(pending), journal)
        recorded_count = len(journal)
        position = 0

        def run(combo: tuple[str, ...], case: str, context: AttemptContext) -> Mapping[str, Any]:
            nonlocal position
            index = position
            position += 1
            key = {"interventions": list(combo), "case": case}
            if index < recorded_count:
                recorded = journal[index]
                if recorded["key"] != key:
                    raise _SessionJournalError(
                        f"journal entry {index} was {recorded['key']}, but the search asked for "
                        f"{key}; the session can't be resumed"
                    )
                if recorded.get("trace_file"):
                    trace = self.root / recorded["trace_file"]
                    try:
                        digest = _sha(trace.read_bytes())
                    except OSError:
                        digest = None
                    if digest is None or digest != recorded["trace_sha256"]:
                        raise _SessionJournalError(f"the trace of journal entry {index} changed")
                return _replayed(recorded["result"])
            if context.cancel.is_set():
                raise KeyboardInterrupt
            if durable:
                self._reserve(frozen, journal, key)
            try:
                outcome = workspace.run_task(
                    combo,
                    tasks[case],
                    cancel=context.cancel,
                    timeout=min(config.get("timeout_s", 120), max(context.remaining_s(), 0.01)),
                    label=f"attempt {index}",
                    candidates=candidates,
                )
            except KeyboardInterrupt:
                if durable:
                    self._append(_interrupted_attempt(key), journal)
                raise
            except Exception as error:  # noqa: BLE001 - preserve unexpected runner failures
                if not durable:
                    raise
                reason = f"{type(error).__name__}: {error}"[:500]
                outcome = {
                    "status": "failed",
                    "result": {"status": "failed", "reason": reason, "cost_usd": None},
                }
            record = {"key": key, "result": outcome["result"], "status": outcome["status"]}
            if durable and context.cancel.is_set():
                record = _interrupted_attempt(key, outcome["result"].get("cost_usd"))
                if "receipt" in outcome["result"]:
                    record["result"]["receipt"] = outcome["result"]["receipt"]
            if outcome.get("trace_file"):
                kept = self.root / "attempts" / f"{index:05d}.json"
                try:
                    kept.parent.mkdir(parents=True, exist_ok=True)
                    shutil.copyfile(outcome["trace_file"], kept)
                    record["trace_sha256"] = _sha(kept.read_bytes())
                except OSError as error:
                    raise _SessionJournalError(
                        f"cannot save the trace for attempt {index} ({type(error).__name__})"
                    ) from None
                record["trace_file"] = kept.relative_to(self.root).as_posix()
            self._append(record, journal)
            return _replayed(record["result"])

        report = run_search(spec, Evaluator(run=run, enforces_deadline=True), cancel=cancel)
        if report["stop_reason"] is None and position < recorded_count:
            raise SessionError("the search finished before replaying all journal entries")
        return report

    # Report ------------------------------------------------------------------------

    def _shadow_report(self) -> dict[str, Any]:
        """Shadow limits replayed on every baseline run; nothing is enforced."""
        from agentloop.loop_guards import LoopLimits
        from agentloop.retry_passes import replay_limits
        from agentloop.tracer import AgentTrace

        data = self.data()
        config = data["frozen"]["config"]
        result = {}
        for name, candidate in self._candidates("shadow").items():
            limits = LoopLimits(**candidate["evidence"]["limits"])
            replay = []
            for row in data["baseline"]:
                if not row.get("trace_file"):
                    continue
                trace = AgentTrace.from_json(self.root / row["trace_file"])
                outcome = replay_limits(limits, trace)
                replay.append({"task": row["task"], "completed": _completed(row, config),
                               **outcome})  # fmt: skip
            result[name] = {
                "pass": candidate["pass"],
                "receipt_sha256": candidate["receipt_sha256"],
                "diff": candidate["diff"],
                "evidence": candidate["evidence"],
                "replay": replay,
                "would_stop_a_completed_run": any(r["stopped"] and r["completed"] for r in replay),
                "enforcement": "not proposed; enforcing a guard is the host's decision",
            }
        return result

    def _report(self, *, checkout_unchanged: bool) -> dict[str, Any]:
        data = self.data()
        frozen = data["frozen"]
        search = _read(self.root / "search.json") if (self.root / "search.json").exists() else {}
        from agentloop.transformations import TransformationError, default_registry

        registry = default_registry()

        def rollback(pass_id: str) -> str | None:
            try:
                return registry.get(pass_id).rollback
            except TransformationError:
                return None

        candidates = self._candidates()
        decision = search.get("decision", {"status": "incomplete"})
        recommended = decision.get("recommendation") or []
        report = {
            "schema": "agentloop.session_report/v1",
            "verdict": decision.get("status"),
            "reason": decision.get("reason"),
            "recommendation": recommended,
            "applied": False,
            "source_revision": frozen["source_revision"],
            "checkout_unchanged": checkout_unchanged,
            "frozen": {
                key: frozen[key]
                for key in (
                    "config_sha256",
                    "workload_sha256",
                    "runner_sha256",
                    "manifest_sha256",
                    "pass_versions",
                )
            },  # fmt: skip
            "baseline": [
                {k: row.get(k) for k in ("task", "status", "reason")} for row in data["baseline"]
            ],
            "bindings": data.get("bindings", []),
            "candidates": {
                name: {
                    "pass": c["pass"],
                    "receipt_sha256": c["receipt_sha256"],
                    "diff": c["diff"],
                    "rollback": rollback(c["pass"]["id"]),
                    "evidence": c.get("evidence", {}),
                }
                for name, c in candidates.items()
            },  # fmt: skip
            "shadow_proposals": self._shadow_report(),
            "prediction_check": _prediction_check(
                candidates,
                search.get("selected") or [],
                (search.get("held_out") or {}).get("acceptance"),
            ),  # fmt: skip
            "acceptance": (search.get("held_out") or {}).get("acceptance"),
            "budget": search.get("budget"),
            "planned_attempts": search.get("planned_attempts"),
            "attempts": len(self._journal()),
            "search_report_sha256": search.get("report_sha256"),
            "how_to_apply": [
                f"git apply {self.root / 'candidates' / (name + '.diff')}" for name in recommended
            ],  # fmt: skip
            "how_to_undo": [
                f"git apply -R {self.root / 'candidates' / (name + '.diff')}"
                for name in recommended
            ],  # fmt: skip
        }
        if "workflow_checker_sha256" in frozen:
            from collections import Counter

            coverage: dict[str, Counter[str]] = {}
            for row in search.get("attempts", []):
                evidence = (row.get("receipt") or {}).get("workflow") or {}
                coverage.setdefault(row["phase"], Counter())[evidence.get("status", "missing")] += 1
            report["workflow_contract"] = {
                "checker_sha256": frozen["workflow_checker_sha256"],
                "coverage": {phase: dict(counts) for phase, counts in coverage.items()},
                "receipts": "search.json",
            }
        for name, candidate in candidates.items():
            (self.root / "candidates" / f"{name}.diff").write_text(
                candidate["diff"], encoding="utf-8", newline="\n"
            )
        _write_atomic(self.root / "report.json", report)
        (self.root / "report.md").write_text(_markdown(report), encoding="utf-8", newline="\n")
        return report


def _completed(row: Mapping[str, Any], config: Mapping[str, Any]) -> bool:
    """Whether a baseline run met the session's completion contract."""
    if row.get("status") != "ok":
        return False
    quality = (row.get("result") or {}).get("quality")
    floor = (config.get("acceptance") or {}).get("min_quality", 1.0)
    return isinstance(quality, int | float) and quality >= floor


def _prediction_check(
    candidates: Mapping[str, Any], selection: list[str], acceptance: Any
) -> list[dict[str, Any]]:
    """Simulated gain next to the measured held-out interval, for the judged selection."""
    if not acceptance or len(selection) != 1:
        return []
    name = selection[0]
    predicted = ((candidates.get(name) or {}).get("evidence") or {}).get("predicted_savings")
    if not isinstance(predicted, Mapping) or predicted.get("basis") != "simulated":
        return []
    interval = acceptance["effect"]["interval"]
    simulated = predicted.get("gain_pct_of_run")
    lower, upper = interval.get("lower"), interval.get("upper")
    inside = None
    if None not in (simulated, lower, upper):
        inside = lower <= simulated <= upper
    return [{
        "candidate": name,
        "simulated_gain_pct": simulated,
        "measured_interval_pct": [lower, upper],
        "simulation_inside_interval": inside,
        "basis": "simulated from baseline durations; measured on held-out pairs",
    }]  # fmt: skip


def _grouped(bindings: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Merge the same finding, pass and outcome seen on several tasks into one row."""
    rows: dict[str, dict[str, Any]] = {}
    for item in bindings:
        key = _sha([item["rule_id"], item["title"], item.get("pass"), item["status"],
                    item.get("candidate"), item.get("reasons")])  # fmt: skip
        if key in rows:
            rows[key]["tasks"].append(item["task"])
            rows[key]["finding_ids"].append(item["finding_id"])
            continue
        row = {k: v for k, v in item.items() if k not in {"task", "finding_id"}}
        rows[key] = {**row, "tasks": [item["task"]], "finding_ids": [item["finding_id"]]}
    return list(rows.values())


def _strip(candidate: Mapping[str, Any]) -> dict[str, Any]:
    return {key: value for key, value in candidate.items() if key != "_session_sha256"}


def _replayed(result: Mapping[str, Any]) -> Mapping[str, Any]:
    if result.get("status") == "failed":
        raise AttemptFailedError(
            str(result.get("reason")),
            cost_usd=result.get("cost_usd"),
            receipt=result.get("receipt"),
        )
    return dict(result)


def _declare_effects(trace: Any, effects: Mapping[str, Any]) -> list[str]:
    """Attach host-declared effects to spans whose source receipt matches."""
    from agentloop.execution_ir import EFFECTS_KEY
    from agentloop.source_provenance import SOURCE_KEY

    matched = []
    for event in trace.events:
        metadata = event.metadata if isinstance(event.metadata, dict) else {}
        receipt = metadata.get(SOURCE_KEY) or {}
        key = f"{receipt.get('path')}:{receipt.get('qualname')}"
        if key in effects and EFFECTS_KEY not in metadata:
            # Provenance is recorded in the binding (effects_declared_by_host).
            metadata[EFFECTS_KEY] = dict(effects[key])
            event.metadata = metadata
            matched.append(event.event_id)
    return matched


def _requests(
    pass_id: str, finding: Mapping[str, Any], config: Mapping[str, Any], trace: Any = None
) -> list[Any]:
    """Pass requests bound to a finding's evidence and the host's pass settings."""
    settings = (config.get("passes") or {}).get(pass_id)
    if settings is None:
        return [None]
    if pass_id.startswith("stage.") and isinstance(settings, list):
        # One request per declared stage whose calls the finding names.
        affected = set(finding.get("affected_spans") or [])
        names = {e.name for e in getattr(trace, "events", []) if e.event_id in affected}
        names.add((finding.get("observations") or {}).get("span_name"))
        bound = {key: finding.get(key)
                 for key in ("rule_id", "finding_id", "affected_spans", "observations")}  # fmt: skip
        stages: list[Any] = [{**stage, "finding": bound} for stage in settings
                             if isinstance(stage, Mapping) and stage.get("span_name") in names]  # fmt: skip
        return stages or [None]
    if pass_id.startswith(("schedule.", "retry.", "batch.", "route.")) and isinstance(
        settings, Mapping
    ):
        bound = {key: finding.get(key)
                 for key in ("rule_id", "finding_id", "affected_spans", "observations")}  # fmt: skip
        return [{**settings, "finding": bound}]
    if pass_id == "ast.memoize_pure_function":  # nosec B105 - a pass id, not a password
        spans = [item["span_id"] for item in finding.get("evidence", []) if item.get("span_id")]
        return [{"span_id": span, **settings} for span in spans[:1]]
    if pass_id == "config.json_set" and isinstance(settings, list):  # nosec B105 - a pass id, not a password
        return list(settings)
    return [None]


def _markdown(report: Mapping[str, Any]) -> str:
    lines = [
        "# Optimization session report",
        "",
        f"**Verdict:** {report['verdict']}"
        + (f" — {report['reason']}" if report.get("reason") else ""),
        "",
        "Nothing was applied. The checkout "
        + (
            "is unchanged."
            if report["checkout_unchanged"]
            else "**changed while the session ran**."
        ),
        f"Source revision: `{report['source_revision']}`.",
        "",
        "## Findings and candidates",
        "",
        "| Finding | Rule | Tasks | Pass | Status | Candidate or reason |",
        "| --- | --- | --- | --- | --- | --- |",
    ]
    for item in report["bindings"]:
        detail = item.get("candidate") or "; ".join(item.get("reasons") or [])[:160]
        lines.append(f"| {item['title']} | {item['rule_id']} | {', '.join(item['tasks'])} | "
                     f"{item.get('pass', '—')} | {item['status']} | {detail} |")  # fmt: skip
    acceptance = report.get("acceptance")
    if acceptance:
        interval = acceptance["effect"]["interval"]
        lines += [
            "",
            "## Held-out evidence",
            "",
            f"- Pairs: {acceptance['pairs']}; cases with a measured change: {interval['task_count']}",
            f"- Improvement interval ({interval.get('confidence', 0.95):.0%}): "
            f"{interval['lower']:.2f}% to {interval['upper']:.2f}% "
            f"(required {acceptance['contract']['min_improvement_pct']}%)"
            if interval.get("lower") is not None
            else "- Improvement interval: not computed",
        ]
        for label, reasons in (("Rejected because", acceptance["rejected_because"]),
                               ("Indeterminate because", acceptance["indeterminate_because"])):  # fmt: skip
            lines += [f"- {label}: {reason}" for reason in reasons[:10]]
    for name, candidate in report["candidates"].items():
        lines += ["", f"## Candidate {name} ({candidate['pass']['id']})", "", "```diff",
                  candidate["diff"].rstrip(), "```", "", f"Rollback: {candidate['rollback']}"]  # fmt: skip
        evidence = candidate.get("evidence") or {}
        if evidence.get("affected_spans"):
            lines.append(f"Affected calls: {len(evidence['affected_spans'])}")
        predicted = evidence.get("predicted_savings") or {}
        if "baseline_duration_ms" in predicted:
            lines.append(f"Predicted savings (estimate, not measured): "
                         f"{predicted['baseline_duration_ms']} ms of baseline calls")  # fmt: skip
        if evidence.get("validation_obligations"):
            lines += ["", "Validation obligations:", ""]
            lines += [f"- {item}" for item in evidence["validation_obligations"]]
    for check in report.get("prediction_check") or []:
        lower, upper = check["measured_interval_pct"]
        lines += ["", "## Simulation versus measurement", "",
                  f"- Candidate {check['candidate']}: simulated gain "
                  f"{check['simulated_gain_pct']}% of the run; measured held-out interval "
                  f"{lower:.2f}% to {upper:.2f}%"]  # fmt: skip
    for name, shadow in (report.get("shadow_proposals") or {}).items():
        stopped = [r["task"] for r in shadow["replay"] if r["stopped"]]
        lines += ["", f"## Shadow proposal {name} ({shadow['pass']['id']})", "",
                  "Shadow mode changes nothing: the guard only records what it would stop. "
                  "Enforcing it is your decision.", "", "```diff", shadow["diff"].rstrip(), "```",
                  "", f"Replayed on the baseline runs, it would stop: "
                  f"{', '.join(stopped) if stopped else 'none'}"
                  + (" (including a run that completed)"
                     if shadow["would_stop_a_completed_run"] else "")]  # fmt: skip
    if report["how_to_apply"]:
        lines += ["", "## To apply after review", ""] + [f"    {c}" for c in report["how_to_apply"]]
        lines += ["", "To undo:", ""] + [f"    {c}" for c in report["how_to_undo"]]
    return "\n".join(lines) + "\n"


# Worktrees and the runner -------------------------------------------------------------------


class _Workspaces:
    """Temporary worktrees of the frozen revision, one per candidate combination."""

    def __init__(self, repo: Path, frozen: Mapping[str, Any]) -> None:
        self.repo, self.frozen = repo, frozen
        self.parent = Path(tempfile.mkdtemp(prefix="agentloop-session-"))
        self.trees: dict[tuple[str, ...], Path] = {}
        self.runs = 0

    def checkout(self, combo: tuple[str, ...], candidates: Mapping[str, Any] | None = None) -> Path:
        if combo in self.trees:
            return self.trees[combo]
        tree = self.parent / f"w{len(self.trees)}"
        self._prepare(tree, combo, candidates)
        self.trees[combo] = tree
        return tree

    def _prepare(self, tree, combo, candidates):
        from agentloop.transformations import _checkout_file

        _git(["worktree", "add", "--detach", str(tree), self.frozen["source_revision"]], self.repo)
        for name in combo:
            for relative, text in (candidates or {})[name].get("_after", {}).items():
                located = _checkout_file(tree, relative)
                if located is None:
                    raise SessionError(f"candidate {name} has an unsafe path {relative!r}")
                Path(located[1]).write_text(text, encoding="utf-8", newline="")

    def run_task(
        self, combo, task, *, cancel=None, timeout=None, label="", candidates=None
    ) -> dict[str, Any]:
        self.runs += 1
        combo = tuple(combo)
        if task.get("scorer", {}).get("checks_version") != 2:
            tree = self.checkout(combo, candidates)
            return self._run_task(tree, task, cancel=cancel, timeout=timeout)
        from agentloop.transformations import _git as run_git

        if cancel is not None and cancel.is_set():
            raise KeyboardInterrupt
        tree = self.parent / f"fixture-{self.runs:06d}"
        try:
            self._prepare(tree, combo, candidates)
            return self._run_task(tree, task, cancel=cancel, timeout=timeout, stateful=True)
        finally:
            if tree.exists():
                run_git(["worktree", "remove", "--force", str(tree)], self.repo)

    def _workflow_result(self, tree, task, before, *, attempt, outcome, trace_file):
        from copy import deepcopy

        from agentloop.quality import _trace_output
        from agentloop.tracer import AgentTrace
        from agentloop.workflow_contract import REQUIRED_CHECK, evaluate_workflow

        scorer = task["scorer"]
        raw = outcome.get("outcome")
        after = (
            _observe_workflow(self.frozen, task, tree, "after", attempt)
            if raw != "initial_state_failed"
            else {}
        )
        completed = raw == "exited" and outcome.get("exit_code") == 0
        grade, trace, reason = None, None, None
        if completed:
            try:
                trace = AgentTrace.from_json(trace_file)
                completed = trace.ended_at is not None and trace.elapsed_ms is not None
                if completed:
                    grade = _host_score(self.frozen, deepcopy(_trace_output(trace)), deepcopy(task))
                else:
                    reason = "runner trace does not have a complete execution boundary"
            except Exception as error:  # noqa: BLE001 - preserve the observer's independent evidence
                reason = f"workflow trace or output scoring failed ({type(error).__name__})"
        elif raw == "initial_state_failed":
            reason = (
                "the workflow observer could not establish the frozen initial state and empty log"
            )
        else:
            reason = f"workflow runner did not complete ({raw})"
        target = scorer["observer"]
        owner = target.partition(":")[0]
        evidence = evaluate_workflow(
            scorer["contract"], before, after,
            completed=completed, output_scored=grade is not None, attempt=attempt,
            observer=target, observer_sha256=self.frozen["scorers"][owner]["sha256"],
        )  # fmt: skip
        result: dict[str, Any] = {"receipt": {"workflow": evidence}, "cost_usd": None}
        entry: dict[str, Any] = {"result": result}
        if trace is not None:
            report = trace.report()
            if report.get("cost_status") == "complete":
                result["cost_usd"] = report.get("estimated_cost_usd")
            entry["trace_file"] = str(trace_file)
        if trace is None or grade is None or not completed:
            result.update(status="failed", reason=reason)
            return {
                **entry,
                "status": "interrupted" if raw == "cancelled" else "failed",
                "reason": reason,
            }
        checks = {"completed": True}
        if evidence["status"] != "unknown":
            checks[REQUIRED_CHECK] = evidence["status"] == "passed"
        result.update(quality=float(grade["score"]), runtime_ms=trace.elapsed_ms, checks=checks)
        return {**entry, "status": "ok"}

    def _run_task(self, tree, task, *, cancel, timeout, stateful=False) -> dict[str, Any]:
        from agentloop.process_tree import run_process_tree
        from agentloop.quality import _trace_output, score_output
        from agentloop.tracer import AgentTrace
        from agentloop.transformations import validation_environment

        config = self.frozen["config"]
        trace_file = self.parent / "traces" / f"{self.runs:06d}.json"
        trace_file.parent.mkdir(exist_ok=True)
        request = {"task_id": task["id"], "repetition": 0, "input": task["input"],
                   "trace_path": str(trace_file)}  # fmt: skip
        if stateful:
            from agentloop.workflow_contract import state_matches

            attempt = f"{self.parent.name}-{self.runs:06d}"
            before = _observe_workflow(self.frozen, task, tree, "before", attempt)
            expected = task["scorer"]["contract"]["initial"]
            if (
                before.get("effects") != []
                or state_matches(before.get("state"), expected) is not True
            ):
                return self._workflow_result(
                    tree, task, before, attempt=attempt,
                    outcome={"outcome": "initial_state_failed"}, trace_file=trace_file,
                )  # fmt: skip
        environment = validation_environment(
            config.get("env"), inherit_env=bool(config.get("inherit_env"))
        )
        outcome = run_process_tree(
            _runner_argv(config["runner"]), cwd=tree, timeout=timeout or config.get("timeout_s", 120),
            cancel=cancel, env=environment, stdin_text=json.dumps(request) + "\n",
        )  # fmt: skip
        if stateful:
            return self._workflow_result(
                tree, task, before, attempt=attempt, outcome=outcome, trace_file=trace_file
            )
        if outcome["outcome"] == "cancelled":
            raise KeyboardInterrupt
        if outcome["outcome"] != "exited" or outcome.get("exit_code") != 0:
            reason = f"runner {outcome['outcome']}" + (
                f" with code {outcome.get('exit_code')}" if outcome["outcome"] == "exited" else ""
            )
            failure = {"status": "failed", "reason": reason, "cost_usd": None}
            return {"status": "failed", "reason": reason, "result": failure}
        if not trace_file.is_file():
            failure = {"status": "failed", "reason": "the runner wrote no trace", "cost_usd": None}
            return {"status": "failed", "reason": failure["reason"], "result": failure}
        trace = AgentTrace.from_json(trace_file)
        report = trace.report()
        scorer = task.get("scorer", {"type": "exact_match"})
        if scorer.get("type") == "custom":
            quality = _host_score(self.frozen, _trace_output(trace), task, checkout=tree)
        else:
            quality = score_output(_trace_output(trace), task, scorer)
        cost = report.get("estimated_cost_usd") if report.get("cost_status") == "complete" else None
        result = {
            "quality": float(quality["score"]),
            "runtime_ms": trace.elapsed_ms,
            "cost_usd": cost,
            "checks": {"completed": True, **quality.get("checks", {})},
        }
        return {"status": "ok", "result": result, "trace_file": str(trace_file)}

    def close(self) -> None:
        for tree in self.trees.values():
            from agentloop.transformations import _git as run_git

            run_git(["worktree", "remove", "--force", str(tree)], self.repo)
        if self.trees:
            from agentloop.transformations import _git as run_git

            run_git(["worktree", "prune"], self.repo)
        shutil.rmtree(self.parent, ignore_errors=True)


def run_session(
    config_path: str | os.PathLike[str] | None,
    root: str | os.PathLike[str],
    *,
    resume: bool = False,
    cancel: threading.Event | None = None,
    progress: Callable[[str], None] | None = None,
    approval: str | None = None,
) -> dict[str, Any]:
    """Start a session from a config, or resume the one in ``root``.

    ``approval``, when given, must be the plan id from
    :func:`agentloop.session_workflow.plan_session` (or, on resume, the
    session's frozen plan id); anything else is refused before running.
    The CLI and MCP server always pass one.
    """
    if resume:
        session = Session.open(root)
        frozen = session.data()["frozen"]
        if approval is not None and approval != frozen.get("plan_id"):
            raise SessionError(
                "the approval doesn't match this session's plan; review it with "
                "`agentloop session status` and approve its plan id"
            )
        from agentloop.transformations import default_registry

        current = {c["id"]: c["version"] for c in default_registry().contracts()}
        if any(current.get(name) != version for name, version in frozen["pass_versions"].items()):
            raise SessionError(
                "the installed transformation passes differ from the frozen ones; "
                "start a new session"
            )
    else:
        if config_path is None:
            raise SessionError("a new session needs a config")
        session = Session.create(config_path, root, approval=approval)
    return session.run(cancel=cancel, progress=progress)


__all__ = [
    "CONFIG_SCHEMA",
    "SESSION_SCHEMA",
    "Session",
    "SessionError",
    "load_config",
    "run_session",
]
