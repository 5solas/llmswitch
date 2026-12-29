"""Can a model write the acceptance check from the request alone, and does that check tell right from wrong?

    uv run python docs/research/harness/checks.py --models inkling,nemotron
    uv run python docs/research/harness/checks.py --catch solutions.jsonl     # no model is asked

The first costs money. The checks and the solutions of 2026-12-29 are in ``data``. ``accepted``: fails on the old source by an assertion and without errors.
``valid``: also passes on the real fix. ``leans on``: uses or replaces the inside of the program, see ``leans_on``.
"""

from __future__ import annotations

import argparse
import ast
import asyncio
import json
import re
import shutil
import subprocess
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

from model import Models
from tasks import TASKS, WORK, Task, copy_of, python, shorten

ANSWER, ROUNDS = 49152, 3
PROMPT = """You work in a Python 3.14 repository: a local relay between coding tools and LLM servers. Its messages for users are Korean. The repository has no tests.

# Request (nobody has done it yet)
%s

# Source files that will probably change (complete, as they are now)
%s

# Your task
Do not do the request. Write the check that proves later whether it was done: one Python file with unittest, run as `python check_request.py` in the root of the repository (the package llmswitch can be imported).
- Now the check must FAIL with an assertion, because the wanted behaviour is missing. After any correct solution it must SUCCEED.
- Test only behaviour that the request names, through functions, classes or commands that exist now. The one who does the request chooses the names of new things and the exact wording of new messages, so never rely on a new name or on a text that the request does not give.
- Add one or two cases of behaviour that works now and has to stay.
- No network outside this computer, no real home folder (use temporary folders), done within 20 seconds, at most 120 lines.
Answer with one ```python block and nothing else."""  # noqa: E501
WHY = {
    "ok": "The check already SUCCEEDS on the code as it is now, so it proves nothing. It must fail while the wanted "
    "behaviour is missing.",
    "error": "The check ends with an error instead of a failed assertion. Repair the check itself.",
    "timeout": "The check took too long.",
}


def run_check(where: Path, code: str) -> tuple[str, str]:
    """(kind, output); kind is ok, fail (assertions only), error or timeout."""
    (where / "check_request.py").write_text(code, encoding="utf-8", newline="\n")
    status, out = python(where, ["check_request.py"], 60)
    if status is None:
        return "timeout", out
    if status == 0:
        return "ok" if re.search(r"^Ran [1-9]\d* tests? in", out, re.M) else "error", out
    only_assertions = re.search(r"^FAIL: ", out, re.M) and not re.search(r"^ERROR: ", out, re.M)
    return "fail" if only_assertions else "error", out


def leans_on(code: str) -> list[str]:
    """What a check uses that a right solution may change: private names, replaced parts, stand-ins, an empty environment."""
    tree, found, ours = ast.parse(code), set(), set()
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom) and (node.module or "").startswith("llmswitch"):
            ours |= {alias.asname or alias.name for alias in node.names}
            found |= {alias.name for alias in node.names if re.match(r"_(?!_)", alias.name)}
        elif isinstance(node, ast.Import):
            names = [alias for alias in node.names if alias.name.startswith("llmswitch")]
            ours |= {(alias.asname or alias.name).split(".")[0] for alias in names}

    def is_ours(node: ast.AST) -> bool:
        return isinstance(node, ast.Name) and node.id in ours

    for node in ast.walk(tree):
        if isinstance(node, ast.Attribute) and is_ours(node.value) and re.match(r"_(?!_)", node.attr):
            found.add(node.attr)
        elif isinstance(node, ast.Assign):
            found |= {ast.unparse(t) for t in node.targets if isinstance(t, ast.Attribute) and is_ours(t.value)}
        elif isinstance(node, ast.Call):
            name, first = ast.unparse(node.func), ast.unparse(node.args[0]) if node.args else ""
            if re.search(r"(^|\.)patch(\.object)?$|^setattr$", name) and (
                "llmswitch" in first or first.split(".")[0] in ours
            ):
                found.add(first)
            clears = any(k.arg == "clear" and ast.unparse(k.value) == "True" for k in node.keywords)
            if name == "os.environ.clear" or (name.endswith("patch.dict") and clears):
                found.add("empty environment")
            if re.search(r"(^|\.)(SimpleNamespace|Mock|MagicMock)$", name):
                found.add("stand-in")
    return sorted(found)


async def write_check(models: Models, task: Task, model: str) -> dict[str, Any]:
    name = "check-%s-%s-" % (task.id, model)
    old = await asyncio.to_thread(copy_of, task.old, name + "old", "tests", "docs")
    new = await asyncio.to_thread(copy_of, task.new, name + "new", "tests", "docs")
    first = {"role": "user", "content": PROMPT % (task.request, task.sources)}
    messages = [first]
    row: dict[str, Any] = {"task": task.id, "model": model, "accepted": False, "valid": False, "rounds": [], "code": ""}
    for _ in range(ROUNDS):
        message, info = await models.ask(model, messages, ANSWER)
        if message is None:
            row["rounds"].append(info)
            break
        blocks = re.findall(r"```(?:python|py)?\s*\n(.*?)```", message.get("content") or "", re.S)
        if not blocks:
            row["rounds"].append(info | {"kind": "no answer"})
            messages = [first, {"role": "user", "content": "Your last answer had no ```python block. Decide sooner."}]
            continue
        row["code"] = max(blocks, key=len)
        kind, out = await asyncio.to_thread(run_check, old, row["code"])
        row["rounds"].append(info | {"kind": kind})
        if kind == "fail":
            on_new, row["on_new"] = await asyncio.to_thread(run_check, new, row["code"])
            row |= {"accepted": True, "valid": on_new == "ok"}
            break
        advice = (
            "%s\n\nOutput on the code as it is now:\n%s\n\nAnswer with the whole corrected file in one ```python block."
        )
        messages = [
            first,
            {"role": "assistant", "content": "```python\n%s```" % row["code"]},
            {"role": "user", "content": advice % (WHY[kind], shorten(out, 5000))},
        ]
    print(task.id, model, "accepted" if row["accepted"] else "-", "valid" if row["valid"] else "-", flush=True)
    return row


async def write_checks(args: argparse.Namespace) -> None:
    models = Models(args.max_cost)
    tasks = await asyncio.gather(*(asyncio.to_thread(Task, t) for t in args.tasks.split(",")))
    names = args.models.split(",")
    rows = await asyncio.gather(*(write_check(models, t, m) for t in tasks for m in names))
    await models.aclose()
    args.checks.write_text(json.dumps(rows, ensure_ascii=False, indent=1), encoding="utf-8")
    for name in names:
        mine = [r for r in rows if r["model"] == name]
        accepted, valid = (sum(r[k] for r in mine) for k in ("accepted", "valid"))
        print("%-10s accepted %d, valid %d of %d" % (name, accepted, valid, len(mine)))
        leaning = [r["valid"] for r in mine if r["accepted"] and leans_on(r["code"])]
        print("%-10s leans on the inside: %d valid, %d wrong" % ("", sum(leaning), len(leaning) - sum(leaning)))
    print("$%.2f, results in %s" % (models.spent, args.checks))


def catch(args: argparse.Namespace) -> None:
    """Run the accepted checks on the solutions that compare.py kept."""
    made = [c for c in json.loads(args.checks.read_text(encoding="utf-8")) if c["accepted"]]
    rows = [json.loads(line) for line in args.catch.read_text(encoding="utf-8").splitlines()]
    pairs = [(n, r, c) for n, r in enumerate(rows) if r["diff"].strip() for c in made if c["task"] == r["task"]]
    for name in dict.fromkeys(r["task"] for r in rows):
        Task(name)  # unpacks its old source

    def one(pair: tuple[int, dict[str, Any], dict[str, Any]]) -> bool:
        n, row, check = pair
        where = copy_of(WORK / "tasks" / row["task"] / "old", "state-%d-%s" % (n, check["model"]), "tests", "docs")
        subprocess.run(["git", "apply", "-p1", "-"], cwd=where, input=row["diff"].encode(), check=True)
        kind = run_check(where, check["code"])[0]
        shutil.rmtree(where, ignore_errors=True)
        return kind == "ok"

    with ThreadPoolExecutor(6) as pool:
        passed = list(pool.map(one, pairs))
    for model in dict.fromkeys(c["model"] for c in made):
        for valid in (True, False):
            mine = [
                (r["pass"], p)
                for (_, r, c), p in zip(pairs, passed, strict=True)
                if (c["model"], c["valid"]) == (model, valid)
            ]
            wrong, right = [p for ok, p in mine if not ok], [p for ok, p in mine if ok]
            line = "%-10s %-14s caught %d of %d wrong solutions, let %d of %d right ones pass"
            kind = "valid checks" if valid else "invalid checks"
            print(line % (model, kind, len(wrong) - sum(wrong), len(wrong), sum(right), len(right)))


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--models", default="inkling,nemotron")
    parser.add_argument("--tasks", default=",".join(TASKS))
    parser.add_argument("--checks", type=Path, default=WORK / "checks.json")
    parser.add_argument("--catch", type=Path, help="solutions of compare.py")
    parser.add_argument("--max-cost", type=float, default=1, help="dollars; stops asking above it")
    args = parser.parse_args()
    if args.catch:
        catch(args)
    else:
        asyncio.run(write_checks(args))


if __name__ == "__main__":
    main()
