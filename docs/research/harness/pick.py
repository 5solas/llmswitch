"""Who finds the files that have to change, from the request alone?

    uv run python docs/research/harness/pick.py --ways search,gemma,gemma*3,gemma/each,nemotron,inkling

This costs money, except for ``search``. A way is ``search`` (code only: words of the request), MODEL (chooses from a list of
all files with the names in them), MODEL*N (N answers, the files named most often) or MODEL/each (reads every file on its
own and gives marks). ``short`` requests are only the first line of the commit message, ``long`` ones all of it.
"""

from __future__ import annotations

import argparse
import ast
import asyncio
import json
import math
import re
from collections import Counter
from pathlib import Path
from typing import Any

from model import Models
from tasks import TASKS, WORK, Task

SHOWN = 5  # files that a way may name
ABOUT = "You work in a Python 3.14 repository: a local relay between coding tools and LLM servers. Its messages for users are Korean."
LIST = (
    ABOUT
    + """

# Request
%s

# All source files with the names defined in them
%s

# Your task
Which of these files have to be changed for the request? Name at most %d, the most likely first. Answer with a JSON list of paths and nothing else."""
)
EACH = (
    ABOUT
    + """

# Request
%s

# One of its files
%s

# Your task
How likely is it that this file has to be changed for the request? Answer with one whole number from 0 (surely not) to 100 (surely) and nothing else."""
)
EMPTY = set(
    "a an and are as at be but by do for from has have in into is it its keep no not of on only or that the to use was when with".split()
)


def words(text: str) -> list[str]:
    """Parts of names count on their own; plural and past forms count as the word itself."""
    parts = re.findall(r"[A-Z]?[a-z]+|[A-Z]+(?![a-z])|\d+|[가-힣]+", text)
    return [re.sub(r"(?<=\w{3})(ing|ed|es|s)$", "", p.lower()) for p in parts if p.lower() not in EMPTY]


def outline(path: str, source: str) -> str:
    tree = ast.parse(source)
    names = []
    for node in tree.body:
        if isinstance(node, ast.ClassDef):
            inside = [n.name for n in node.body if isinstance(n, ast.FunctionDef | ast.AsyncFunctionDef)]
            names.append("%s(%s)" % (node.name, ", ".join(n for n in inside if not n.startswith("__"))))
        elif isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef):
            names.append(node.name)
    about = (ast.get_docstring(tree) or "").split("\n")[0]
    return "%s: %s\n    %s" % (path, about, "; ".join(names))


def by_search(files: dict[str, str], request: str) -> list[str]:
    """BM25 over the words of the request; words in the path count three times."""
    bags = {p: Counter(words(text) + 3 * words(p)) for p, text in files.items()}
    size = {p: sum(bag.values()) for p, bag in bags.items()}
    usual = sum(size.values()) / len(size)
    seen = Counter(w for bag in bags.values() for w in bag)

    def mark(path: str) -> float:
        bag, total = bags[path], 0.0
        for w in set(words(request)):
            rare = math.log(1 + (len(files) - seen[w] + 0.5) / (seen[w] + 0.5))
            total += rare * bag[w] * 2.2 / (bag[w] + 1.2 * (0.25 + 0.75 * size[path] / usual))
        return total

    return sorted(files, key=mark, reverse=True)


async def by_list(models: Models, model: str, files: dict[str, str], request: str) -> list[str]:
    listed = "\n".join(outline(p, text) for p, text in files.items())
    message, _ = await models.ask(model, [{"role": "user", "content": LIST % (request, listed, SHOWN)}], 32768)
    said = (message or {}).get("content") or ""
    return list(dict.fromkeys(p for p in re.findall(r"llmswitch/[\w./-]+\.py", said) if p in files))


async def by_each(models: Models, model: str, files: dict[str, str], request: str) -> list[str]:
    async def one(path: str) -> int:
        shown = '<file path="%s">\n%s</file>' % (path, files[path])
        message, _ = await models.ask(model, [{"role": "user", "content": EACH % (request, shown)}], 32768)
        numbers = re.findall(r"\d+", (message or {}).get("content") or "")
        return int(numbers[-1]) if numbers else 0

    marks = await asyncio.gather(*(one(p) for p in files))
    order = dict(zip(files, marks, strict=True))
    return sorted(files, key=lambda p: order[p], reverse=True)


async def choose(models: Models, way: str, files: dict[str, str], request: str) -> list[str]:
    if way == "search":
        return by_search(files, request)[:SHOWN]
    model, _, times = way.partition("*")
    if way.endswith("/each"):
        return (await by_each(models, way.removesuffix("/each"), files, request))[:SHOWN]
    answers = await asyncio.gather(*(by_list(models, model, files, request) for _ in range(int(times or 1))))
    votes: Counter[str] = Counter()
    for answer in answers:
        votes.update({p: 1 + 1 / (10 + at) for at, p in enumerate(answer)})
    return [p for p, _ in votes.most_common(SHOWN)]


async def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--ways", default="search,gemma,gemma*3,gemma/each,nemotron,inkling")
    parser.add_argument("--tasks", default=",".join(TASKS))
    parser.add_argument("--requests", default="short,long")
    parser.add_argument("--max-cost", type=float, default=1, help="dollars; stops asking above it")
    parser.add_argument("--out", type=Path, default=WORK / "picks.json")
    args = parser.parse_args()
    tasks = await asyncio.gather(*(asyncio.to_thread(Task, t) for t in args.tasks.split(",")))
    models = Models(args.max_cost)

    async def one(task: Task, way: str, kind: str) -> dict[str, Any]:
        found = sorted((task.old / "llmswitch").rglob("*.py"))
        files = {p.relative_to(task.old).as_posix(): p.read_text(encoding="utf-8") for p in found}
        request = task.request.split("\n")[0] if kind == "short" else task.request
        named = await choose(models, way, files, request)
        return {"task": task.id, "way": way, "request": kind, "wanted": task.src, "named": named}

    jobs = [one(t, w, k) for w in args.ways.split(",") for k in args.requests.split(",") for t in tasks]
    rows = await asyncio.gather(*jobs)
    await models.aclose()
    args.out.write_text(json.dumps(rows, ensure_ascii=False, indent=1), encoding="utf-8")
    for kind in args.requests.split(","):
        for way in args.ways.split(","):
            mine = [r for r in rows if (r["way"], r["request"]) == (way, kind)]
            parts = [len(set(r["wanted"]) & set(r["named"])) / len(r["wanted"]) for r in mine]
            first = sum(r["named"][:1] != [] and r["named"][0] in r["wanted"] for r in mine)
            line = "%-6s %-14s all files found in %d of %d, on average %d%%, first one right %d"
            print(line % (kind, way, parts.count(1), len(mine), 100 * sum(parts) / len(mine), first))
    print("$%.2f, results in %s" % (models.spent, args.out))


if __name__ == "__main__":
    asyncio.run(main())
