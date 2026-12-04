"""A second fresh run of the December 2026 benchmark design (closing #432's open gaps).

    python -m examples.optimization_benchmark_v04_second.run freeze --sources SRC --out OUT \\
        --large-model PATH --small-model PATH --server PATH
    python -m examples.optimization_benchmark_v04_second.run evaluate --out OUT
    python -m examples.optimization_benchmark_v04_second.run report --out OUT

The December 2026 benchmark left two things open: its sessions ran out of a
mis-sized attempt budget, and its harmful-candidate control was never exercised
because the model wrapper recorded no token counts, so the finding that control
binds to couldn't appear. This run uses the same agents, methods, ablations,
pass declarations and acceptance contract, through the same harness code, with
three differences, all fixed before any run:

* **New tasks.** A new seed, and every task from the November and December
  benchmarks and the cross-run evaluation is excluded.
* **A budget the plan covers.** ``max_attempts`` is 200, above the 68 runs the
  baseline and held-out evaluation need.
* **Token counts.** The agents' model wrapper reports the server's usage with
  ``record_model_usage``; nothing else in the agents changed.

It is not a rerun of December's held-out tasks: those are spent, and a second
look at them would be a post-hoc claim.
"""

from __future__ import annotations

import sys
from pathlib import Path

from examples.optimization_benchmark_v04 import run as v04

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
SEED = 445
BUDGET = {"max_attempts": 200, "max_elapsed_s": 10800}
SPENT = (
    ROOT / "research/optimization-benchmark-2026-11/protocol.json",
    ROOT / "research/optimization-benchmark-2026-12/protocol.json",
    ROOT / "research/cross-run-2026-12/protocol.json",
)
HARNESS = (
    v04.HERE / "run.py",
    v04.HERE / "report.py",
    HERE / "run.py",
)


def spent_tasks() -> set[str]:
    """Every task id the earlier benchmarks and evaluations used, in any split."""
    used: set[str] = set()
    for path in SPENT:
        for family in v04.read(path)["splits"].values():
            for split in family.values():
                used.update(split)
    return used


def configure() -> None:
    """Point December's harness at this run's seed, budget, exclusions and agents."""
    v04.SEED = SEED
    v04.BUDGET = BUDGET
    v04.ACCEPTANCE = {**v04.ACCEPTANCE, "seed": SEED}
    v04.HERE = HERE  # agent_repo/ and scorers.py come from this folder
    v04._prior_ids = spent_tasks
    original = v04.write_new

    def write_new(path: Path, value):
        if path.name == "protocol.json":
            value = {
                **value,
                "second_run": {
                    "differences": ["new seed and tasks", "budget covering the plan",
                                    "model wrapper reports token usage"],
                    "excluded_task_sources": [str(p.relative_to(ROOT)).replace("\\", "/")
                                              for p in SPENT],
                    "harness_sha256": {str(p.relative_to(ROOT)).replace("\\", "/"): v04.sha256(p)
                                       for p in HARNESS},
                },
            }  # fmt: skip
        return original(path, value)

    v04.write_new = write_new


def main(argv: list[str] | None = None) -> int:
    configure()
    return v04.main(argv)


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
