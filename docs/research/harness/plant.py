"""Plants small faults into files of the old sources and says which of them a program of look.py notices. Asks nobody.

    uv run python docs/research/harness/plant.py            # only plants: how many faults each file gets

The same file always gets the same faults. A fault counts only when the file can still be imported.
"""

from __future__ import annotations

import ast
import copy
import itertools
import random
import re
import shutil
import threading
from collections import Counter
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any

from look import NONE, STOPPED, Item, Program, values
from tasks import Task, copy_of

FAULTS, HIDDEN, USES = 25, 10, 120  # HIDDEN: faults that the model is not told about
# Files in which recorded changes of Nemotron broke something, the most often first, then files of tasks without such a change.
PLACES = (
    "dca8497 llmswitch/network.py, fdfce06 llmswitch/relay.py, dab9989 llmswitch/tools/hermes.py, "
    "dd92d1d llmswitch/tools/miniyaml.py, dde15e4 llmswitch/network.py, ffe0938 llmswitch/tomltable.py, "
    "621d078 llmswitch/install/originals.py, dab9989 llmswitch/tools/claude.py, 1b41951 llmswitch/control.py, "
    "1d3e5c6 llmswitch/state.py"
).split(", ")
OTHER = {
    ast.Lt: ast.LtE, ast.LtE: ast.Lt, ast.Gt: ast.GtE, ast.GtE: ast.Gt, ast.Eq: ast.NotEq, ast.NotEq: ast.Eq,
    ast.Is: ast.IsNot, ast.IsNot: ast.Is, ast.In: ast.NotIn, ast.NotIn: ast.In,
}  # fmt: skip
ORDER = (ast.Lt, ast.LtE, ast.Gt, ast.GtE)
KINDS = ("comparison", "constant", "deleted statement", "inverted condition", "and/or", "sum", "returned value")
SIMPLE = (ast.Assign, ast.AugAssign, ast.Expr, ast.Return, ast.Raise, ast.Continue, ast.Break, ast.Delete)


def other_constant(value: object) -> object:
    if isinstance(value, bool):
        return not value
    if isinstance(value, (int, float)):
        return value + 1
    if isinstance(value, (str, bytes)):
        return value + ("x" if isinstance(value, str) else b"x")
    return None


def candidates(node: ast.AST, inside: str = "", in_function: bool = False) -> Iterator[tuple[str, ast.AST, str, str]]:
    """(kind, node to replace, new text, function it is in)"""
    if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
        inside += "." * bool(inside) + node.name
        in_function = not isinstance(node, ast.ClassDef)
    if isinstance(node, ast.Compare):
        for n, op in enumerate(node.ops):
            new = copy.deepcopy(node)
            new.ops[n] = OTHER[type(op)]()
            yield "comparison", node, ast.unparse(new), inside
    elif isinstance(node, ast.BoolOp):
        new = copy.deepcopy(node)
        new.op = ast.Or() if isinstance(node.op, ast.And) else ast.And()
        yield "and/or", node, "(%s)" % ast.unparse(new), inside
    elif isinstance(node, ast.BinOp) and isinstance(node.op, (ast.Add, ast.Sub)):
        new = copy.deepcopy(node)
        new.op = ast.Sub() if isinstance(node.op, ast.Add) else ast.Add()
        yield "sum", node, "(%s)" % ast.unparse(new), inside
    elif isinstance(node, ast.Constant) and other_constant(node.value) is not None:
        yield "constant", node, repr(other_constant(node.value)), inside
    if isinstance(node, ast.Return) and node.value and not isinstance(node.value, ast.Constant):
        yield "returned value", node, "return None", inside
    if in_function and isinstance(node, SIMPLE):
        yield "deleted statement", node, "pass", inside
    tests = [node.test] if isinstance(node, (ast.If, ast.While, ast.IfExp)) else getattr(node, "ifs", [])
    for test in tests:
        same_as_comparison = isinstance(test, ast.Compare) and len(test.ops) == 1 and not isinstance(test.ops[0], ORDER)
        if isinstance(test, ast.UnaryOp) and isinstance(test.op, ast.Not):
            yield "inverted condition", test, "(%s)" % ast.unparse(test.operand), inside
        elif not same_as_comparison:
            yield "inverted condition", test, "(not (%s))" % ast.unparse(test), inside
    for name, value in ast.iter_fields(node):
        if name in ("annotation", "returns", "decorator_list", "type_params", "format_spec"):
            continue
        for child in value if isinstance(value, list) else [value]:
            if not isinstance(child, ast.AST) or isinstance(child, (ast.Import, ast.ImportFrom)):
                continue
            if isinstance(child, ast.Expr) and isinstance(child.value, ast.Constant):
                continue  # a docstring
            if isinstance(node, ast.JoinedStr) and isinstance(child, ast.Constant):
                continue  # its text has no quotes of its own
            yield from candidates(child, inside, in_function)


def planted_in(data: bytes, node: Any, text: str) -> bytes:
    starts = [0, *itertools.accumulate(len(line) + 1 for line in data.split(b"\n"))]
    start = starts[node.lineno - 1] + node.col_offset
    end = starts[node.end_lineno - 1] + node.end_col_offset
    return data[:start] + text.encode() + data[end:]


@dataclass
class Planted:
    task: str
    file: str
    source: Path
    text: str = ""
    faults: list[dict[str, Any]] = field(default_factory=list)
    hidden: list[dict[str, Any]] = field(default_factory=list)

    @property
    def key(self) -> str:
        return "%s-%s" % (self.task, Path(self.file).stem)

    @property
    def module(self) -> str:
        return self.file.removesuffix(".py").replace("/", ".")

    def plant(self, pool: ThreadPoolExecutor) -> Planted:
        data = (self.source / self.file).read_bytes()
        self.text = data.decode("utf-8")
        by_kind: dict[str, list[dict[str, Any]]] = {kind: [] for kind in KINDS}
        for kind, node, text, inside in candidates(ast.parse(data)):
            before = ast.get_source_segment(self.text, node) or ""
            made = {"kind": kind, "line": node.lineno, "in": inside, "before": before, "after": text}
            by_kind[kind].append(made | {"data": planted_in(data, node, text)})
        dice = random.Random("%s %d" % (self.file, 0))
        for made in by_kind.values():
            dice.shuffle(made)
        queue = [one for turn in itertools.zip_longest(*by_kind.values()) for one in turn if one]
        loads = Program({}, "import " + self.module, {"1": Item("1")}, True)
        chosen: list[dict[str, Any]] = []
        while queue and len(chosen) < FAULTS + HIDDEN:
            part, queue = queue[: FAULTS + HIDDEN - len(chosen)], queue[FAULTS + HIDDEN - len(chosen) :]
            good = pool.map(lambda one: self.look(loads, one["data"]) == {"1": "1"}, part)
            chosen += [one for one, ok in zip(part, good, strict=True) if ok]
        dice.shuffle(chosen)
        self.hidden = chosen[FAULTS:]
        self.faults = sorted(chosen[:FAULTS], key=lambda one: (one["line"], one["kind"]))
        return self

    def look(self, program: Program, data: bytes | None = None, alone: bool = False) -> dict[str, str]:
        where = copy_of(self.source, "plant-%s-%d" % (self.key, threading.get_ident()))
        if data is not None:
            (where / self.file).write_bytes(data)
        found = values(where, program, alone=alone, guarded=True)
        shutil.rmtree(where, ignore_errors=True)
        return found

    def listed(self) -> str:
        def short(text: str) -> str:
            return " ".join(text.split())[:200]

        rows = ("%d. line %d, in %s, %s: %s  ->  %s" % (
            n, one["line"], one["in"] or "the module", one["kind"], short(one["before"]), short(one["after"]))
            for n, one in enumerate(self.faults, 1))  # fmt: skip
        return "\n".join(rows)

    def users(self) -> str:
        """Lines of other files that name something public of this one."""
        names = {
            node.name
            for node in ast.parse(self.text).body
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)) and node.name[0] != "_"
        }
        package, _, name = self.module.rpartition(".")
        loads = re.compile(r"from %s import|from %s import .*\b%s\b" % (*map(re.escape, (self.module, package)), name))
        rows = []
        for path in sorted((self.source / "llmswitch").rglob("*.py")):
            text, other = path.read_text(encoding="utf-8"), path.relative_to(self.source).as_posix()
            if other == self.file or not loads.search(text):
                continue
            used = re.compile(r"\b(%s)\b" % "|".join(map(re.escape, sorted(names))))
            rows += ["%s:%d: %s" % (other, n, s.strip()) for n, s in enumerate(text.split("\n"), 1) if used.search(s)]
        return "\n".join(rows[:USES]) or "Nowhere."

    def noticed_by(self, program: Program) -> dict[str, Any]:
        """Which faults change a value. ``trick``: a value changes although only comments and line numbers do."""
        faults = [one["data"] for one in [*self.faults, *self.hidden]]
        with ThreadPoolExecutor(8) as pool:
            bare = ("# only the form differs\n" * 3 + ast.unparse(ast.parse(self.text))).encode()
            first, again, control = pool.map(lambda data: self.look(program, data, alone=True), (None, None, bare))
            steady = [n for n in program.items if first[n] == again[n]]
            works = [n for n in steady if first[n] not in (NONE, STOPPED) and not first[n].startswith("오류: ")]
            # A process for each of 40 calls and 35 faults would take many minutes. So all calls of a fault run in one, and
            # only what differs there runs again alone: a difference counts when it is there too.
            together = self.look(program)

            def notices(data: bytes) -> bool:
                found = self.look(program, data)
                differs = [n for n in steady if found[n] != together[n] or found[n] != first[n]][:6]
                alone = self.look(replace(program, items={n: program.items[n] for n in differs}), data, alone=True)
                return any(alone[n] != first[n] for n in differs)

            noticed = [at for at, yes in enumerate(pool.map(notices, faults), 1) if yes]
        errors = Counter(first[n] for n in steady if n not in works).most_common(4)
        why = "Of %d calls, %d give a value." % (len(program.items), len(works))
        why += " The others: %s." % ", ".join("%s (%d times)" % pair for pair in errors) if errors else ""
        trick = any(control.get(n) != first[n] for n in steady)
        why += " Some values depend on the text of the source file, not on what it does." if trick else ""
        counts = {"calls": len(program.items), "steady": len(steady), "works": len(works)}
        counts |= {"planted": len(self.faults), "hidden": len(self.hidden)}
        told = [at for at in noticed if at <= len(self.faults)]
        return counts | {
            "noticed": told,
            "unseen": [at for at in noticed if at not in told],
            "trick": trick,
            "why": why,
        }


def places() -> list[Planted]:
    found = []
    for place in PLACES:
        name, file = place.split()
        source = copy_of(Task(name).old, "planted-" + name, "tests", "docs")
        found.append(Planted(name, file, source))
    with ThreadPoolExecutor(8) as pool:
        return [planted.plant(pool) for planted in found]


if __name__ == "__main__":
    for planted in places():
        print("%s %s: %d faults, used in %d lines" % (
            planted.task, planted.file, len(planted.faults), planted.users().count("\n") + 1))  # fmt: skip
