"""The launchers in ~/.local/bin: `claude-local`, Claude Code through the relay, and `llm`.

Claude Code's own login and settings are not touched: the variables exist only in the started process.
The variables were checked with Claude Code 2.1.348, see docs/verified/claude.md.
"""

from __future__ import annotations

import os
import re
import shlex
import sys
from pathlib import Path

from llmswitch.config import Config
from llmswitch.errors import InstallError
from llmswitch.install import files
from llmswitch.install.apply import KIND_FILE, Change
from llmswitch.tools import relay_url
from llmswitch.tools.modelrefs import relay_models

MARK = "Made by llmswitch"  # only files with this text are replaced
CLAUDE = "claude-local"
LLM = "llm"
_SUFFIXES = ("", ".cmd", ".exe", ".bat", ".com", ".ps1")  # everything Windows may start for the bare name
_LOCAL_HOSTS = "127.0.0.1,localhost"
# -P: a json.py in the folder where `llm` is called must not replace Python's own.
# PYTHONUTF8 is set here for the programs it starts; a batch file would leave it in the user's window.
_LLM_CODE = (
    "import os, sys; os.environ['PYTHONUTF8'] = '1'; sys.argv[0] = 'llm'; "
    "from llmswitch.cli import main; sys.exit(main())"
)
_ASSIGN_RE = re.compile(r"^(?:export |set \")(ANTHROPIC_BASE_URL|\w*_MODEL)=([^\"\r\n]*)", re.MULTILINE)


def build(cfg: Config, home: Path) -> list[Change]:
    """Two commands, each as a script for Git Bash and as a batch file. Stops at a file that is not ours."""
    folder = _folder(home)
    _refuse_foreign(folder)
    variables = _variables(cfg)
    names = [*variables, "ANTHROPIC_API_KEY", "NO_PROXY"]
    notes = [] if _on_path(folder) else [_path_note(folder)]
    return [
        _change("claude", folder / CLAUDE, names, _claude_sh(variables), notes),
        _change("claude", folder / (CLAUDE + ".cmd"), names, _claude_cmd(variables)),
        _change("llm", folder / LLM, ["PYTHONUTF8"], _llm_sh()),
        _change("llm", folder / (LLM + ".cmd"), ["PYTHONUTF8"], _llm_cmd()),
    ]


def routes(cfg: Config, home: Path) -> list[tuple[str, bool]]:
    """The address and the model names in both `claude-local` files."""
    found: list[tuple[str, bool]] = []
    for name in (CLAUDE, CLAUDE + ".cmd"):
        raw = files.read(_folder(home) / name)
        if raw is None:
            continue
        values = dict(_ASSIGN_RE.findall(raw.decode("utf-8", errors="replace")))
        address = values.setdefault("ANTHROPIC_BASE_URL", "").rstrip("/")
        found += [("%s.%s" % (name, item), address == relay_url("claude")) for item in values]
    return found


def _variables(cfg: Config) -> dict[str, str]:
    # One length for the whole program, so that of the models with long work. The relay hands a question that is too
    # long for "quick" to a longer model.
    models = [model for model in relay_models(cfg) if model.name in ("lead", "build")]
    context = str(min(model.context for model in models))
    return {
        "ANTHROPIC_BASE_URL": relay_url("claude"),
        "ANTHROPIC_AUTH_TOKEN": "local",  # a placeholder; the relay needs no key
        "ANTHROPIC_MODEL": "lead",
        "ANTHROPIC_DEFAULT_OPUS_MODEL": "lead",
        "ANTHROPIC_DEFAULT_SONNET_MODEL": "build",
        "ANTHROPIC_DEFAULT_HAIKU_MODEL": "quick",
        "ANTHROPIC_DEFAULT_FABLE_MODEL": "lead",
        "CLAUDE_CODE_SUBAGENT_MODEL": "build",
        "CLAUDE_CODE_AUTO_COMPACT_WINDOW": context,
        "CLAUDE_CODE_MAX_CONTEXT_TOKENS": context,
        "CLAUDE_CODE_MAX_OUTPUT_TOKENS": str(min(model.output for model in models)),  # it asks for 32,000 without it
        "CLAUDE_CODE_DISABLE_EXPERIMENTAL_BETAS": "1",
        "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC": "1",
    }


def _claude_sh(variables: dict[str, str]) -> list[str]:
    return [
        *_sh_head("Claude Code through the relay. It starts claude itself: a .cmd would cut a task of several lines."),
        *("export %s=%s" % pair for pair in variables.items()),
        "export ANTHROPIC_API_KEY=",
        'hosts="${NO_PROXY:-${no_proxy:-}}"',
        "unset no_proxy",
        'export NO_PROXY="%s${hosts:+,$hosts}"' % _LOCAL_HOSTS,
        'exec claude "$@"',
    ]


def _claude_cmd(variables: dict[str, str]) -> list[str]:
    return [
        *_cmd_head("Claude Code through the relay."),
        *('set "%s=%s"' % pair for pair in variables.items()),
        'set "ANTHROPIC_API_KEY="',
        'if defined NO_PROXY set "NO_PROXY=,%NO_PROXY%"',
        'set "NO_PROXY=%s%%NO_PROXY%%"' % _LOCAL_HOSTS,
        "claude %*",
    ]


def _llm_sh() -> list[str]:
    python = shlex.quote(Path(sys.executable).as_posix())
    return [
        *_sh_head("The llm command."),
        'exec %s -X utf8 -P -c "%s" "$@"' % (python, _LLM_CODE),
    ]


def _llm_cmd() -> list[str]:
    python = sys.executable.replace("%", "%%")
    prepare: list[str] = []
    if not python.isascii():
        # cmd.exe reads the file line by line, so the switch to UTF-8 covers only the line with the path. The code page
        # belongs to the user's window. Its name in the answer of chcp depends on the language, the number does not.
        prepare = [
            'for /f "tokens=2 delims=:." %%a in (\'chcp\') do set "LLM_CODE_PAGE=%%a"',
            "chcp 65001 >nul",
            'set "LLM_PYTHON=%s"' % python,
            "chcp %LLM_CODE_PAGE% >nul",
        ]
        python = "%LLM_PYTHON%"
    return [
        *_cmd_head("The llm command. (goto) ends this file first, because llm restore deletes it while it runs."),
        *prepare,
        '(goto) 2>nul & "%s" -X utf8 -P -c "%s" %%*' % (python, _LLM_CODE),
    ]


def _sh_head(purpose: str) -> list[str]:
    return ["#!/bin/sh", "# %s: `llm install` rewrites this file, `llm restore` removes it." % MARK, "# %s" % purpose]


def _cmd_head(purpose: str) -> list[str]:
    return [
        "@echo off",
        "rem %s: llm install rewrites this file, llm restore removes it." % MARK,
        "rem %s" % purpose,
        "setlocal",
    ]


def _change(tool: str, path: Path, keys: list[str], lines: list[str], notes: list[str] | None = None) -> Change:
    end = "\r\n" if path.suffix == ".cmd" else "\n"
    content = "".join(line + end for line in lines).encode("utf-8")
    return Change(tool=tool, path=path, kind=KIND_FILE, keys=keys, content=content, notes=notes or [])


def _folder(home: Path) -> Path:
    return home / ".local" / "bin"


def _refuse_foreign(folder: Path) -> None:
    foreign = [
        folder / (name + suffix)
        for name in (CLAUDE, LLM)
        for suffix in _SUFFIXES
        if os.path.lexists(folder / (name + suffix)) and not _is_ours(folder / (name + suffix))
    ]
    if foreign:
        raise InstallError(
            "llmswitch가 만들지 않은 같은 이름의 파일이 있어 멈췄습니다. 아무것도 바꾸지 않았습니다. "
            "다음 파일의 이름을 바꾸거나 다른 폴더로 옮긴 뒤 llm install을 다시 실행하세요.\n%s"
            % "\n".join("  - %s" % path for path in foreign)
        )


def _is_ours(path: Path) -> bool:
    try:
        return MARK.encode() in (files.read(path) or b"")
    except OSError:
        return False


def _on_path(folder: Path) -> bool:
    def normal(entry: str) -> str:
        return os.path.normcase(os.path.normpath(os.path.expandvars(entry.strip('"'))))

    entries = os.environ.get("PATH", "").split(os.pathsep)
    return normal(str(folder)) in [normal(entry) for entry in entries if entry]


def _path_note(folder: Path) -> str:
    return (
        "%s 폴더가 PATH에 없어 llm과 claude-local 명령을 이름만으로 실행할 수 없습니다. Windows 시작 메뉴에서 "
        "'계정의 환경 변수 편집'을 열어 Path에 이 폴더를 추가하고 터미널을 새로 여세요." % folder
    )
