"""Make one zip with everything llmswitch needs on a computer without internet.

Run it on a Windows computer with internet:

    uv run --frozen python scripts/make-offline-bundle.py
    uv run --frozen python scripts/make-offline-bundle.py --uv C:\\path\\uv.exe --python C:\\path\\python-3.14

The zip holds the files git knows, the wheels that uv.lock names for Windows x86_64 and Python 3.14, the build backend
(setuptools) that installing the project needs, and OFFLINE-INSTALL.txt in Korean. uv and Python are added when their
paths are given.

It needs git and the original repository folder (the one with .git), because the files that git knows are what it packs.
"""

from __future__ import annotations

import argparse
import os
import re
import sys
import tempfile
import tomllib
import zipfile
from collections.abc import Callable, Iterable, Sequence
from fnmatch import fnmatch
from pathlib import Path

from llmswitch import winenv
from llmswitch.contracts import RunCommand
from llmswitch.errors import LlmSwitchError
from llmswitch.install import proc

ROOT = Path(__file__).resolve().parent.parent
OUT = ROOT / "dist" / "llmswitch-offline.zip"
TOP = "llmswitch/"  # the folder that unpacking creates
INSTRUCTIONS = "OFFLINE-INSTALL.txt"
PYTHON_VERSION = "3.14"
BUILD_REQUIREMENT = "setuptools>=61"  # as in pyproject.toml
COMMAND_S = 600.0

# `uv pip` cannot download, so a throwaway pip does it. It runs on the target's version because pip judges the
# conditions in the requirements, such as "python_version < '3.15'", for the Python it runs on.
DOWNLOAD = ["uv", "tool", "run", "--python", PYTHON_VERSION, "pip", "download", "--no-deps", "--only-binary=:all:"]
DOWNLOAD += ["--platform", "win_amd64", "--python-version", PYTHON_VERSION]

# Never packed, wherever they come from and even when git lists them. Compared with every folder and the file name.
PRIVATE = ("config.toml", ".env", ".env.*", ".git", ".venv", ".llmswitch", ".superpowers", "logs", "backups")
PRIVATE += ("state.json", "*.jsonl", "*.log", "*.log.*", "*.sqlite3*", "*.pid", "*.key", "*.pfx")
# A throwaway certificate with a private key, only for the tests. A company scanner may report it, and nothing in the
# offline install needs it. It is named on the screen, but not as a private file of the user.
TEST_ONLY = ("tests/fakes/localhost.pem",)
# Searched in every file, parsable or not: a name found twice or inside a comment only adds a name to look for.
_KEY_NAME_RE = re.compile(r"""api_key_env["']?\s*=\s*["'](\w+)["']""")
SHORTEST_KEY = 8  # a shorter value, such as "local", is a placeholder and stands in many files


class _Bundle:
    """The open zip. Everything goes through ``add``, which keeps private files and keys out."""

    def __init__(self, archive: zipfile.ZipFile, keys: list[tuple[str, bytes]]) -> None:
        self._archive = archive
        self._keys = keys
        self.left_out: list[str] = []
        self.test_only: list[str] = []

    def add(self, name: str, data: bytes) -> None:
        if name in TEST_ONLY:
            self.test_only.append(name)
            return
        if any(fnmatch(part.lower(), pattern) for part in name.split("/") for pattern in PRIVATE):
            self.left_out.append(name)
            return
        for variable, key in self._keys:
            if key in data:
                raise LlmSwitchError(
                    "%s 파일 안에 환경 변수 %s의 키가 그대로 들어 있어 멈췄습니다. 파일에서 키를 지우고 다시 실행하세요."
                    % (name, variable)
                )
        self._archive.writestr(TOP + name, data)


def main(
    argv: Sequence[str] | None = None,
    *,
    root: Path = ROOT,
    run: RunCommand = proc.run,
    stored: Callable[[str], str] = winenv.stored_env,
) -> int:
    parser = argparse.ArgumentParser(description="인터넷이 없는 PC에 설치할 묶음(zip)을 만듭니다.")
    parser.add_argument("--out", type=Path, default=OUT, help="만들 zip 파일 (기본: %(default)s)")
    parser.add_argument("--uv", type=Path, help="함께 넣을 uv.exe의 경로")
    parser.add_argument("--python", type=Path, help="함께 넣을 Windows용 Python %s 폴더의 경로" % PYTHON_VERSION)
    args = parser.parse_args(argv)
    try:
        uv = _usable_uv(args.uv) if args.uv else None
        python = _usable_python(args.python) if args.python else None
        left_out, test_only = _make(args.out, root, run, _keys(root, stored), uv, python)
    except LlmSwitchError as exc:
        print(exc, file=sys.stderr)
        return 2
    except OSError as exc:
        print("파일을 읽거나 쓰지 못했습니다: %s" % exc, file=sys.stderr)
        return 2
    if left_out:
        print("개인 파일일 수 있어 넣지 않은 파일: %s" % ", ".join(left_out))
    if test_only:
        print("시험용 인증서라 넣지 않은 파일: %s" % ", ".join(test_only))
    print("묶음을 만들었습니다: %s" % args.out)
    for name, given in (("uv", uv), ("Python %s" % PYTHON_VERSION, python)):
        if given is None:
            print("%s은(는) 들어 있지 않습니다. 설치할 PC에 이미 있어야 합니다." % name)
    print("설치 방법은 묶음 안의 %s 파일에 있습니다." % INSTRUCTIONS)
    return 0


def _make(
    out: Path, root: Path, run: RunCommand, keys: list[tuple[str, bytes]], uv: Path | None, python: Path | None
) -> tuple[list[str], list[str]]:
    """Write the zip in one step, so a failure leaves no half of it. Returns the private and the test-only files left out."""
    listed = [name for name in _output(run, ["git", "ls-files", "-z"], root).split("\0") if name]
    out.parent.mkdir(parents=True, exist_ok=True)
    unfinished = out.with_name(out.name + ".part")
    try:
        with tempfile.TemporaryDirectory() as folder, zipfile.ZipFile(unfinished, "w", zipfile.ZIP_DEFLATED) as archive:
            bundle = _Bundle(archive, keys)
            for name in listed:
                bundle.add(name, (root / name).read_bytes())
            for wheel in _wheels(run, root, Path(folder)):
                bundle.add("offline/wheels/" + wheel.name, wheel.read_bytes())
            if uv:
                bundle.add("offline/uv.exe", uv.read_bytes())
            if python:
                for path in _files(python):
                    bundle.add("offline/python/" + path.relative_to(python).as_posix(), path.read_bytes())
            bundle.add(INSTRUCTIONS, _instructions(uv is not None, python is not None))
        os.replace(unfinished, out)
    finally:
        unfinished.unlink(missing_ok=True)
    return bundle.left_out, bundle.test_only


def _output(run: RunCommand, command: list[str], root: Path) -> str:
    print("실행: %s" % " ".join(command), flush=True)
    result = run(command, cwd=root, timeout=COMMAND_S)
    if not result.ok:
        reason = result.error or ("시간이 초과되었습니다" if result.timed_out else proc.tail(result.stderr.strip()))
        raise LlmSwitchError("명령이 실패해 묶음을 만들지 않았습니다: %s\n%s" % (" ".join(command), reason))
    return result.stdout


def _wheels(run: RunCommand, root: Path, folder: Path) -> list[Path]:
    """Download into ``folder``. pip compares every file with the hash in uv.lock."""
    requirements = folder / "requirements.txt"
    export = ["uv", "export", "--frozen", "--no-dev", "--no-emit-project", "--no-header", "--no-annotate"]
    requirements.write_text(_output(run, export, root), encoding="utf-8")
    to_folder = [*DOWNLOAD, "--dest", str(folder)]
    _output(run, [*to_folder, "--require-hashes", "--requirement", str(requirements)], root)
    _output(run, [*to_folder, BUILD_REQUIREMENT], root)
    return sorted(folder.glob("*.whl"))


def _files(folder: Path) -> Iterable[Path]:
    return (path for path in sorted(folder.rglob("*")) if path.is_file() and "__pycache__" not in path.parts)


def _keys(root: Path, stored: Callable[[str], str]) -> list[tuple[str, bytes]]:
    """The API keys this computer knows, by the variable names in both config files."""
    names: set[str] = set()
    for path in (root / name for name in ("config.example.toml", "config.toml")):
        if path.is_file():
            names |= _variable_names(path.read_bytes())
    found = {(name, get(name).strip()) for name in names for get in (_here, stored)}
    return [(name, key.encode()) for name, key in found if len(key) >= SHORTEST_KEY]


def _variable_names(data: bytes) -> set[str]:
    """Every api_key_env name: the ones tomllib reads under providers, plus every one a text search finds.

    The text search runs on every file, so an oddly shaped or damaged file never weakens the check. NUL bytes are
    dropped first, so a file saved as UTF-16 is searched too.
    """
    names = set(_KEY_NAME_RE.findall(data.replace(b"\0", b"").decode("utf-8-sig", errors="replace")))
    try:
        providers = tomllib.loads(data.decode("utf-8-sig")).get("providers")
    except tomllib.TOMLDecodeError, UnicodeDecodeError:
        return names
    if isinstance(providers, dict):
        values = (provider.get("api_key_env") for provider in providers.values() if isinstance(provider, dict))
        names |= {name for name in values if isinstance(name, str) and name}
    return names


def _here(name: str) -> str:
    return os.environ.get(name, "")


def _usable_uv(path: Path) -> Path:
    if path.name.lower() != "uv.exe" or not path.is_file():
        raise LlmSwitchError("uv.exe 파일이 아닙니다: %s" % path)
    if path.with_suffix(".shim").exists():
        raise LlmSwitchError(
            "이 uv.exe는 scoop이 만든 바로 가기라서 다른 PC에서 실행되지 않습니다: %s\n"
            "이 명령이 알려주는 폴더에 있는 uv.exe를 지정하세요:\n  scoop prefix uv" % path
        )
    return path


def _usable_python(path: Path) -> Path:
    """The folder of a whole Python. The python.exe of a virtual environment only starts another one."""
    folder = (path.parent if path.is_file() else path).resolve()
    library = "python%s.dll" % PYTHON_VERSION.replace(".", "")
    if not (folder / "python.exe").is_file() or not (folder / library).is_file():
        raise LlmSwitchError(
            "Windows용 Python %s이 들어 있는 폴더가 아닙니다(python.exe와 %s이 함께 있어야 합니다): %s\n"
            "이 명령으로 폴더를 찾을 수 있습니다:\n  uv python find --system %s"
            % (PYTHON_VERSION, library, folder, PYTHON_VERSION)
        )
    return folder


def _instructions(with_uv: bool, with_python: bool) -> bytes:
    uv = r"offline\uv.exe" if with_uv else "uv"
    python = r"offline\python\python.exe" if with_python else PYTHON_VERSION
    needed = [name for name, inside in (("uv", with_uv), ("Python %s" % PYTHON_VERSION, with_python)) if not inside]
    lines = ["llmswitch를 인터넷 없이 설치하는 방법", ""]
    if needed:
        lines += ["이 PC에 먼저 있어야 하는 프로그램: %s" % ", ".join(needed), ""]
    lines += [
        "1. 압축을 푼 llmswitch 폴더를 계속 둘 곳으로 옮깁니다. 설치한 뒤에는 옮기거나 지우지 마세요.",
        "",
        "2. 탐색기에서 llmswitch 폴더를 엽니다. 위쪽 주소창에 cmd라고 쓰고 Enter를 누르면 명령 창이 열립니다.",
        "",
        "3. 명령 창에서 아래 두 줄을 한 줄씩 실행합니다. 인터넷에 연결하지 않습니다.",
        "",
        "    %s venv --clear --offline --python %s .venv" % (uv, python),
        r"    %s pip install --offline --no-index --find-links offline\wheels --python .venv -e ." % uv,
        "",
        "4. 설치됐는지 확인합니다. 명령 목록이 나오면 성공입니다. 이때 config.toml 파일도 만들어집니다.",
        "",
        r"    .venv\Scripts\llm",
        "",
        r"5. docs\company-setup.md 파일을 메모장으로 열고 2번(config.toml 고치기)부터 따라 합니다.",
        r"   그 문서에 uv run llm이라고 적힌 곳에서는 .venv\Scripts\llm을 대신 쓰세요.",
        "",
    ]
    return "\r\n".join(lines).encode("utf-8-sig")


if __name__ == "__main__":
    raise SystemExit(main())
