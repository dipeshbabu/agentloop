"""Four agents for the December 2026 benchmark, written before any run (issue #442).

Each reads its settings from ``agent.json`` next to this file, so a candidate
is a one-value config change. Instrumentation is what a host adds for v0.4:
``@traceable`` spans, ``capture_content`` role declarations, declared effects,
and ``ToolScheduler`` for the lookup agent's independent calls.
"""

from __future__ import annotations

import ast
import json
import math
import operator
import os
import pathlib
import re
import subprocess  # nosec B404 - runs the prompt's own examples in an isolated child
import sys
import tempfile

from bench_model import model_for

from agentloop import traceable
from agentloop.content_capture import capture_content
from agentloop.harness import Harness, HarnessConfig
from agentloop.scheduling_types import ScheduleConfig, ToolCall
from agentloop.tool_scheduling import ToolScheduler, scheduling_policy
from agentloop.tracer import trace_retry, trace_tool_call

SETTINGS = json.loads((pathlib.Path(__file__).parent / "agent.json").read_text(encoding="utf-8"))
READ = {"agentloop.effects": {"effect": "none", "deterministic": True, "idempotent": True},
        "read_only": True, "depends_on": []}  # fmt: skip


def settings(workload: str) -> dict:
    return SETTINGS[workload]


def _json(text: str) -> dict | None:
    match = re.search(r"\{.*\}", text or "", re.DOTALL)
    if not match:
        return None
    try:
        value = json.loads(match.group(0))
    except ValueError:
        return None
    return value if isinstance(value, dict) else None


# Extraction (SQuAD v2) ------------------------------------------------------------------

_WORD = re.compile(r"[a-z0-9]+")
_STOP = {"the", "a", "an", "of", "in", "what", "is", "was", "who", "which", "did", "how", "to"}


def _sentences(context: str) -> list[str]:
    return [s.strip() for s in re.split(r"(?<=[.!?])\s+", context) if s.strip()]


@traceable(kind="tool", name="retrieve")
@capture_content(role="retrieve", input="query")
def retrieve(query: str, context: str, k: int = 3) -> list[str]:
    terms = set(_WORD.findall(query.lower())) - _STOP
    scored = sorted(
        (
            (len(terms & set(_WORD.findall(s.lower()))), -i, s)
            for i, s in enumerate(_sentences(context))
        ),
        reverse=True,
    )
    return [s for score, _, s in scored[:k] if score > 0]


def rephrase(question: str, model) -> str:
    text = model.chat("rephrase", [{"role": "user", "content":
                      f"Rewrite this question as a short keyword search query: {question}"}],
                      max_tokens=32,
                      content=("rephrase", question, lambda t: t.strip() or question)).strip()  # fmt: skip
    return text or question


ANSWER = ("Answer from the text only. Reply with the shortest exact span from the text, or "
          "the single word unanswerable if the text doesn't answer the question.")  # fmt: skip


def check_answer(draft: str, question: str, context: str, model) -> str:
    text = model.chat("check_answer", [
        {"role": "system", "content": "You check an answer against the text. If it is right, "
         "repeat it exactly. Otherwise reply with the correct shortest span, or unanswerable."},
        {"role": "user", "content": f"Text: {context}\n\nQuestion: {question}\nAnswer: {draft}"},
    ], max_tokens=48, content=("check", draft, lambda t: t.strip() or draft)).strip()  # fmt: skip
    return text or draft


def extraction(task: dict) -> str:
    config = settings("extraction")
    model = model_for(config["model"])
    question, context = task["question"], task["context"]
    found = retrieve(question, context)
    if config["second_round"]:
        found += [s for s in retrieve(rephrase(question, model), context) if s not in found]
    passage = " ".join(found) if found else context
    answer = model.chat("answer", [{"role": "system", "content": ANSWER},
                        {"role": "user", "content": f"Text: {passage}\n\nQuestion: {question}"}],
                        max_tokens=48).strip()  # fmt: skip
    if config["check"]:
        answer = check_answer(answer, question, context, model)
    return answer


# Math (GSM8K) ---------------------------------------------------------------------------

_OPS = {ast.Add: operator.add, ast.Sub: operator.sub, ast.Mult: operator.mul,
        ast.Div: operator.truediv, ast.FloorDiv: operator.floordiv, ast.Mod: operator.mod,
        ast.Pow: operator.pow}  # fmt: skip


def _calculate(expression: str) -> float:
    def visit(node):
        if isinstance(node, ast.Constant) and type(node.value) in {int, float}:
            return node.value
        if isinstance(node, ast.BinOp) and type(node.op) in _OPS:
            left, right = visit(node.left), visit(node.right)
            if isinstance(node.op, ast.Pow) and abs(right) > 12:
                raise ValueError("exponent too large")
            return _OPS[type(node.op)](left, right)
        if isinstance(node, ast.UnaryOp) and isinstance(node.op, ast.USub | ast.UAdd):
            return -visit(node.operand) if isinstance(node.op, ast.USub) else visit(node.operand)
        raise ValueError("unsupported expression")

    value = visit(ast.parse(expression.replace("^", "**"), mode="eval").body)
    if not math.isfinite(value) or abs(value) > 1e15:
        raise ValueError("result out of range")
    return value


MATH = ("Solve the word problem with a calculator. Reply with one JSON object: "
        '{"calculate": "<arithmetic>"} to compute, or {"answer": <number>} when done.')  # fmt: skip


def check_math(draft: str, question: str, model) -> str:
    def parsed(text: str) -> str:
        value = (_json(text) or {}).get("answer")
        return str(value) if value is not None else draft

    text = model.chat("check_math", [
        {"role": "system", "content": "Check the answer to the problem. Reply with JSON "
         '{"answer": <number>}: the same number if it is right, else the correct one.'},
        {"role": "user", "content": f"Problem: {question}\nAnswer: {draft}"},
    ], max_tokens=200, json_mode=True, content=("check", draft, parsed))  # fmt: skip
    return parsed(text)


def math_agent(task: dict) -> str | None:
    config = settings("math")
    model = model_for(config["model"])
    question = task["question"]
    history = [{"role": "system", "content": MATH}, {"role": "user", "content": question}]
    answer = None
    for _ in range(config["max_steps"]):
        decision = None
        for attempt in range(config["parse_retries"] + 1):
            if attempt:
                with trace_retry(
                    "decide.retry", metadata={"retry_reason": "invalid_output_schema"}
                ):
                    text = model.chat("decide", history, max_tokens=120, json_mode=True)
            else:
                text = model.chat("decide", history, max_tokens=120, json_mode=True)
            decision = _json(text)
            if decision and ("answer" in decision or "calculate" in decision):
                break
            decision = None
        if decision is None:
            break
        history.append({"role": "assistant", "content": json.dumps(decision)})
        if "answer" in decision:
            answer = str(decision["answer"])
            break
        expression = str(decision["calculate"])[:300]
        with trace_tool_call(
            "calculator", metadata={**READ, "tool_reuse_key": "calc:" + expression}
        ):
            try:
                result = f"{_calculate(expression):g}"
            except (ValueError, SyntaxError, ZeroDivisionError, TypeError) as error:
                result = f"error: {error}"
        history.append({"role": "user", "content": f"{expression} = {result}"})
    if answer is not None and config["check"]:
        answer = check_math(answer, question, model)
    return answer


# Lookup (tool-heavy; SQuAD articles) ------------------------------------------------------


def lookup(task: dict) -> str:
    """Ask the model which of several paragraphs help, then answer from those."""
    config = settings("lookup")
    model = model_for(config["model"])
    question = task["question"]

    def judge(index: int, paragraph: str):
        def invoke(context):
            metadata = {**READ, "parallel_safe": True,
                        "agentloop.effects": {"effect": "read", "reads": ["article"],
                                              "idempotent": True}}  # fmt: skip
            with trace_tool_call("judge_paragraph", metadata=metadata):
                reply = model.chat("judge", [{"role": "user", "content":
                                   f"Paragraph: {paragraph}\n\nDoes this paragraph help answer: "
                                   f"{question}\nReply yes or no."}], max_tokens=3)  # fmt: skip
                return index, reply.strip().lower().startswith("yes")

        return invoke

    schedule = ScheduleConfig("lookup", "1", "lookup", max_concurrency=config["max_concurrency"])
    run = Harness(
        HarnessConfig(mode="enforce", policies=(scheduling_policy(schedule),))
    ).start_run()
    calls = [ToolCall(f"p{i}", judge(i, p), depends_on=(), reads=("article",), writes=(),
                      concurrent=True, effect="read_only")
             for i, p in enumerate(task["paragraphs"])]  # fmt: skip
    outcomes = ToolScheduler(run, config=schedule).execute(calls).outcomes
    useful = [task["paragraphs"][o.value[0]] for o in outcomes if o.value and o.value[1]]
    text = "\n\n".join(useful[:2] or task["paragraphs"][:1])
    return model.chat("answer", [{"role": "system", "content": ANSWER},
                      {"role": "user", "content": f"Text: {text}\n\nQuestion: {question}"}],
                      max_tokens=48).strip()  # fmt: skip


# Coding (HumanEval) ----------------------------------------------------------------------

_CODE = re.compile(r"```(?:python)?\n(.*?)```", re.DOTALL)
CODE = "Complete the Python function. Reply with the whole function in one ```python block."


def _code(text: str) -> str:
    match = _CODE.search(text or "")
    return (match.group(1) if match else text or "").strip()


def _with_prefix(prompt: str, entry: str, code: str) -> str:
    prefix = prompt.split(f"def {entry}(")[0] if f"def {entry}(" in prompt else ""
    return (
        code if not prefix.strip() or prefix.strip() in code else prefix.rstrip() + "\n\n\n" + code
    )


def _examples(prompt: str) -> list[tuple[str, str]]:
    lines = prompt.splitlines()
    return [(line.strip()[3:].strip(), lines[i + 1].strip()) for i, line in enumerate(lines)
            if line.strip().startswith(">>>") and i + 1 < len(lines)
            and lines[i + 1].strip() and not lines[i + 1].strip().startswith(">>>")]  # fmt: skip


def _self_test(code: str, examples) -> str | None:
    checks = "\n".join(f"_r = {e}\nassert repr(_r) == {x!r} or str(_r) == {x!r}, repr(_r)"
                       for e, x in examples)  # fmt: skip
    with tempfile.TemporaryDirectory(prefix="selftest-") as folder:
        path = os.path.join(folder, "c.py")
        pathlib.Path(path).write_text(code + "\n\n" + checks + "\n", encoding="utf-8")
        env = {"PATH": os.environ.get("PATH", ""), "SYSTEMROOT": os.environ.get("SYSTEMROOT", "")}
        try:
            done = subprocess.run([sys.executable, "-I", path], cwd=folder, env=env,  # nosec B603
                                  capture_output=True, text=True, timeout=10, check=False,
                                  stdin=subprocess.DEVNULL)  # fmt: skip
        except subprocess.TimeoutExpired:
            return "timed out"
    return (
        None if done.returncode == 0 else (done.stderr.strip().splitlines() or ["failed"])[-1][:300]
    )


def review_code(draft: str, prompt: str, entry: str, model) -> str:
    def final(text: str) -> str:
        reviewed = _code(text)
        return _with_prefix(prompt, entry, reviewed) if reviewed else draft

    text = model.chat("review_code", [
        {"role": "system", "content": "Review the function for bugs. Reply with the final "
         "function in one ```python block; repeat it unchanged if it is correct."},
        {"role": "user", "content": f"{prompt}\n\n```python\n{draft}\n```"},
    ], max_tokens=400, content=("check", draft, final))  # fmt: skip
    return final(text)


def coding(task: dict) -> str:
    config = settings("coding")
    model = model_for(config["model"])
    prompt, entry = task["prompt"], task["entry_point"]
    code = _with_prefix(
        prompt,
        entry,
        _code(
            model.chat(
                "generate",
                [{"role": "system", "content": CODE}, {"role": "user", "content": prompt}],
                max_tokens=400,
            )
        ),
    )
    examples = _examples(prompt)
    for repair in range(config["max_repairs"] + 1):
        if not examples:
            break
        with trace_tool_call("self_test", metadata=READ):
            failure = _self_test(code, examples)
        if failure is None or repair == config["max_repairs"]:
            break
        with trace_retry("repair", metadata={"retry_reason": "verification_failed"}):
            code = _with_prefix(prompt, entry, _code(model.chat("repair", [
                {"role": "system", "content": CODE},
                {"role": "user", "content": f"{prompt}\n\nYour code:\n```python\n{code}\n```\n"
                 f"failed: {failure}\nFix it."}], max_tokens=400)))  # fmt: skip
    if config["check"]:
        code = review_code(code, prompt, entry, model)
    return code


AGENTS = {"extraction": extraction, "math": math_agent, "lookup": lookup, "coding": coding}
