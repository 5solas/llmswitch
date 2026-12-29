"""Who solves the tasks: a model alone, or others before it that write a plan or the whole change in one answer?

    uv run python docs/research/harness/compare.py --arms nemotron,plan:inkling>nemotron --tasks 1b41951

This costs money. An arm is what happens before the ">" and the model that then works with tools:
MODEL (alone), context>MODEL (all material, no plan), plan:A>MODEL, patch:A>MODEL (A writes all edits in one answer, MODEL
repairs them when the tests fail), plan:A+patch:B>MODEL, patch:A+patch:B> (B repairs in one answer, too). Without a model
after the ">" nobody works with tools.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import re
import subprocess
import time
from pathlib import Path
from typing import Any

from model import Models
from pick import by_search
from tasks import SOURCES, TASKS, TESTS, WORK, Task, copy_of, run_tests, shorten

ANSWER, LONG_ANSWER, TURNS = 16384, 65536, 80  # tokens, tokens, steps
SYSTEM = """You are a coding agent. You work in a Python 3.14 repository: a local relay between coding tools and LLM servers. Its messages for users are Korean.
Work in small steps with the tools. Do not reason for long before a call: look at the code, make a small edit, run the tests and learn from the result.
Only files below llmswitch/ can be changed. The tests are right and cannot be changed. When the check command succeeds, call finish."""  # noqa: E501
PLAN = """You are the architect. A less capable developer will write the code. They see the same repository, but not your thoughts. Write the plan, not the code: at most 300 words.
Cover: the cause; which function in which file changes and how; every behaviour the new tests check that is easy to miss (exact texts, order, edge cases); what must stay as it is."""  # noqa: E501
PATCH = """You are the developer and get only this one turn: no tools, no questions. Write the complete change as edits and nothing else, each in this form:
%s
The old lines are copied exactly from the file, enough of them to occur there only once. Only files below llmswitch/ can be changed. A new file has no old lines. Every behaviour that %s has to work, everything else has to stay as it is."""  # noqa: E501
FORMS = {
    "tags": """<edit path="llmswitch/example.py">
<old>
old lines
</old>
<new>
new lines
</new>
</edit>""",
    "blocks": """llmswitch/example.py
<<<<<<< SEARCH
old lines
=======
new lines
>>>>>>> REPLACE""",
}
REPAIR = """

# Work so far
Another developer has already made these edits in one go, without running anything:
%s
%s
Do not start over. Find out what is still missing or wrong and repair it.

# Result of the check now
```
%s
```"""
CUT = "Your answer was cut at its longest length before a tool call. Decide now: make one small tool call as the next step."


def tool(name: str, description: str, required: list[str], **props: Any) -> dict[str, Any]:
    parameters = {"type": "object", "properties": props, "required": required}
    return {"type": "function", "function": {"name": name, "description": description, "parameters": parameters}}


S, N = {"type": "string"}, {"type": "integer"}
NAMES = {"type": "array", "items": S}
TOOLS = [
    tool(
        "read_file",
        "Read a text file, or only some of its lines. Long files are cut after 400 lines.",
        ["path"],
        path=S,
        first_line=N,
        last_line=N,
    ),
    tool(
        "search",
        "Find a regular expression in the .py files below a folder. Returns path:line: text.",
        ["pattern"],
        pattern=S,
        folder=S,
    ),
    tool(
        "edit_file",
        "Replace old_text by new_text. old_text must be copied exactly from the file and occur only once.",
        ["path", "old_text", "new_text"],
        path=S,
        old_text=S,
        new_text=S,
    ),
    tool(
        "run_tests",
        "Run python -m unittest with these names, such as tests.test_state or tests.test_state.SomeCase.test_x.",
        ["names"],
        names=NAMES,
    ),
    tool("finish", "Say that the task is done, with a short summary.", ["summary"], summary=S),
]


def edits_of(answer: str) -> list[tuple[str, str, str]]:
    """(path, old, new) in either form, also when a model closes a part with the wrong tag or names a file only once."""
    found = []
    for path, body in re.findall(r'<edit path="([^"]+)">(.*?)(?=<edit path=|\Z)', answer, re.S):
        parts = re.match(r"\s*<old>\n?(.*?)(?:</old>|</new>)?\s*<new>\n?(.*?)(?:</\w+>|\Z)", body, re.S)
        found += [(path, parts[1], parts[2])] if parts else [(path, "(not readable)", "")]
    path, at = "", 0
    for block in re.finditer(r"^<{5,9} ?SEARCH[^\n]*\n(.*?)^={5,9}[^\n]*\n(.*?)^>{5,9}", answer, re.S | re.M):
        path = (re.findall(r"llmswitch/[\w./-]+", answer[at : block.start()]) or [path])[-1]
        found.append((path, block[1], block[2]))
        at = block.end()
    return found


def material(task: Task, kind: str, limit: int = 160_000) -> str:
    """What the planner sees. Without the tests: the files to change, or those that a search finds (``limit`` characters)."""
    if kind == "tests":
        return task.text
    shown = task.sources
    if kind == "search":
        found = sorted((task.old / "llmswitch").rglob("*.py"))
        files = {p.relative_to(task.old).as_posix(): p.read_text(encoding="utf-8") for p in found}
        parts, left = [], limit
        for path in by_search(files, task.request):
            if len(files[path]) <= left:
                parts.append('<file path="%s">\n%s</file>' % (path, files[path]))
                left -= len(files[path])
        shown = "\n\n".join(parts)
    head = task.text.split("\n\n# Task\n")[0] + " It has no tests."
    return "%s\n\n# Task\n%s\n\n# Source files (complete)\n%s" % (head, task.request, shown)


def after_a_patch(task: Task, space: Workspace, note: str) -> str:
    """The material for a second patch: the files as they are now instead of the old ones, and the failing tests."""
    now = "\n\n".join(
        '<file path="%s">\n%s</file>' % (f, (space.where / f).read_text(encoding="utf-8")) for f in task.src
    )
    tests = task.text.split(TESTS, 1)[1].split("\n\n# Result of `python -m unittest", 1)[0]
    head = "%s%s%s%s" % (
        task.text.split(SOURCES, 1)[0],
        SOURCES.replace("complete", "complete, as they are now"),
        now,
        TESTS,
    )
    return head + tests + note


class Workspace:
    """The five tools. There is no shell on purpose."""

    def __init__(self, task: Task, name: str) -> None:
        self.task, self.where = task, copy_of(task.old, name)
        self.edits = self.bad_edits = self.test_runs = 0

    def call(self, name: str, args: dict[str, Any]) -> str:
        try:
            return getattr(self, "do_" + name)(**args)
        except (ValueError, TypeError, AttributeError, re.error) as exc:
            return "Error: %s" % exc

    def _file(self, path: str) -> Path:
        full = (self.where / path).resolve()
        if not full.is_relative_to(self.where.resolve()) or not full.is_file():
            raise ValueError("There is no such file: %s" % path)
        return full

    def do_read_file(self, path: str, first_line: int = 1, last_line: int | None = None) -> str:
        lines = self._file(path).read_text(encoding="utf-8").split("\n")
        first = max(1, int(first_line or 1))
        last = min(len(lines), int(last_line or len(lines)), first + 399)
        return "%s, lines %d-%d of %d:\n%s" % (path, first, last, len(lines), "\n".join(lines[first - 1 : last]))

    def do_search(self, pattern: str, folder: str = ".") -> str:
        root, found = self.where.resolve(), []
        for file in sorted((self.where / (folder or ".")).resolve().rglob("*.py")):
            if "home" in file.parts or not file.is_relative_to(root):
                continue
            for n, line in enumerate(file.read_text(encoding="utf-8", errors="replace").split("\n"), 1):
                if re.search(pattern, line):
                    found.append("%s:%d: %s" % (file.relative_to(root).as_posix(), n, line.strip()[:200]))
        more = "\n... %d more" % (len(found) - 60) if len(found) > 60 else ""
        return "\n".join(found[:60]) + more if found else "Nothing found."

    def do_edit_file(self, path: str, old_text: str, new_text: str) -> str:
        self.edits += 1
        if not path.replace("\\", "/").removeprefix("./").startswith("llmswitch/"):
            raise ValueError("Only files below llmswitch/ can be changed.")
        file = self._file(path)
        text = file.read_text(encoding="utf-8")
        count = text.count(old_text) if old_text else 0
        if count != 1:
            self.bad_edits += 1
            return "Error: old_text was found %d times instead of once. Nothing was changed." % count
        file.write_text(text.replace(old_text, new_text), encoding="utf-8", newline="\n")
        return "Changed."

    def patch(self, answer: str) -> tuple[int, list[str]]:
        """(edits made, what is wrong with the others)"""
        edits, refused = edits_of(answer), []
        for path, old, new in edits:
            file = self.where / path
            if not old.strip() and path.startswith("llmswitch/") and not file.exists():
                file.parent.mkdir(parents=True, exist_ok=True)
                file.write_text(new, encoding="utf-8", newline="\n")
                continue
            said = self.call("edit_file", {"path": path, "old_text": old, "new_text": new})
            if said != "Changed.":
                refused.append("%s: %s\n%s" % (path, said, old[:300]))
        return len(edits) - len(refused), refused

    def do_run_tests(self, names: list[str]) -> str:
        self.test_runs += 1
        names = [names] if isinstance(names, str) else names
        if not names or not all(re.fullmatch(r"tests(\.\w+)*", str(n)) for n in names):
            raise ValueError("Give names such as tests.test_state")
        ok, out = run_tests(self.where, names)
        return ("OK, all passed.\n" if ok else "FAILED.\n") + shorten(out, 6000)

    def grade(self) -> bool:
        ok, out = run_tests(self.where, self.task.tests)
        bad = re.findall(r"^(?:FAIL|ERROR): \S+ \((tests\.[^)\s]+)\)", out, re.M)
        return ok or bool(bad) and run_tests(self.where, sorted(set(bad)))[0]  # timing under load must not count

    def diff(self) -> str:
        """In the form that ``git apply -p1`` takes."""
        command = ["git", "diff", "--no-index", "--no-color", "old", "new"]
        both = copy_of(self.task.old / "llmswitch", self.where.name + "-diff/old/llmswitch").parents[1]
        copy_of(self.where / "llmswitch", self.where.name + "-diff/new/llmswitch")
        out = subprocess.run(command, cwd=both, capture_output=True).stdout.decode("utf-8", "replace")
        return out.replace("a/old/", "a/").replace("b/new/", "b/")


async def work(models: Models, space: Workspace, model: str, note: str, limit_s: float) -> dict[str, Any]:
    task = space.task
    goal = "# Task\n%s\n\n# Done when this check succeeds (now it fails)\nrun_tests %s\n\nFiles that probably have to change: %s"
    goal %= (task.request, json.dumps(task.tests), ", ".join(task.src))
    messages: list[dict[str, Any]] = [{"role": "system", "content": SYSTEM}, {"role": "user", "content": goal + note}]
    row: dict[str, Any] = {"end": "turns", "turns": 0, "cuts": 0, "out": 0, "cost": 0.0}
    start = time.monotonic()
    while row["turns"] < TURNS and row["end"] == "turns":
        if time.monotonic() - start > limit_s:
            row["end"] = "time"
            break
        message, info = await models.ask(model, messages, ANSWER, TOOLS)
        row["turns"] += 1
        if message is None:
            row["end"] = "error %s" % info["error"]
            break
        row["out"] += info["out"]
        row["cost"] += info["cost"]
        if info["cut"]:
            row["cuts"] += 1
            said = (message.get("content") or "")[:2000] or "(cut while thinking)"
            messages += [{"role": "assistant", "content": said}, {"role": "user", "content": CUT}]
            continue
        calls = message.get("tool_calls") or []
        kept = {"role": "assistant", "content": message.get("content") or ""}
        messages.append(kept | ({"tool_calls": calls} if calls else {}))
        if not calls:
            row["end"] = "said done"
        for call in calls:
            f = call.get("function") or {}
            try:
                args = json.loads(f.get("arguments") or "{}")
            except ValueError as exc:
                result = "Error: the arguments are not valid JSON (%s)." % exc
            else:
                if f.get("name") == "finish":
                    row["end"], result = "finish", "ok"
                else:
                    result = await asyncio.to_thread(space.call, str(f.get("name")), args)
            messages.append({"role": "tool", "tool_call_id": call.get("id") or "", "content": result})
    passed = await asyncio.to_thread(space.grade)
    counts = {"edits": space.edits, "bad_edits": space.bad_edits, "test_runs": space.test_runs}
    return row | counts | {"pass": passed, "s": round(time.monotonic() - start), "diff": space.diff()}


async def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--arms", required=True)
    parser.add_argument("--tasks", default=",".join(TASKS))
    parser.add_argument("--limit", type=float, default=600, help="seconds for each run")
    parser.add_argument("--answer", type=int, default=LONG_ANSWER, help="longest plan or patch in tokens")
    parser.add_argument("--max-cost", type=float, default=2, help="dollars; stops asking above it")
    parser.add_argument("--repeat", type=int, default=1, help="runs of each arm on each task")
    parser.add_argument("--material", choices=("tests", "files", "search"), default="tests", help="see material()")
    parser.add_argument("--edits", choices=FORMS, default="blocks", help="how a patch is written")
    parser.add_argument("--known", type=Path, help="results of an earlier run; its plans and patches are used again")
    parser.add_argument("--out", type=Path, default=WORK / "solutions.jsonl")
    args = parser.parse_args()
    tasks = await asyncio.gather(*(asyncio.to_thread(Task, t) for t in args.tasks.split(",")))
    models, rows = Models(args.max_cost), []
    answers: dict[tuple[str, str, int], asyncio.Future[Any]] = {}  # arms that begin in the same way share them
    for r in map(json.loads, args.known.read_text(encoding="utf-8").splitlines()) if args.known else ():
        steps = r["arm"].rpartition(">")[0].split("+")
        for at, kind in enumerate((step.partition(":")[0] for step in steps), 1):
            if r.get(kind):
                known = asyncio.get_running_loop().create_future()
                known.set_result(({"content": r[kind]}, r[kind + "_info"] | {"cost": 0}))
                answers.setdefault((r["task"], "+".join(steps[:at]), r["n"]), known)

    async def one(task: Task, arm: str, n: int) -> None:
        before, _, model = arm.rpartition(">")
        space = await asyncio.to_thread(
            Workspace, task, re.sub(r"\W+", "-", "%s-%s-%s-%s-%d" % (task.id, arm, args.edits, args.material, n))
        )
        row: dict[str, Any] = {
            "task": task.id,
            "arm": arm,
            "n": n,
            "edits_as": args.edits,
            "material": args.material,
            "pass": False,
        }
        note = ""
        steps = [step for step in before.split("+") if step]
        for at, step in enumerate(steps, 1):
            kind, _, who = step.partition(":")
            if kind == "context":
                note = "\n\n" + SOURCES + task.text.split(SOURCES, 1)[1]
                continue
            if row["pass"]:
                break
            again = "patch" in row  # somebody has already made edits; what they left is repaired
            named = "the new tests check" if args.material == "tests" else "the task names"
            wanted = PLAN if kind == "plan" else PATCH % (FORMS[args.edits], named)
            shown = after_a_patch(task, space, note) if again else material(task, args.material) + note
            question = [{"role": "user", "content": shown + "\n\n# Your answer\n" + wanted}]
            key = task.id, "+".join(steps[:at]), n
            if key not in answers:
                answers[key] = asyncio.ensure_future(models.ask(who, question, args.answer))
            message, info = await answers[key]
            said = (message or {}).get("content") or ""
            row |= {kind + "2" * again: said, kind + "2" * again + "_info": info}
            if kind == "plan":
                note = "\n\n# Plan of the architect, who has read the code and the tests\n" + said if said else ""
            else:
                made, refused = await asyncio.to_thread(space.patch, said)
                row |= {"made": made, "refused": refused, "pass": await asyncio.to_thread(space.grade)}
                row.setdefault("first", row["pass"])
                if not row["pass"] and made and (model or at < len(steps)):
                    left = "\nThese were not made:\n%s\n" % "\n".join(refused) if refused else ""
                    now = await asyncio.to_thread(run_tests, space.where, task.tests)
                    note = REPAIR % (said, left, shorten(now[1], 6000))
        if model and not row["pass"]:
            row |= await work(models, space, model, note, args.limit)
        else:
            row["diff"] = await asyncio.to_thread(space.diff)
        rows.append(row)
        with args.out.open("a", encoding="utf-8") as f:
            f.write(json.dumps(row, ensure_ascii=False) + "\n")
        print(
            task.id, arm, n, "PASS" if row["pass"] else "fail", row.get("end", ""), "$%.2f" % models.spent, flush=True
        )

    arms = args.arms.split(",")
    await asyncio.gather(*(one(t, a, n) for t in tasks for a in arms for n in range(args.repeat)))
    await models.aclose()
    for arm in arms:
        mine = [r for r in rows if r["arm"] == arm]
        first = ", %d of them without a repair" % sum(r.get("first", False) for r in mine) if "patch:" in arm else ""
        print("%-40s %d of %d%s" % (arm, sum(r["pass"] for r in mine), len(mine), first))
    print("$%.2f, results in %s" % (models.spent, args.out))


if __name__ == "__main__":
    asyncio.run(main())
