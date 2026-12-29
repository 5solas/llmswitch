"""Step 1 of the harness: three assumptions that are measured before anything is built (handover document, chapter 9).

    uv run python docs/research/harness/measure.py write            # A: whole changes from the request and approved examples
    uv run python docs/research/harness/measure.py small --tasks small             # free: checks the smaller tasks
    uv run python docs/research/harness/measure.py write --tasks small             # A again, with them
    uv run python docs/research/harness/measure.py inputs           # for B: Nemotron writes calls to compare old and new code
    uv run python docs/research/harness/measure.py changes          # for B, free: right and wrong changes that pass the examples
    uv run python docs/research/harness/measure.py review --by inkling,nemotron:done,nemotron:kept          # B
    uv run python docs/research/harness/measure.py twins --tasks small             # D: values of two separate changes
    uv run python docs/research/harness/measure.py faults           # C: programs that notice planted faults
    ... --dry                                                       # asks nobody, says what it would cost at most

This costs money. An answer that was paid for is kept in the folder ``step1`` of WORK and used again, so a run that was
stopped goes on where it was. Programs that a model wrote run without network, other programs and the user's folders.
"""

from __future__ import annotations

import argparse
import ast
import asyncio
import hashlib
import json
import lzma
import random
import re
import shutil
import statistics
import textwrap
import threading
import time
from collections import Counter, defaultdict
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from pathlib import Path
from typing import Any

from compare import Workspace, edits_of
from look import EXAMPLES, NONE, STOPPED, Item, Program, parse, same, values
from mistakes import Old, apply
from model import PRICES, Models, spent_before
from pick import by_search
from tasks import TASKS, WORK, copy_of, git

DATA = Path(__file__).with_name("data")
SMALL = DATA / "small"  # parts of the tasks: at most 4 examples and 2 files each
STEP = WORK / "step1"
LONG = 131072  # tokens of one answer, as the company's server allows
MATERIAL = 80_000 * 3.4  # characters that are about 80,000 tokens
INPUTS, GROUPS = 40, 40
STEP_LIMIT = 10.0  # dollars for all runs of this program together
NO_CALL = [
    "오류: " + kind
    for kind in (
        "NameError",
        "ImportError",
        "ModuleNotFoundError",
        "SyntaxError",
        "IndentationError",
        "PermissionError",
    )
]
ABOUT = (
    "a Python 3.14 repository: a local relay between coding tools and LLM servers. Its messages for users are Korean."
)
HOW = """Each number is run in a process of its own: first PREPARE, then SETUP, then EXPR. The value is the repr of EXPR. "오류: X" means that an exception of class X came out, "없음" that a name does not exist yet, "멈춤" that it did not end within 20 seconds."""  # noqa: E501

WRITE = """You are the developer of {about} You get only this one turn: no tools, no questions. Write the complete change.

# Request
{request}

# Approved examples
The user approved these values. {how} NOW is what the code gives today, WANT is what it has to give after your change.
They show only a part. Everything that the request says has to work, for other inputs too, and everything that it does not mention has to stay as it is. Both are checked with values that you do not see.
{new}{examples}

# Source files
A search chose these files. The repository has more, but these are probably enough.
{files}

# Your answer
Edits in exactly this form, and nothing else:
FILES: ["llmswitch/example.py"]
llmswitch/example.py
<<<<<<< SEARCH
the lines to replace, copied exactly from the file
=======
the new lines
>>>>>>> REPLACE
=== END ===
- FILES lists every file that you change. The path stands above every block, also when the same file is changed again.
- The lines under SEARCH occur exactly once in the file. Take only as many lines as that needs.
- A new file has nothing under SEARCH.
- Change only files below llmswitch/, and only what the request needs.
- Leave nothing open: no TODO, no "rest unchanged".
- The last line is === END ===. Without it nothing of your answer is used."""  # noqa: E501

COMPARE = """A change is planned in {about} The repository has no tests. Write calls that show how the code behaves today, so that the same calls can be run after the change and every value that became different is seen.

# The planned change
{request}

# Calls that exist already
{how}
{examples}

# Files that the change is probably about
{files}

# Your answer
{number} further calls in the same form, without WHAT, NOW and WANT:
=== PREPARE
imports and small helper functions; nothing from above is loaded, so copy the helpers that you use
=== EXAMPLE 1
SETUP: what only this call needs (may be left out)
EXPR: one Python expression
=== EXAMPLE 2
...
=== END ===
- About half of them: inputs that the change is about, and those right beside a limit that it names.
- The other half: what else the functions of these files do and what the change must not touch: ordinary, empty, very long and wrong input, a file or variable that is missing, the same call twice inside one EXPR.
- Order them so that neighbours differ in one thing only.
- Call names that do not begin with "_". Replace nothing (no mock, patch or setattr) except as the calls above do it.
- The value is short, says something, and is the same every time: no time, random number, address or temporary path in it. Return tuples, texts and numbers, not objects.
- Do not read source files. Reach no other computer, start no other program.
- Do not reason for long. The last line is === END ===."""  # noqa: E501

REVIEW = """You review a change to {about} The repository has no tests. Somebody else wrote the change.

# Request
{request}

# Approved examples
The user approved these values. {how} NOW was the value before the change, WANT is what it has to be, IS is what the changed code gives.
{new}{examples}

# Files before the change (complete)
{files}

# The change
```diff
{diff}
```

# Values outside the examples that became different
{same_calls} Neighbouring calls with the same difference are one group.
{groups}

# Your task
{task}
A problem counts only when it can be run. For each one give a call that shows it: {prepares} first, then your SETUP, then EXPR, on the changed code. RIGHT is the exact value that a right change gives there, written as Python writes it with repr, or "오류: X". RIGHT has to follow from one of these: the value before the change, an approved example, or the words of the request that you copy exactly into QUOTE. Details that the request leaves open are not problems, nor are style, names, comments, missing tests or what might be better.
The change gives the approved values, so it may well be right. Say "ok" when every difference is requested and you find no problem that you can show.

# Your answer
Exactly these lines, and nothing after them{change_line}
PROBLEM 1
QUOTE: words of the request, copied exactly (empty when RIGHT is a value from before the change or from an example)
SETUP: what the call needs (may be empty, may have several lines)
EXPR: one Python expression
RIGHT: its right value
VERDICT: ok | problems
=== END ===
- At most three PROBLEM parts, the worst first. None when there is no problem."""  # noqa: E501
CHANGE_LINE = """. One CHANGE line for every group above, in one of these two forms:
CHANGE 1: requested - the words of the request that ask for it
CHANGE 1: not requested - why"""
TASK_OF = {
    "": "1. Say for every group of different values whether the request asks for this difference.\n"
    "2. Find what the request asks for and the change does not do, and what worked before and is broken now. Go through "
    "the request sentence by sentence, then through the change line by line.",
    "done": "Your only question: is everything that the request asks for really done? Go through the request sentence by "
    "sentence. For each one find the lines of the change that do it, and think of an input for which they do not. Whoever "
    "wrote this often says that work is done when a part of it is missing.",
    "kept": "Your only question: did the change alter something that nobody asked for, or break something that worked? Go "
    "through the change line by line. For each line think of who calls it and of an input that worked before and does not "
    "now. Whether the request is fulfilled is somebody else's question.\n"
    "Say also for every group of different values whether the request asks for this difference.",
}

NOTICE = """You write a program that notices when the behaviour of a file changes. It belongs to {about} The repository has no tests. The program only shows values; whether they are right is not its question.

# The file {name}
{file}

# Where other files use it
{users}

# Faults that nobody notices yet
Each one was planted alone into a copy of the file. Your program notices a fault when at least one value differs.
{faults}

# Your answer
Up to {number} calls. {how}
=== PREPARE
imports and small helper functions
=== EXAMPLE 1
SETUP: what only this call needs (may be left out)
EXPR: one Python expression
=== EXAMPLE 2
...
=== END ===
- For each fault think of an input for which the line with the fault decides the value. One call may notice several faults.
- Include unusual situations: an environment variable that is set or missing, an empty or damaged file, a folder that is missing, the same call twice inside one EXPR.
- Call names that do not begin with "_". Replace nothing (no mock, patch or setattr). Setting os.environ and writing into a folder made with tempfile.mkdtemp() is fine. The home folder of the program is empty.
- The value is short, says something, and is the same every time: no time, random number, address or temporary path in it. Return tuples, texts and numbers, not objects.
- Do not read source files, do not look at the code of a function. Reach no other computer, start no other program.
- The last line is === END ===."""  # noqa: E501


# ---- asking, and keeping what was paid for


class Paid:
    def __init__(self, max_cost: float, run: str, dry: bool) -> None:
        self.models, self.dry, self.would = Models(min(max_cost, STEP_LIMIT - spent_before()), run), dry, 0.0
        STEP.mkdir(parents=True, exist_ok=True)

    async def ask(self, key: str, model: str, prompt: str, limit: int = LONG) -> dict[str, Any] | None:
        """The answer and its numbers, or None after an error. ``key`` names the file it is kept in."""
        asked = hashlib.sha256(("%s %d %s" % (model, limit, prompt)).encode()).hexdigest()
        file = STEP / ("%s.%s.json" % (re.sub(r"[^\w.-]+", "-", key), asked[:8]))
        if file.exists():
            return json.loads(file.read_text(encoding="utf-8"))
        if self.dry:
            price = PRICES[model]
            usual = 40_000 if model == "inkling" else 30_000
            cost = (len(prompt) / 3.4 * price[0] + usual * price[1]) / 1e6
            self.would += cost
            print("%-40s %7d characters, about $%.3f" % (key, len(prompt), cost))
            return None
        message, info = await self.models.ask(model, [{"role": "user", "content": prompt}], limit)
        if message is None:
            print(key, "no answer:", info["error"], flush=True)
            return None
        if info["end"] == "broken":
            print(key, "the connection broke off after %d tokens; run again to ask again" % info["out"], flush=True)
            return None
        kept = {"asked": asked, "model": model, "said": message.get("content") or ""} | info
        file.write_text(json.dumps(kept, ensure_ascii=False, indent=1), encoding="utf-8")
        print("%-40s %6d in, %6d out, %4d s, $%.3f%s" % (
            key, info["in"], info["out"], info["s"], info["cost"], ", CUT" if info["cut"] else ""), flush=True)  # fmt: skip
        return kept

    async def end(self) -> None:
        await self.models.aclose()
        print("would cost about $%.2f" % self.would if self.dry else "this run: $%.2f" % self.models.spent)


# ---- what every part needs


class Job:
    """One task with its approved examples. Everything here is free."""

    def __init__(self, name: str) -> None:
        self.commit, self.id = name.split("-")[0], name  # "ffe0938-a" is a part of ffe0938, with a request of its own
        file = (EXAMPLES if name == self.commit else SMALL) / (name + ".txt")
        self.old, self.program = Old(self.commit), parse(file.read_text(encoding="utf-8"))
        self.task = self.old.task
        self.request = self.program.head.get("REQUEST", [self.task.request])[0]
        names = self.program.head["HIDDEN"]
        self.hidden = {test for test in self.old.wanted if test.rsplit(".", 1)[1] in names}
        where = self.copy("now")
        self.now = values(where, self.program, alone=True)
        shutil.rmtree(where, ignore_errors=True)
        found = sorted((self.task.old / "llmswitch").rglob("*.py"))
        self.files = {p.relative_to(self.task.old).as_posix(): p.read_text(encoding="utf-8") for p in found}

    @property
    def picked(self) -> list[str]:
        """The files that Nemotron named for the request in the earlier measurement."""
        with lzma.open(DATA / "answers.json.xz") as file:
            picks = json.loads(file.read())["picks"]
        mine = [r for r in picks if (r["task"], r["way"], r["request"]) == (self.commit, "nemotron", "long")]
        return [name for name in dict.fromkeys(mine[0]["named"]) if name in self.files]

    def run(
        self, name: str, program: Program, diff: str = "", new: bool = False, guarded: bool = True
    ) -> dict[str, str]:
        """The values in a fresh copy, each in a process of its own."""
        if not program.items:
            return {}
        where = self.copy(name, diff, new)
        found = values(where, program, alone=True, guarded=guarded)
        shutil.rmtree(where, ignore_errors=True)
        return found

    def copy(self, name: str, diff: str = "", new: bool = False) -> Path:
        where = copy_of(self.task.new if new else self.task.old, "m-%s-%s" % (self.id, name))
        if diff:
            apply(where, diff)
        return where

    def shown(self, *more: dict[str, str]) -> str:
        """The examples as text. ``more`` are further values: those of a changed source."""
        parts = ["=== PREPARE\n" + self.program.prepare.rstrip()]
        for n, item in self.program.items.items():
            rows = [("WHAT", item.what), ("SETUP", item.setup), ("EXPR", item.expr), ("NOW", self.now[n])]
            rows += [("WANT", item.want), *(("IS", found[n]) for found in more)]
            parts.append("=== EXAMPLE %s\n%s" % (n, "\n".join("%s: %s" % row for row in rows if row[1])))
        return "\n".join(parts)

    def new_names(self) -> str:
        names = self.program.head["NEW"]
        return "New names with exactly this form belong to it: %s\n" % ", ".join(names) if names else ""

    def grade(self, diff: str, name: str) -> dict[str, Any]:
        """``right``: what worked still works, the hidden tests pass and the examples too. A test fails when it fails twice."""
        found: dict[str, Any] = {}
        for kind, before, wanted in (("broke", True, self.old.stays), ("missing", False, self.hidden)):
            left = set(wanted)  # what has not passed yet
            for _ in range(2):
                ran = self.old.on(self.task.old, "m-%s-%s-%s" % (self.id, name, kind), old_tests=before, diff=diff)
                left = {test for test in left if not ran.get(test)}
                if not left:
                    break
            found[kind] = sorted(left)
        where = self.copy(name + "-examples", diff)
        gives = values(where, self.program, alone=True)
        shutil.rmtree(where, ignore_errors=True)
        failed = [n for n, item in self.program.items.items() if not same(gives[n], item.want)]
        return found | {
            "examples_wrong": failed,
            "gives": gives,
            "right": not (failed or found["broke"] or found["missing"]),
        }


def as_files(files: dict[str, str], names: list[str]) -> str:
    return "\n\n".join('<file path="%s">\n%s</file>' % (name, files[name]) for name in names)


def material(job: Job) -> list[str]:
    """What Nemotron picked, then what a search for the words of the request finds."""
    names, left = [], MATERIAL
    for name in dict.fromkeys([*job.picked, *by_search(job.files, job.request)]):
        if name in job.files and len(job.files[name]) <= left:
            names.append(name)
            left -= len(job.files[name])
    return names


def load_jobs(names: list[str]) -> dict[str, Job]:
    with ThreadPoolExecutor(6) as pool:
        return dict(zip(names, pool.map(Job, names), strict=True))


def share(rows: list[dict[str, Any]], good: Callable[[dict[str, Any]], bool]) -> str:
    """How many are good, and the mean over the tasks, each with the same weight."""
    tasks: dict[str, list[bool]] = defaultdict(list)
    for row in rows:
        tasks[row["task"]].append(good(row))
    if not rows:
        return "none"
    each = statistics.mean(sum(found) / len(found) for found in tasks.values())
    return "%d of %d, %.0f%% over %d tasks" % (sum(map(good, rows)), len(rows), 100 * each, len(tasks))


# ---- A: the whole change in one answer


async def write(args: argparse.Namespace, paid: Paid) -> None:
    jobs = await asyncio.to_thread(load_jobs, args.tasks)

    async def one(job: Job, n: int) -> dict[str, Any] | None:
        names = material(job)
        prompt = WRITE.format(
            about=ABOUT, request=job.request, how=HOW, new=job.new_names(), examples=job.shown(),
            files=as_files(job.files, names),
        )  # fmt: skip
        answer = await paid.ask("write-%s-%s-%d" % (args.model, job.id, n), args.model, prompt)
        if answer is None:
            return None
        row = {"task": job.id, "n": n, "out": answer["out"], "whole": "\n=== END ===" in answer["said"], "refused": []}
        row |= {"asked_for": job.program.head["FILES"], "had_all_files": set(job.program.head["FILES"]) <= set(names)}
        if not row["whole"]:
            return row | {"right": False, "examples_wrong": ["cut"], "broke": [], "missing": [], "diff": ""}

        def grade() -> dict[str, Any]:
            space = Workspace(job.task, "m-write-%s-%s-%d" % (args.model, job.id, n))
            _, row["refused"] = space.patch(answer["said"])
            if row["refused"]:  # then nothing is applied (rules, chapter 7)
                return {"right": False, "examples_wrong": ["refused"], "broke": [], "missing": [], "diff": ""}
            diff = space.diff()
            changed = sorted(dict.fromkeys(path for path, _, _ in edits_of(answer["said"])))
            if not diff.strip():
                return {"right": False, "examples_wrong": ["no change"], "broke": [], "missing": [], "diff": ""}
            return job.grade(diff, "write-%s-%d" % (args.model, n)) | {"diff": diff, "files": changed}

        try:
            return row | await asyncio.to_thread(grade)
        except Exception as error:
            print(job.id, n, "could not be graded:", repr(error)[:300], flush=True)
            return None

    rows = [r for r in await asyncio.gather(*(one(j, n) for j in jobs.values() for n in range(args.repeat))) if r]
    if not rows:
        return
    kind = "-small" if args.tasks[0] not in TASKS else ""
    (STEP / ("write-result-%s%s.json" % (args.model, kind))).write_text(
        json.dumps(rows, ensure_ascii=False, indent=1), encoding="utf-8"
    )
    print()
    for row in sorted(rows, key=lambda r: (args.tasks.index(r["task"]), r["n"])):
        said = "RIGHT" if row["right"] else "wrong"
        said += (
            ", examples ok" if not row["examples_wrong"] else ", examples wrong: %s" % ",".join(row["examples_wrong"])
        )
        for kind in ("broke", "missing", "refused"):
            said += ", %s %d" % (kind, len(row[kind])) if row[kind] else ""
        print("%s %d %s" % (row["task"], row["n"], said))
    print("\nright, hidden values too:", share(rows, lambda r: r["right"]))
    print("all examples right:      ", share(rows, lambda r: not r["examples_wrong"]))
    print("examples right, hidden values wrong:", share(rows, lambda r: not r["examples_wrong"] and not r["right"]))


async def small(args: argparse.Namespace, paid: Paid) -> None:
    """Free: is every small task right? Its own .diff, a part of the true fix, has to be graded as right."""

    def look(job: Job) -> str:
        diff, head = (SMALL / (job.id + ".diff")).read_text(encoding="utf-8"), job.program.head
        files = sorted(set(re.findall(r"^--- a/(\S+)$", diff, re.M)))
        found = job.grade(diff, "small")
        changed = sum(not same(job.now[n], item.want) for n, item in job.program.items.items())
        bad = [name for name in head["HIDDEN"] if name not in {test.rsplit(".", 1)[1] for test in job.hidden}]
        ok = found["right"] and changed and not bad and job.hidden and len(files) <= 2 and len(job.program.items) <= 4
        ok = ok and files == sorted(head["FILES"]) and job.program.whole
        text = "%s %s: %d examples, %d change, files %s, %d hidden" % (
            job.id, "OK" if ok else "NOT OK", len(job.program.items), changed, files, len(job.hidden))  # fmt: skip
        rows = [text] + ["  no such hidden test: %s" % name for name in bad]
        rows += ["  %s: %s" % (kind, found[kind]) for kind in ("broke", "missing") if found[kind]]
        rows += ["  example %s gives %s" % (n, found["gives"][n][:600]) for n in found["examples_wrong"]]
        return "\n".join(rows)

    jobs = await asyncio.to_thread(load_jobs, args.tasks)
    with ThreadPoolExecutor(4) as pool:
        for text in pool.map(look, jobs.values()):
            print(text, flush=True)


# ---- for B: changes that pass the approved examples, as every change does that the harness gives to a review


def stored() -> list[dict[str, Any]]:
    """Every different change that a model wrote in one of the measurements, the newest first."""
    with lzma.open(DATA / "answers.json.xz") as file:
        answers = json.loads(file.read())
    rows = []
    for file in STEP.glob("write-result-*.json"):
        rows += [row | {"from": "write"} for row in json.loads(file.read_text(encoding="utf-8"))]
    rows += [
        json.loads(line) | {"from": "solutions"}
        for line in (DATA / "solutions.jsonl").read_text(encoding="utf-8").splitlines()
    ]
    rows += [row | {"from": key} for key in answers if re.match(r"r\d-", key) for row in answers[key]]
    found = {}
    for row in rows:
        diff = row.get("diff") or ""
        sha = hashlib.sha256((row["task"] + diff).encode()).hexdigest()[:12]
        if diff.strip() and "gemma" not in row.get("arm", ""):
            found.setdefault(sha, {"task": row["task"], "sha": sha, "from": row["from"], "diff": diff})
    return list(found.values())


def spoiled(job: Job, wanted: int) -> list[dict[str, Any]]:
    """The true fix with one small fault in a line that it changed: passes the examples, fails a hidden test."""
    from plant import candidates, planted_in

    options = []
    for file in job.program.head["FILES"]:
        new = (job.task.new / file).read_bytes()
        old = (job.task.old / file).read_text(encoding="utf-8").split("\n") if (job.task.old / file).exists() else []
        added = {n for n, line in enumerate(new.decode("utf-8").split("\n"), 1) if line.strip() and line not in old}
        for kind, node, text, inside in candidates(ast.parse(new)):
            if node.lineno in added:
                options.append((file, planted_in(new, node, text), "%s, line %d in %s" % (kind, node.lineno, inside)))
    random.Random(job.id).shuffle(options)

    def tried(at: int) -> dict[str, Any] | None:
        file, data, what = options[at]
        space = Workspace(job.task, "m-spoil-%s-%d" % (job.id, at))
        for name in job.program.head["FILES"]:
            (space.where / name).write_bytes(data if name == file else (job.task.new / name).read_bytes())
        gives = values(space.where, job.program, alone=True)
        diff = space.diff()
        shutil.rmtree(space.where, ignore_errors=True)
        if any(not same(gives[n], item.want) for n, item in job.program.items.items()):
            return None
        graded = job.grade(diff, "spoil-%d" % at)
        if graded["right"] or graded["examples_wrong"]:
            return None
        sha = hashlib.sha256((job.id + diff).encode()).hexdigest()[:12]
        return {"task": job.id, "sha": sha, "from": "made: " + what, "diff": diff} | graded

    found: list[dict[str, Any]] = []
    with ThreadPoolExecutor(4) as pool:
        for start in range(0, min(len(options), 32), 4):
            if len(found) < wanted:
                found += [row for row in pool.map(tried, range(start, min(start + 4, len(options)))) if row]
    return found[:wanted]


async def changes(args: argparse.Namespace, paid: Paid) -> None:
    """For each task ``--each`` right ones, and up to four wrong ones by models; made ones only fill up to ``--each``."""
    jobs = await asyncio.to_thread(load_jobs, args.tasks)
    known_file = DATA / "graded.json"
    known = json.loads(known_file.read_text(encoding="utf-8")) if known_file.exists() else {}
    rows = [row for row in stored() if row["task"] in jobs]
    with ThreadPoolExecutor(6) as pool:
        fresh = [row for row in rows if row["sha"] not in known]
        for row, graded in zip(
            fresh, pool.map(lambda r: jobs[r["task"]].grade(r["diff"], r["sha"]), fresh), strict=True
        ):
            known[row["sha"]] = {"task": row["task"], "from": row["from"]}
            known[row["sha"]] |= {key: graded[key] for key in ("right", "examples_wrong", "broke", "missing")}
        known_file.write_text(json.dumps(known, indent=1), encoding="utf-8")

    def kinds(name: str) -> list[dict[str, Any]]:
        """The wrong ones that pass the examples, but not the same mistake twice."""
        found: dict[str, dict[str, Any]] = {}
        for row in passing[name]:
            if not row["right"]:
                found.setdefault(str(row["broke"] + row["missing"]), row)
        return list(found.values())[:4]

    def more(name: str) -> list[dict[str, Any]]:
        """Made ones, where models have not written enough. Kept, because looking for them takes minutes."""
        file, start = STEP / ("made-%s-%d.json" % (name, args.each)), time.monotonic()
        if not file.exists():
            found = spoiled(jobs[name], max(0, args.each - len(kinds(name))))
            file.write_text(json.dumps(found, ensure_ascii=False, indent=1), encoding="utf-8")
            print("%s: %d made in %d s" % (name, len(found), time.monotonic() - start), flush=True)
        return json.loads(file.read_text(encoding="utf-8"))

    passing = {
        name: [r | known[r["sha"]] for r in rows if r["task"] == name and not known[r["sha"]]["examples_wrong"]]
        for name in jobs
    }
    with ThreadPoolExecutor(4) as pool:
        made = dict(zip(jobs, pool.map(more, jobs), strict=True))
    chosen = []
    for name, mine in passing.items():
        right = [row for row in mine if row["right"]][: args.each]
        if not right:
            diff = git("show", "--format=", name, "--", "llmswitch").decode("utf-8")
            right = [{"task": name, "sha": "fix-" + name, "from": "the true fix", "right": True, "diff": diff}]
        wrong = kinds(name)
        wrong += made[name][: max(0, args.each - len(wrong))]
        chosen += right + wrong
        print(name, "right:", [row["from"] for row in right], "wrong:", [row["from"] for row in wrong], flush=True)
    args.changes.write_text(json.dumps(chosen, ensure_ascii=False, indent=1), encoding="utf-8")
    print("%d right, %d wrong" % (sum(row["right"] for row in chosen), sum(not row["right"] for row in chosen)))


# ---- B: a review with examples and with a comparison of old and new


UNSTABLE = "(another value at every run)"
PRIVATE = re.compile(r"_[a-zA-Z]|__(?!name__)")
REPLACES = {"inspect", "getsource", "mock", "patch", "setattr"}


def leans(code: str) -> set[str]:
    """Private names and tools that replace parts, as far as the code really uses them: texts and own names are fine."""
    try:
        tree = ast.parse(code)
    except SyntaxError:
        return set()  # running it shows the error
    own = {node.id for node in ast.walk(tree) if isinstance(node, ast.Name) and isinstance(node.ctx, ast.Store)}
    own |= {
        node.name for node in ast.walk(tree) if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef))
    }
    own |= {node.arg for node in ast.walk(tree) if isinstance(node, ast.arg)}
    used = {node.id for node in ast.walk(tree) if isinstance(node, ast.Name)} - own
    used |= {node.attr for node in ast.walk(tree) if isinstance(node, ast.Attribute)}
    names = [node for node in ast.walk(tree) if isinstance(node, (ast.Import, ast.ImportFrom))]
    used |= {part for node in names for alias in node.names for part in alias.name.split(".")}
    return {name for name in used if PRIVATE.match(name) or name in REPLACES}


def usable(program: Program) -> Program:
    """Without the numbers that call private names or replace something, except as the program's PREPARE does it."""
    known = leans(program.prepare)
    items = {n: item for n, item in program.items.items() if not leans(item.setup + "\n" + item.expr) - known}
    return replace(program, items=items)


def is_error(value: str) -> bool:
    return value.startswith("오류: ") or value in (STOPPED, NONE)


def change_of(before: str, after: str) -> list[tuple[str, Any]]:
    """What two neighbours have to have in common, one of these, to be the same change (rules, chapter 4)."""
    kinds: list[tuple[str, Any]] = [("texts", (before, after))]
    if is_error(after):
        kinds.append(("error", (is_error(before), after)))
    try:
        a, b = float(before), float(after)
    except ValueError:
        return kinds
    kinds.append(("difference", round(b - a, 6)))
    if a:
        kinds.append(("ratio", round(b / a, 6)))
    return kinds


def group(program: Program, before: dict[str, str], after: dict[str, str]) -> list[list[str]]:
    """Neighbouring numbers with the same change; those that became an error come first."""
    groups: list[list[str]] = []
    common: set[tuple[str, Any]] = set()
    last_changed = False
    for n in program.items:
        if before[n] == after[n]:
            last_changed = False
            continue
        kinds = set(change_of(before[n], after[n]))
        if last_changed and common & kinds:
            groups[-1].append(n)
            common &= kinds
        else:
            groups.append([n])
            common = kinds
        last_changed = True
    return sorted(groups, key=lambda numbers: not is_error(after[numbers[0]]) or is_error(before[numbers[0]]))


def as_groups(program: Program, groups: list[list[str]], before: dict[str, str], after: dict[str, str]) -> str:
    def pair(n: str, limit: int) -> tuple[str, str]:
        """Both values, cut so that the first difference can be seen."""
        old, new = before[n], after[n]
        at = next((i for i, (a, b) in enumerate(zip(old, new, strict=False)) if a != b), min(len(old), len(new)))
        start = max(0, at - limit // 4) if max(len(old), len(new)) > limit else 0
        return tuple("..." * (start > 0) + text[start : start + limit] for text in (old, new))  # ty: ignore

    def call(n: str) -> str:
        item = program.items[n]
        setup = "SETUP: %s\n  " % item.setup.replace("\n", "\n    ") if item.setup else ""
        return "  %sEXPR: %s\n  BEFORE: %s\n  AFTER: %s" % (setup, item.expr, *pair(n, 600))

    if not groups:
        return "None."
    parts = ["PREPARE of these calls:\n%s" % program.prepare.rstrip()]
    for at, numbers in enumerate(groups[:GROUPS], 1):
        shown = numbers if len(numbers) <= 3 else [numbers[0], numbers[1], numbers[-1]]
        rest = ["  also %s: %s -> %s" % (program.items[n].expr, *pair(n, 80)) for n in numbers if n not in shown]
        parts.append("CHANGE %d\n%s" % (at, "\n".join([*map(call, shown), *rest])))
    if len(groups) > GROUPS:
        parts.append("%d more groups are not shown." % (len(groups) - GROUPS))
    return "\n".join(parts)


async def comparisons(jobs: dict[str, Job], paid: Paid) -> dict[str, tuple[Program, dict[str, str]]]:
    """For each task the calls that Nemotron wrote and what they give on the old source. Unstable ones are left out."""

    async def one(job: Job) -> tuple[Program, dict[str, str]] | None:
        prompt = COMPARE.format(
            about=ABOUT, request=job.request, how=HOW, examples=job.shown(), number=INPUTS,
            files=as_files(job.files, job.picked),
        )  # fmt: skip
        nothing = Program(job.program.head, "", {}, False)
        best, best_score = (nothing, dict[str, str]()), (0, 0)
        for turn in range(2):
            answer = await paid.ask("inputs-%s-%d" % (job.id, turn), "nemotron", prompt, 65536)
            if answer is None:
                return best if turn else None
            try:
                program = usable(replace(parse(answer["said"]), head=job.program.head))
            except ValueError:
                program = nothing

            def run(program: Program = program) -> dict[str, str]:
                runs = [job.run("inputs-%d" % at, program) for at in range(2)]
                return {n: value for n, value in runs[0].items() if runs[1][n] == value}

            before = await asyncio.to_thread(run)
            program = replace(program, items={n: item for n, item in program.items.items() if n in before})
            works = sum(not is_error(value) for value in before.values())
            bad = leans(program.prepare) - leans(job.program.prepare)
            print("%s inputs, answer %d: %d usable, %d give a value%s" % (
                job.id, turn, len(before), works, ", PREPARE uses " + ", ".join(sorted(bad)) if bad else ""))  # fmt: skip
            if not bad and (works, len(before)) > best_score:
                best, best_score = (program, before), (works, len(before))
            if works >= INPUTS / 4 and not bad:
                break
            errors = Counter(value for value in before.values() if is_error(value)).most_common(3)
            last = "\n\n# Your last answer\nOnly %d calls gave a value. Most common: %s.%s Write a program that runs."
            uses = " PREPARE must not use %s." % ", ".join(sorted(bad)) if bad else ""
            prompt += last % (works, errors or "it could not be read", uses)
        return best

    found = await asyncio.gather(*(one(job) for job in jobs.values()))
    return {name: pair for name, pair in zip(jobs, found, strict=True) if pair}


async def inputs(args: argparse.Namespace, paid: Paid) -> None:
    await comparisons(await asyncio.to_thread(load_jobs, args.tasks), paid)


def read_review(said: str) -> dict[str, Any]:
    whole = re.search(r"^[\s*`]*=== END ===[\s*`]*$", said, re.M)
    text = re.sub(r"^[ \t]*```[^\n]*$", "", said[: whole.start()] if whole else said, flags=re.M)
    change = r"^\W*CHANGE[ \t]+(\d+)(?:[ \t]*\([^)\n]*\))?\W+(requested|not[ \t]+requested)\b"
    groups = {int(n): "not requested" if word.lower() != "requested" else "requested"
              for n, word in re.findall(change, text, re.M | re.I)}  # fmt: skip
    problems = []
    for body in re.split(r"^\W*PROBLEM[ \t]*\d*\b[^\n]*\n", text, flags=re.M | re.I)[1:]:
        body = re.split(r"^\W*VERDICT\b|^\W*CHANGE[ \t]+\d", body, flags=re.M | re.I)[0]
        cut = re.split(r"^[ \t>*-]*(QUOTE|SETUP|EXPR|RIGHT)[*]*[ \t]*:[*]*[ \t]*", body, flags=re.M)
        got = {name: textwrap.dedent(part.strip("\n")).strip() for name, part in zip(cut[1::2], cut[2::2], strict=True)}
        if got.get("EXPR") and got.get("RIGHT"):
            problems.append({key: got.get(key, "").strip("`") for key in ("QUOTE", "SETUP", "EXPR", "RIGHT")})
    verdict = [v.lower() for v in re.findall(r"^\W*VERDICT\W+(ok|problems)\b", text, re.M | re.I)]
    shown = problems or "not requested" in groups.values() or verdict[-1:] != ["problems"]
    return {"whole": bool(whole and verdict and shown), "groups": groups, "problems": problems, "verdict": verdict[-1:]}


def as_value(text: str) -> str | None:
    """RIGHT as Python itself would write it, or None when it is neither a value nor an error."""
    text = text.strip().strip("`")
    error = re.match(r"[\"'`]?(?:오류: ?(\w+)|(멈춤|없음))[\"'`]?(?=\W|$)", text)
    if error:
        return "오류: " + error[1] if error[1] else error[2]
    first = text.split("\n")[0]
    for part in (text, first, re.sub(r"\s+[(#-].*$", "", first)):  # models like to explain the value
        try:
            return repr(ast.literal_eval(part.strip().strip("`")))
        except ValueError, SyntaxError, TypeError:
            continue
    return None


def code_of(setup: str) -> str:
    """SETUP without the words that models like to put before the code, such as "none, uses PREPARE"."""
    lines = setup.split("\n")
    for n in range(len(lines) + 1):
        code = "\n".join(lines[n:])
        try:
            tree = ast.parse(code)
        except SyntaxError:
            continue
        only = tree.body[0].value if len(tree.body) == 1 and isinstance(tree.body[0], ast.Expr) else None
        return "" if isinstance(only, ast.Name) else code
    return ""


def settle(job: Job, change: dict[str, Any], review: dict[str, Any], prepare: str, count: int) -> dict[str, Any]:
    """Run what the review claims, as the harness will do it. ``real`` is for the measurement only: the true fix agrees."""
    problems = [problem | {"SETUP": code_of(problem["SETUP"])} for problem in review["problems"]]
    wanted = {str(n): as_value(p["RIGHT"]) for n, p in enumerate(problems)}
    items = {n: Item(problems[int(n)]["EXPR"], problems[int(n)]["SETUP"], "", w) for n, w in wanted.items() if w}
    program = usable(replace(job.program, prepare=job.program.prepare + "\n" + prepare, items=items))
    program = replace(program, items=dict(list(program.items.items())[:3]))
    name = "settle-%s-%d" % (change["sha"], threading.get_ident())
    runs = [job.run(name, program, change["diff"]) for _ in range(2)]
    before, fixed = job.run(name, program), job.run(name, program, new=True)
    asked = " ".join(job.request.split())
    approved = {(item.expr, item.setup): item.want for item in job.program.items.values()}
    out: dict[str, Any] = {"proven": [], "open": [], "nothing": len(problems) - len(program.items)}
    for n, item in program.items.items():
        is_now = runs[0][n]
        wrong_call = is_now in NO_CALL and is_error(before[n])  # it has never worked, so the call itself is wrong
        if wrong_call or is_now != runs[1][n] or same(is_now, item.want):
            out["nothing"] += 1
            continue
        quote = " ".join(problems[int(n)]["QUOTE"].strip("\"'“”` ").split())
        because = [
            name
            for name, holds in (
                ("before", same(before[n], item.want)),
                ("example", same(approved.get((item.expr, item.setup), "\0"), item.want)),
                ("quote", len(quote) >= 8 and quote in asked),
            )
            if holds
        ]
        found = problems[int(n)] | {"IS": is_now, "because": because, "real": same(fixed[n], item.want)}
        out["proven" if because else "open"].append(found)
    out["not_requested"] = [n for n in range(1, count + 1) if review["groups"].get(n) == "not requested"]
    out["whole"] = review["whole"] and all(n in review["groups"] for n in range(1, count + 1))
    out["verdict"] = review["verdict"]
    return out


async def review(args: argparse.Namespace, paid: Paid) -> None:
    changes = json.loads(args.changes.read_text(encoding="utf-8"))[: args.first]
    names = [t for t in TASKS if any(c["task"] == t for c in changes)]
    jobs = await asyncio.to_thread(load_jobs, names)
    compared = await comparisons(jobs, paid)

    async def one(change: dict[str, Any], by: str, material: tuple[Any, ...]) -> dict[str, Any] | None:
        job, (gives, program, groups, before, after) = jobs[change["task"]], material
        model, _, view = by.partition(":")
        touched = re.findall(r"^--- a/(\S+)$", change["diff"], re.M)
        names = [name for name in dict.fromkeys([*touched, *job.picked]) if name in job.files]
        text = "The same %d calls ran before and after the change; %d of them give another value now." % (
            len(program.items), sum(before[n] != after[n] for n in program.items))  # fmt: skip
        asked = min(len(groups), GROUPS) if view != "done" else 0  # one review of two is enough for this question
        prompt = REVIEW.format(
            about=ABOUT, request=job.request, how=HOW, new=job.new_names(), examples=job.shown(gives),
            files=as_files(job.files, names), diff=change["diff"], same_calls=text, task=TASK_OF[view],
            groups=as_groups(program, groups, before, after), change_line=CHANGE_LINE if asked else ":",
            prepares="PREPARE of the examples and PREPARE of the other calls run" if groups else "PREPARE of the examples runs",
        )  # fmt: skip
        row = {"task": job.id, "sha": change["sha"], "from": change["from"], "right": change["right"], "by": by}
        row |= {"groups": len(groups)}
        for turn in range(2):  # an answer that did not come to its end is asked for once more
            answer = await paid.ask("review-%s-%s-%d" % (by, change["sha"], turn), model, prompt, args.answer)
            if answer is None:
                return row if turn else None
            prepare = program.prepare if groups else ""
            try:
                found = await asyncio.to_thread(settle, job, change, read_review(answer["said"]), prepare, asked)
            except Exception as error:
                print(change["sha"], by, "could not be settled:", repr(error)[:300], flush=True)
                return row if turn else None
            row |= found | {"turns": turn + 1, "cut": answer["cut"], "out": answer["out"]}
            if row["whole"]:
                break
        return row

    def look(change: dict[str, Any]) -> tuple[Any, ...]:
        """The values of the examples and of the further calls after the change. Kept, because it takes minutes."""
        job = jobs[change["task"]]
        program, before = compared[change["task"]]
        asked = hashlib.sha256((change["diff"] + repr(program) + repr(job.program)).encode()).hexdigest()
        file = STEP / ("values-%s.json" % change["sha"])
        kept = json.loads(file.read_text(encoding="utf-8")) if file.exists() else {}
        if kept.get("asked") != asked:
            name = "review-" + change["sha"]
            gives = job.run(name, job.program, change["diff"], guarded=False)
            after, again = (job.run(name, program, change["diff"]) for _ in range(2))
            after = {n: value if again[n] == value else UNSTABLE for n, value in after.items()}
            kept = {"asked": asked, "gives": gives, "after": after}
            file.write_text(json.dumps(kept, ensure_ascii=False, indent=1), encoding="utf-8")
        return kept["gives"], program, group(program, before, kept["after"]), before, kept["after"]

    changes = [c for c in changes if c["task"] in compared]
    with ThreadPoolExecutor(6) as pool:
        materials = list(pool.map(look, changes))
    for change, found in zip(changes, materials, strict=True):
        change["groups"] = len(found[2])
    for right in (True, False):
        mine = [c for c in changes if c["right"] == right]
        print(
            "%s changes: a value differs in" % ("right" if right else "wrong"), share(mine, lambda c: c["groups"] > 0)
        )
    ways = args.by.split(",")
    asked = [one(c, by, m) for by in ways for c, m in zip(changes, materials, strict=True)]
    rows = [r for r in await asyncio.gather(*asked) if r]
    if not rows:
        return
    out = STEP / ("review-%s.json" % re.sub(r"\W+", "-", args.by))
    out.write_text(json.dumps(rows, ensure_ascii=False, indent=1), encoding="utf-8")
    tell(rows, ways)


def tell(rows: list[dict[str, Any]], ways: list[str]) -> None:
    by_change: dict[str, dict[str, dict[str, Any]]] = defaultdict(dict)
    for row in rows:
        by_change[row["sha"]][row["by"]] = row

    def joined(parts: list[str]) -> list[dict[str, Any]]:
        """Several reviews of the same change as one: whole when all are, with everything that any of them found."""
        out = []
        for found in by_change.values():
            if all(part in found for part in parts):
                mine = [found[part] for part in parts]
                row = {key: mine[0][key] for key in ("task", "sha", "from", "right")} | {
                    "whole": all(r["whole"] for r in mine)
                }
                out.append(row | {k: [x for r in mine for x in r[k]] for k in ("proven", "open", "not_requested")})
        return out

    groups = [[way] for way in ways]
    of_model = {
        way.partition(":")[0]: [w for w in ways if w.partition(":")[0] == way.partition(":")[0]] for way in ways
    }
    groups += [parts for parts in [*of_model.values(), ways] if len(parts) > 1 and parts not in groups]
    rules = {
        "proven or not requested": lambda r: bool(r["proven"] or r["not_requested"]),
        "proven only": lambda r: bool(r["proven"]),
        "proven by an old value or an example": lambda r: any(
            {"before", "example"} & set(p["because"]) for p in r["proven"]
        ),
        "proven, and the true fix agrees": lambda r: any(p["real"] for p in r["proven"]),
    }
    for parts in groups:
        mine = joined(parts)
        right, wrong = [r for r in mine if r["right"]], [r for r in mine if not r["right"]]
        print(
            "\n== %s: %d reviews, %d came to their end" % (" + ".join(parts), len(mine), sum(r["whole"] for r in mine))
        )
        for name, sent_back in rules.items():
            print("  sent back when %s" % name)
            print("    right changes that pass:     ", share(right, lambda r, f=sent_back: r["whole"] and not f(r)))
            print("    wrong changes that come back:", share(wrong, lambda r, f=sent_back: f(r)))
        by_model = [r for r in wrong if not r["from"].startswith("made")]
        print(
            "  of the wrong changes that a model wrote, sent back:", share(by_model, rules["proven or not requested"])
        )
        proofs = [p for r in mine for p in r["proven"]]
        print(
            "  proven problems: %d, of these %d agree with the true fix" % (len(proofs), sum(p["real"] for p in proofs))
        )


# ---- D: two changes that were written apart from each other


async def twins(args: argparse.Namespace, paid: Paid) -> None:
    """Where the values of two changes differ, one of them is wrong. How many mistakes of ``--model`` would this show?

    Uses the answers of ``write`` by both models that pass the examples, and the calls of ``inputs``.
    """
    mine_is, other_is = args.model, "nemotron" if args.model == "inkling" else "inkling"
    kind = "-small" if args.tasks[0] not in TASKS else ""
    good: dict[str, dict[str, list[dict[str, Any]]]] = defaultdict(dict)
    for model in ("inkling", "nemotron"):
        for row in json.loads((STEP / ("write-result-%s%s.json" % (model, kind))).read_text(encoding="utf-8")):
            if row["task"] in args.tasks and not row["examples_wrong"]:
                good[row["task"]].setdefault(model, []).append(row)
    jobs = await asyncio.to_thread(load_jobs, [name for name in args.tasks if mine_is in good[name]])
    compared = await comparisons(jobs, paid)

    def look(job: Job) -> list[dict[str, Any]]:
        program = compared[job.id][0]

        def values_of(name: str, diff: str = "", new: bool = False) -> dict[str, str]:
            first, again = (job.run("twins-" + name, program, diff, new) for _ in range(2))
            return {n: value for n, value in first.items() if again[n] == value}

        part = SMALL / (job.id + ".diff")
        true = values_of("fix", part.read_text(encoding="utf-8")) if kind else values_of("fix", new=True)
        found = {
            model: [values_of("%s-%d" % (model, row["n"]), row["diff"]) for row in rows]
            for model, rows in good[job.id].items()
        }
        out = []
        for row, mine in zip(good[job.id][mine_is], found[mine_is], strict=True):
            differ = {n for other in found.get(other_is, []) for n in mine if n in other and other[n] != mine[n]}
            bad = {n for n in mine if n in true and true[n] != mine[n]}  # what a user who knows the answer would say
            old = compared[job.id][1]
            seen = {n for n in mine if n in old and old[n] != mine[n]}  # what the harness shows to the user
            kept = {n for n in bad - seen if n in old}  # wrong because nothing changed
            out.append({"changed": len(seen), "wrong_changed": len(seen & bad), "wrong_kept": len(kept)}
                       | {"task": job.id, "n": row["n"], "right": row["right"], "others": len(found.get(other_is, []))}
                       | {"differ": len(differ), "shown": len(differ & bad), "could_show": len(bad)})  # fmt: skip
        return out

    with ThreadPoolExecutor(4) as pool:
        rows = [row for found in pool.map(look, [jobs[name] for name in compared]) for row in found]
    (STEP / ("twins-%s%s.json" % (mine_is, kind))).write_text(json.dumps(rows, indent=1), encoding="utf-8")
    for row in rows:
        print("%(task)s %(n)d right=%(right)s, %(others)d of the other model, %(differ)d calls differ, in %(shown)d this "
              "one is wrong, %(could_show)d calls could show a mistake; %(changed)d changed, %(wrong_changed)d of them wrongly, "
              "%(wrong_kept)d wrongly not" % row)  # fmt: skip
    right, wrong = [r for r in rows if r["right"]], [r for r in rows if not r["right"]]
    print("\nwrong changes that a difference between the models shows:", share(wrong, lambda r: r["shown"] > 0))
    print("wrong changes with a wrong value among the changed ones:", share(wrong, lambda r: r["wrong_changed"] > 0))
    print("wrong changes with a wrong value anywhere:", share(wrong, lambda r: r["could_show"] > 0))
    print("right changes with a question that was not needed:", share(right, lambda r: r["differ"] > 0))


# ---- C: programs that notice planted faults


async def faults(args: argparse.Namespace, paid: Paid) -> None:
    from plant import Planted, places  # only here: it unpacks sources

    targets = await asyncio.to_thread(places)

    async def one(planted: Planted) -> dict[str, Any] | None:
        prompt = NOTICE.format(
            about=ABOUT, name=planted.file, file=planted.text, users=planted.users(), faults=planted.listed(), how=HOW,
            number=INPUTS,
        )  # fmt: skip
        best: dict[str, Any] | None = None
        first = prompt
        for turn in range(2):
            answer = await paid.ask("faults-%s-%d" % (planted.key, turn), args.model, prompt)
            if answer is None:
                return best
            try:
                program = usable(parse(answer["said"]))
            except ValueError:
                program = Program({}, "", {}, False)
            try:
                found = await asyncio.to_thread(planted.noticed_by, program)
            except Exception as error:
                print(planted.key, "could not be graded:", repr(error)[:300], flush=True)
                return best
            bad = leans(program.prepare)
            fair = not bad and not found["trick"]
            found |= {"file": planted.file, "task": planted.task, "turn": turn, "cut": answer["cut"], "fair": fair}
            if bad:
                found["why"] += " PREPARE must not use %s." % ", ".join(sorted(bad))
            if best is None or (fair, len(found["noticed"])) > (best["fair"], len(best["noticed"])):
                best = found
            if found["works"] >= 5 and fair:
                break
            prompt = first + "\n\n# Your last answer\n%s\n\n# What happened\n%s\nWrite the whole program again." % (
                answer["said"][-20000:], found["why"])  # fmt: skip
        return best

    rows = [r for r in await asyncio.gather(*(one(planted) for planted in targets)) if r]
    if not rows:
        return
    (STEP / ("faults-%s.json" % args.model)).write_text(
        json.dumps(rows, ensure_ascii=False, indent=1), encoding="utf-8"
    )
    for row in rows:
        print("%s %-34s noticed %2d of %d, %d calls, %d give a value, answer %d%s" % (
            row["task"], row["file"], len(row["noticed"]), row["planted"], row["calls"], row["works"], row["turn"] + 1,
            "" if row["fair"] else ", NOT ALLOWED"))  # fmt: skip
    good = [r for r in rows if r["fair"]]
    print(
        "noticed %d of %d faults that it was told"
        % (sum(len(r["noticed"]) for r in good), sum(r["planted"] for r in rows))
    )
    print("and %d of %d that it was not told" % (sum(len(r["unseen"]) for r in good), sum(r["hidden"] for r in rows)))


PARTS = {
    "write": write,
    "small": small,
    "changes": changes,
    "inputs": inputs,
    "review": review,
    "twins": twins,
    "faults": faults,
}


async def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("part", choices=PARTS)
    parser.add_argument("--tasks", type=lambda text: text.split(","), default=TASKS)
    parser.add_argument("--model", default="inkling")
    parser.add_argument("--repeat", type=int, default=1)
    parser.add_argument("--by", default="inkling", help="MODEL or MODEL:done or MODEL:kept, separated by commas")
    parser.add_argument("--changes", type=Path, default=STEP / "changes.json")
    parser.add_argument("--each", type=int, default=2, help="right and wrong changes of each task")
    parser.add_argument("--first", type=int, help="only so many changes")
    parser.add_argument("--answer", type=int, default=LONG)
    parser.add_argument("--max-cost", type=float, default=1, help="dollars; stops asking above it")
    parser.add_argument("--dry", action="store_true")
    args = parser.parse_args()
    if args.tasks == ["small"]:
        args.tasks = sorted(path.stem for path in SMALL.glob("*.txt"))
    paid = Paid(args.max_cost, args.part, args.dry)
    try:
        await PARTS[args.part](args, paid)
    finally:
        await paid.end()


if __name__ == "__main__":
    asyncio.run(main())
