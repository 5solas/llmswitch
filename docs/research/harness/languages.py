"""Can the harness look at values of Python, TypeScript, C++ and Rust code the same way: before a change and after it?

A small program calls the code and prints one line per example. It runs with low rights, see isolation.py, once with the
old source and once with the new one. TypeScript gets nothing but copies of node.exe and of the npm package typescript,
as on a PC without internet. Rust and clang++ get the variables of Visual Studio's own script, because they do not find
an installation that is not registered, as the one here. Needs no keys and no network; says "missing" for a language
whose tools this PC lacks.

    python docs/research/harness/languages.py
"""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path

from isolation import low_env, open_to_low, run_low

LIMIT_S = 120
CASES = "0, 1, 10, 11".split(", ")  # how many pieces are bought
# The change that is wanted: a discount from 10 pieces on. The careless one also breaks what worked.
OLD, NEW, CARELESS = "n * 3", "(n * 3 - 5 if n >= 10 else n * 3)", "(n * 3 - 5 if n > 0 else 0)"


def _c_like(expression: str, form: str = "(%s ? %s : %s)") -> str:
    """a if b else c -> b ? a : c"""
    if " if " not in expression:
        return expression
    value, rest = expression.strip("()").split(" if ")
    condition, other = rest.split(" else ")
    return form % (condition, value, other)


def python_files(expression: str) -> dict[str, str]:
    look = "from price import price\nfor number, n in enumerate([%s], 1):\n    print(number, price(n), sep='\\t')\n"
    return {"price.py": "def price(n: int) -> int:\n    return %s\n" % expression, "look.py": look % ", ".join(CASES)}


def typescript_files(expression: str) -> dict[str, str]:
    """With an enum and imports without a file ending, as in most projects: Node cannot run such files directly."""
    look = 'import { price } from "./price";\n[%s].forEach((n, at) => console.log(`${at + 1}\\t${price(n)}`));\n'
    options = '"module": "commonjs", "moduleResolution": "bundler", "target": "es2024", "strict": true, "types": []'
    return {
        "unit.ts": "export enum Unit { Piece, Box }\n",
        "price.ts": 'import { Unit } from "./unit";\n'
        "export function price(n: number, unit: Unit = Unit.Piece): number {\n"
        "  if (unit === Unit.Box) n *= 12;\n  return %s;\n}\n" % _c_like(expression),
        "look.ts": look % ", ".join(CASES),
        "tsconfig.json": '{ "compilerOptions": { %s, "lib": ["es2024", "dom"], "outDir": "out", "rootDir": "." } }\n'
        % options,
    }


def cpp_files(expression: str) -> dict[str, str]:
    look = '#include <cstdio>\n#include "price.h"\nint main() {\n  int number = 0, cases[] = {%s};\n'
    look += '  for (int n : cases) std::printf("%%d\\t%%d\\n", ++number, price(n));\n}\n'
    return {
        "price.h": "int price(int n);\n",
        "price.cpp": '#include "price.h"\nint price(int n) { return %s; }\n' % _c_like(expression),
        "look.cpp": look % ", ".join(CASES),
    }


def rust_files(expression: str) -> dict[str, str]:
    """A library, and in the copy one more program that calls it. {:?} writes numbers so that they read back."""
    look = "fn main() {\n    for (at, n) in [%s].into_iter().enumerate() {\n"
    look += '        println!("{}\\t{:?}", at + 1, price::price(n));\n    }\n}\n'
    return {
        "Cargo.toml": '[package]\nname = "price"\nversion = "0.1.0"\nedition = "2021"\n',
        "src/lib.rs": "pub fn price(n: i32) -> i32 {\n    %s\n}\n" % _c_like(expression, "if %s { %s } else { %s }"),
        "src/bin/look.rs": look % ", ".join(CASES),
    }


def _write(where: Path, files: dict[str, str]) -> None:
    shutil.rmtree(where, ignore_errors=True)
    where.mkdir()
    for name, text in files.items():
        (where / name).parent.mkdir(parents=True, exist_ok=True)
        (where / name).write_text(text, encoding="utf-8", newline="\n")
    open_to_low(where)


def carry_typescript(tools: Path) -> list[str] | None:
    """Copies of node.exe and typescript in ``tools``, and nothing else. None when this PC has none to copy."""
    node, npm = shutil.which("node"), shutil.which("npm.cmd")
    if not node or not npm:
        return None
    root = subprocess.run([npm, "root", "-g"], capture_output=True, text=True, check=True).stdout.strip()
    package = Path(root) / "typescript"
    if not package.is_dir():
        return None
    tools.mkdir()
    shutil.copy2(node, tools / "node.exe")
    shutil.copytree(package, tools / "typescript")
    return [str(tools / "node.exe"), str(tools / "typescript/bin/tsc")]


def visual_studio() -> dict[str, str]:
    """PATH, INCLUDE and LIB as vcvars64.bat sets them. Empty without Visual Studio."""
    where = "Microsoft Visual Studio/*/*/VC/Auxiliary/Build/vcvars64.bat"
    folders = [Path(os.environ[name]) for name in ("ProgramFiles", "ProgramFiles(x86)") if name in os.environ]
    scripts = [script for folder in folders for script in folder.glob(where)]
    if not scripts:
        return {}
    call = 'cmd /d /s /c ""%s" >nul && set"' % max(scripts)
    lines = subprocess.run(call, capture_output=True, check=True).stdout.decode("mbcs", "replace").splitlines()
    pairs = (line.split("=", 1) for line in lines if "=" in line)
    return {name.upper(): value for name, value in pairs if name.upper() in ("PATH", "INCLUDE", "LIB")}


def rust(studio: dict[str, str]) -> tuple[str, dict[str, str]] | None:
    """cargo of the toolchain itself and what it needs: the cargo that rustup puts on the PATH looks in the home folder."""
    if not shutil.which("rustc"):
        return None
    root = subprocess.run(["rustc", "--print", "sysroot"], capture_output=True, text=True, check=True).stdout.strip()
    tools = Path(root) / "bin"
    own = {"PATH": os.pathsep.join((str(tools), studio.get("PATH", os.environ["PATH"])))}
    own |= {"RUSTC": str(tools / "rustc.exe"), "CARGO_NET_OFFLINE": "true"}
    return str(tools / "cargo.exe"), studio | own


def trial(name: str, files, build: list[str] | None, look: list[str], root: Path, spoil: tuple[str, str, str],
          more: dict[str, str] | None = None) -> bool:  # fmt: skip
    """Old, wanted and careless source in turn; then one with a mistake that the build has to refuse."""
    env, seen, work = low_env(root / "home") | (more or {}), {}, root / "work"
    seconds = []
    for kind, expression in (("old", OLD), ("new", NEW), ("careless", CARELESS)):
        _write(work, files(expression))
        began = time.monotonic()
        for command in filter(None, (build, look)):
            code, out = run_low(command, work, env, LIMIT_S)
            if code != 0:
                print("%-11s %s failed (%s): %s" % (name, kind, code, out[-600:]))
                return False
        seconds.append(time.monotonic() - began)
        seen[kind] = [line.split("\t")[1] for line in out.splitlines()]
    path, right, wrong = spoil
    broken = files(OLD)
    broken[path] = broken[path].replace(right, wrong)
    _write(work, broken)
    refused = run_low(build or [sys.executable, "-m", "py_compile", path], work, env, LIMIT_S)[0] not in (0, None)
    unasked = [
        n for n, old, now in zip(CASES, seen["old"], seen["careless"], strict=True) if int(n) < 10 and old != now
    ]
    good = seen == {"old": ["0", "3", "30", "33"], "new": ["0", "3", "25", "28"], "careless": ["0", "-2", "25", "28"]}
    print("%-11s before %s | after %s | careless change also changed n = %s | mistake %s | %.1f s a run" % (
        name, seen["old"], seen["new"], unasked, "refused" if refused else "NOT refused", max(seconds)))  # fmt: skip
    return good and refused


def main() -> int:
    good = []
    with tempfile.TemporaryDirectory(prefix="languages-", ignore_cleanup_errors=True) as folder:
        root = Path(folder).resolve()
        (root / "home").mkdir()
        open_to_low(root / "home")
        good.append(trial("Python", python_files, None, [sys.executable, "look.py"], root, ("price.py", ":", "")))
        tools = carry_typescript(root / "tools")
        if tools:
            size = sum(path.stat().st_size for path in (root / "tools").rglob("*") if path.is_file()) / 2**20
            os.environ["PATH"] = os.pathsep.join(
                part for part in os.environ["PATH"].split(os.pathsep) if not (Path(part) / "node.exe").exists()
            )
            good.append(trial("TypeScript", typescript_files, [*tools, "-p", "."], [tools[0], "out/look.js"], root,
                              ("price.ts", "return", "return `x` +")))  # fmt: skip
            print("%-11s carried: %.0f MB, node on the PATH: %s" % ("", size, shutil.which("node")))
        else:
            print("TypeScript  missing")
        studio = visual_studio()
        for name in ("g++", "clang++"):
            compiler = shutil.which(name)
            if not compiler:
                print("%-11s missing" % name)
                continue
            build = [compiler, "look.cpp", "price.cpp", "-o", "look.exe"]
            if name == "clang++" and not studio:
                build.append("--target=x86_64-w64-mingw32")  # with the headers and libraries of g++
            good.append(trial(name, cpp_files, build, [str(root / "work/look.exe")], root,
                              ("price.cpp", "return", "return x +"), studio if name == "clang++" else None))  # fmt: skip
        cargo = rust(studio)
        if cargo:
            good.append(trial("Rust", rust_files, [cargo[0], "build", "--bin", "look"],
                              [str(root / "work/target/debug/look.exe")], root, ("src/lib.rs", "-> i32", "-> bool"),
                              cargo[1]))  # fmt: skip
        else:
            print("Rust        missing")
    print("\n%d of %d languages went as wanted" % (sum(good), len(good)))
    return 0 if all(good) else 1


if __name__ == "__main__":
    raise SystemExit(main())
