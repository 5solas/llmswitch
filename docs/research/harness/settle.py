"""A check fails on a change. Can a model say which of the two is wrong, and repair it in one answer?

    uv run python docs/research/harness/settle.py --models inkling,nemotron --solutions solutions.jsonl

This costs money. Pairs are the solutions of compare.py and the accepted checks of checks.py that fail on them. What is true
is known from the hidden tests (is the change right?) and from the real fix (does the check let it pass?).
"""

from __future__ import annotations

import argparse
import asyncio
import json
import random
import re
import shutil
import subprocess
from pathlib import Path
from typing import Any

from checks import run_check
from compare import FORMS, Workspace
from model import Models
from tasks import WORK, Task, copy_of, shorten

ANSWER = 65536
DATA = Path(__file__).parent / "data"
PROMPT = """You work in a Python 3.14 repository: a local relay between coding tools and LLM servers. Its messages for users are Korean. The repository has no tests.
Somebody changed the code for the request below. Somebody else, who had not seen that change, wrote a check for the same request. The check does not succeed on the changed code, so the change or the check is wrong, or both.

# Request
%s

# The changed files (complete, as they are now)
%s

# What was changed
```diff
%s
```

# The check, `python check_request.py`
```python
%s
```

# Its output on the changed code
```
%s
```

# Your task
Find out which one is wrong. The change is wrong when behaviour that the request names is missing, or when something is broken that worked before. The check is wrong when a correct change could fail it: it relies on a private name, on a text or a detail that the request does not give, on a stand-in that lacks something, or it contains a mistake of its own.
The first line of your answer is one of: WRONG: change / WRONG: check / WRONG: both
If the change is wrong, repair it with edits of the files as they are now, each in this form:
%s
The old lines are copied exactly from the file, enough of them to occur there only once.
If the check is wrong, give the whole corrected check in one ```python block. It must fail with an assertion on the code before the change and succeed on every correct change."""  # noqa: E501


def change(where: Path, diff: str) -> None:
    subprocess.run(["git", "apply", "-p1", "-"], cwd=where, input=diff.encode(), check=True)


async def settle(models: Models, model: str, task: Task, n: int, row: dict[str, Any], check: dict[str, Any]) -> Any:
    space = await asyncio.to_thread(Workspace, task, "settle-%d-%s" % (n, model))
    await asyncio.to_thread(change, space.where, row["diff"])
    names = [p for p in re.findall(r"^\+\+\+ b/(\S+)", row["diff"], re.M) if (space.where / p).exists()]
    shown = "\n\n".join(
        '<file path="%s">\n%s</file>' % (p, (space.where / p).read_text(encoding="utf-8"))
        for p in dict.fromkeys([*names, *task.src])
    )
    question = PROMPT % (task.request, shown, row["diff"], check["code"], shorten(row["out"], 5000), FORMS["blocks"])
    message, info = await models.ask(model, [{"role": "user", "content": question}], ANSWER)
    said = (message or {}).get("content") or ""
    verdict = (re.findall(r"WRONG:\W*(change|check|both)", said) or ["none"])[0]
    found = {"task": task.id, "arm": row["arm"], "model": model, "verdict": verdict, "said": said} | info
    found |= {"change_right": row["pass"], "check_right": check["valid"]}
    found |= {"change_right_after": row["pass"], "check_right_after": check["valid"]}
    if verdict in ("change", "both"):
        found["made"], _ = await asyncio.to_thread(space.patch, said)
        found["change_right_after"] = await asyncio.to_thread(space.grade)
    codes = re.findall(r"```python\s*\n(.*?)```", said, re.S)
    if verdict in ("check", "both") and codes:

        def run() -> bool:
            kinds = []
            for source in (task.old, task.new):
                where = copy_of(source, "settle-%d-%s-check" % (n, model), "tests", "docs")
                kinds.append(run_check(where, max(codes, key=len))[0])
                shutil.rmtree(where, ignore_errors=True)
            return kinds == ["fail", "ok"]

        found["check_right_after"] = await asyncio.to_thread(run)
    print(task.id, row["arm"], model, "says", verdict, "$%.2f" % models.spent, flush=True)
    return found


async def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--models", default="inkling,nemotron")
    parser.add_argument("--solutions", default=str(DATA / "solutions.jsonl"), help="files, separated by commas")
    parser.add_argument("--checks", type=Path, default=DATA / "checks.json")
    parser.add_argument("--writer", default="inkling", help="use the checks of this model")
    parser.add_argument("--arms", default="", help="only solutions of arms that match this regular expression")
    parser.add_argument(
        "--wrong", type=int, default=99, help="ask about at most so many wrong changes, chosen by chance"
    )
    parser.add_argument("--max-cost", type=float, default=1, help="dollars; stops asking above it")
    parser.add_argument("--out", type=Path, default=WORK / "settled.json")
    args = parser.parse_args()
    rows = [json.loads(s) for f in args.solutions.split(",") for s in Path(f).read_text(encoding="utf-8").splitlines()]
    rows = [r for r in rows if r["diff"].strip() and re.search(args.arms, r["arm"])]
    made = json.loads(args.checks.read_text(encoding="utf-8"))
    checks = {c["task"]: c for c in made if c["accepted"] and c["model"] == args.writer}
    rows = [r for r in rows if r["task"] in checks]
    names = list(dict.fromkeys(r["task"] for r in rows))
    tasks = dict(zip(names, await asyncio.gather(*(asyncio.to_thread(Task, t) for t in names)), strict=True))

    def check_on(n: int, row: dict[str, Any]) -> tuple[str, str]:
        where = copy_of(tasks[row["task"]].old, "settle-%d" % n, "tests", "docs")
        change(where, row["diff"])
        result = run_check(where, checks[row["task"]]["code"])
        shutil.rmtree(where, ignore_errors=True)
        return result

    results = await asyncio.gather(*(asyncio.to_thread(check_on, n, r) for n, r in enumerate(rows)))
    failed = [r | {"out": out} for r, (kind, out) in zip(rows, results, strict=True) if kind != "ok"]
    print(
        "%d of %d changes do not pass; of these %d are right" % (len(failed), len(rows), sum(r["pass"] for r in failed))
    )
    wrong = [r for r in failed if not r["pass"]]
    chosen = random.Random(0).sample(wrong, min(args.wrong, len(wrong)))
    failed = [r for r in failed if r["pass"] or r in chosen]
    models = Models(args.max_cost)
    jobs = [
        settle(models, m, tasks[r["task"]], n, r, checks[r["task"]])
        for m in args.models.split(",")
        for n, r in enumerate(failed)
    ]
    found = await asyncio.gather(*jobs)
    await models.aclose()
    args.out.write_text(json.dumps(found, ensure_ascii=False, indent=1), encoding="utf-8")
    for model in args.models.split(","):
        for right, valid in ((True, False), (True, True), (False, True), (False, False)):
            mine = [f for f in found if (f["model"], f["change_right"], f["check_right"]) == (model, right, valid)]
            says = {v: sum(f["verdict"] == v for f in mine) for v in ("change", "check", "both", "none")}
            line = "%-9s change %-5s check %-5s: %2d pairs, says %s, afterwards %d changes and %d checks right"
            words = ["right" if x else "wrong" for x in (right, valid)]
            after = [sum(f[k] for f in mine) for k in ("change_right_after", "check_right_after")]
            print(line % (model, *words, len(mine), says, *after))
    print("$%.2f, results in %s" % (models.spent, args.out))


if __name__ == "__main__":
    asyncio.run(main())
