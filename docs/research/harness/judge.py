"""Which model tells right from wrong changes, and can it prove what it claims?

    uv run python docs/research/harness/judge.py --models inkling,nemotron,gemma --repeat 2

This costs money. The changes are the finished solutions that compare.py kept, 13 right and 27 wrong ones. The reviewer sees
the request, the old files and the change, but no tests. ``proven``: its check fails on the change by an assertion.
``real``: that check also succeeds on the real fix.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import re
import shutil
import subprocess
from pathlib import Path
from typing import Any

from checks import run_check
from model import Models
from tasks import WORK, Task, copy_of

ANSWER = 32768
PROMPT = """You review a change to a Python 3.14 repository: a local relay between coding tools and LLM servers. Its messages for users are Korean. The repository has no tests.

# Request
%s

# Files before the change (complete)
%s

# The change
```diff
%s
```

# Your task
Does the change do everything that the request asks, without breaking anything that worked? Look for what is missing, wrong in an edge case, or broken now.
Name at most three real defects, the worst first, each with the file and function, an input or situation, what happens and what should happen. Nothing about style, names or missing tests. If there is no real defect, say so.
If there is one, prove the worst: one ```python block with a unittest file that is run as `python check_request.py` in the root of the repository (the package llmswitch can be imported). It must FAIL with an assertion because of this defect and SUCCEED after any right repair. Test behaviour only, through functions, classes or commands that exist before the change. No network outside this computer, no real home folder, done within 20 seconds, at most 80 lines.
End with one line: VERDICT: RIGHT if nothing has to be repaired, otherwise VERDICT: WRONG."""  # noqa: E501


async def judge(models: Models, task: Task, n: int, solution: dict[str, Any], model: str, again: int) -> dict[str, Any]:
    question = PROMPT % (task.request, task.sources, solution["diff"])
    message, info = await models.ask(model, [{"role": "user", "content": question}], ANSWER)
    said = (message or {}).get("content") or ""
    verdict = re.findall(r"VERDICT:\W*(RIGHT|WRONG)", said)
    row = {"solution": n, "task": task.id, "model": model, "n": again, "right": solution["pass"], "said": said} | info
    row["verdict"] = verdict[-1] if verdict else "none"
    blocks = re.findall(r"```(?:python|py)?\s*\n(.*?)```", said, re.S)
    if not blocks or row["verdict"] != "WRONG":
        return row | {"on_change": "", "on_fix": ""}

    def run() -> tuple[str, str]:
        name, code = "judge-%d-%s-%d" % (n, model, again), max(blocks, key=len)
        changed = copy_of(task.old, name, "tests", "docs")
        subprocess.run(["git", "apply", "-p1", "-"], cwd=changed, input=solution["diff"].encode(), check=True)
        fixed = copy_of(task.new, name + "-fix", "tests", "docs")
        kinds = run_check(changed, code)[0], run_check(fixed, code)[0]
        for folder in (changed, fixed):
            shutil.rmtree(folder, ignore_errors=True)
        return kinds

    on_change, on_fix = await asyncio.to_thread(run)
    return row | {"on_change": on_change, "on_fix": on_fix}


async def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--models", default="inkling,nemotron,gemma")
    parser.add_argument("--solutions", type=Path, default=Path(__file__).parent / "data" / "solutions.jsonl")
    parser.add_argument("--first", type=int, help="only so many solutions")
    parser.add_argument("--repeat", type=int, default=1)
    parser.add_argument("--max-cost", type=float, default=1, help="dollars; stops asking above it")
    parser.add_argument("--out", type=Path, default=WORK / "judged.json")
    args = parser.parse_args()
    lines = args.solutions.read_text(encoding="utf-8").splitlines()
    solutions = [row for row in map(json.loads, lines) if row["diff"].strip()][: args.first]
    names = list(dict.fromkeys(s["task"] for s in solutions))
    tasks = dict(zip(names, await asyncio.gather(*(asyncio.to_thread(Task, t) for t in names)), strict=True))
    models = Models(args.max_cost)
    jobs = [
        judge(models, tasks[s["task"]], n, s, m, again)
        for m in args.models.split(",")
        for n, s in enumerate(solutions)
        for again in range(args.repeat)
    ]
    rows = await asyncio.gather(*jobs)
    await models.aclose()
    args.out.write_text(json.dumps(rows, ensure_ascii=False, indent=1), encoding="utf-8")
    for model in args.models.split(","):
        for right in (False, True):
            mine = [r for r in rows if (r["model"], r["right"]) == (model, right)]
            refused = [r for r in mine if r["verdict"] == "WRONG"]
            proven = [r for r in refused if r["on_change"] == "fail"]
            real = [r for r in proven if r["on_fix"] == "ok"]
            line = "%-9s %-5s changes: %d of %d called wrong, %d with a check that fails, %d of these real"
            print(line % (model, "right" if right else "wrong", len(refused), len(mine), len(proven), len(real)))
        mine = [r for r in rows if r["model"] == model and "s" in r]
        if mine:
            print("%-9s usual time %d s" % ("", sorted(r["s"] for r in mine)[len(mine) // 2]))
    print("$%.2f, results in %s" % (models.spent, args.out))


if __name__ == "__main__":
    asyncio.run(main())
