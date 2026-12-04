"""Independent scorers. Every gold answer comes from the public dataset itself."""

from __future__ import annotations

import collections
import os
import re
import string
import subprocess  # nosec B404 - runs dataset tests on generated code in an isolated child
import sys
import tempfile
from decimal import Decimal, InvalidOperation

_NUMBER = re.compile(r"-?\d[\d,]*\.?\d*")


def gsm8k(output, task):
    """1.0 when the last number in the output equals the dataset's answer."""
    numbers = _NUMBER.findall(str(output or ""))
    if not numbers:
        return 0.0
    try:
        return float(Decimal(numbers[-1].replace(",", "").rstrip(".")) == Decimal(task["expected"]))
    except InvalidOperation:
        return 0.0


def _normalize(text):
    text = "".join(ch for ch in text.lower() if ch not in set(string.punctuation))
    return " ".join(re.sub(r"\b(a|an|the)\b", " ", text).split())


def _f1(prediction, gold):
    pred, ref = _normalize(prediction).split(), _normalize(gold).split()
    if not pred or not ref:
        return float(pred == ref)
    overlap = sum((collections.Counter(pred) & collections.Counter(ref)).values())
    if overlap == 0:
        return 0.0
    precision, recall = overlap / len(pred), overlap / len(ref)
    return 2 * precision * recall / (precision + recall)


def squad(output, task):
    """SQuAD v2's official F1; unanswerable questions expect no answer."""
    prediction = str(output or "").strip()
    if _normalize(prediction) in {"unanswerable", "no answer", "none", ""}:
        prediction = ""
    golds = task["expected"]
    if not golds:
        return float(prediction == "")
    return max(_f1(prediction, gold) for gold in golds)


def humaneval(output, task, timeout_s=15.0):
    """HumanEval's own hidden tests, in an isolated child process with a time limit."""
    if not output:
        return 0.0
    expected = task["expected"]
    program = str(output) + "\n\n" + expected["test"] + f"\n\ncheck({expected['entry_point']})\n"
    with tempfile.TemporaryDirectory(prefix="humaneval-") as folder:
        path = os.path.join(folder, "candidate.py")
        with open(path, "w", encoding="utf-8") as handle:
            handle.write(program)
        env = {"PATH": os.environ.get("PATH", ""), "SYSTEMROOT": os.environ.get("SYSTEMROOT", "")}
        try:
            result = subprocess.run(  # nosec B603 - fixed interpreter and file, no shell
                [sys.executable, "-I", path],
                cwd=folder,
                env=env,
                capture_output=True,
                timeout=timeout_s,
                check=False,
                stdin=subprocess.DEVNULL,
            )
        except subprocess.TimeoutExpired:
            return 0.0
    return float(result.returncode == 0)
