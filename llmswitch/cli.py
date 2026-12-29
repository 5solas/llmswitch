"""The `llm` command. Whatever a command needs beyond the switches is imported when it runs, so `llm` starts fast."""

from __future__ import annotations

import argparse
import contextlib
import difflib
import importlib
import io
import re
import sys
import unicodedata
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any, NoReturn

from llmswitch import daemon, remote
from llmswitch.advice import llm_command
from llmswitch.config import COMPACT, HOST, ROLES, TOOLS, Config, data_dir, default_config_path, load_config
from llmswitch.errors import ConfigError, LlmSwitchError
from llmswitch.remote import Controls

if TYPE_CHECKING:
    from llmswitch.contracts import Finding

ROLE_TITLES = {"lead": "주력", "build": "작업", "quick": "빠른 일", "review": "검토", COMPACT: "대화 압축"}
DAILY, MODELS, SETUP, TROUBLE = "매일 쓰는 명령", "모델이 바뀌거나 느릴 때", "처음 설정할 때", "문제가 있을 때"
TURN_ON = "중계기가 꺼져 있습니다. 켜려면: llm start"
MOVED = "아직 답이 시작되지 않은 요청부터 적용됩니다."


@dataclass(frozen=True)
class Command:
    name: str
    group: str
    usage: str  # what follows "llm "
    about: str
    run: Callable[[argparse.Namespace], int]
    example: str = ""
    arguments: Mapping[str, dict[str, Any]] = field(default_factory=dict)  # for ArgumentParser.add_argument
    sentence: bool = False  # several words are one sentence, whatever they look like

    def help(self) -> str:
        example = "\n  예: llm %s" % self.example if self.example else ""
        return "%s\n  쓰는 법: llm %s%s" % (self.about, self.usage, example)


class _Parser(argparse.ArgumentParser):
    """Reads the arguments of one command. A mistake is answered in Korean with the right form."""

    def __init__(self, command: Command) -> None:
        super().__init__(prog="llm " + command.name, add_help=False, allow_abbrev=False)
        self._command = command
        for name, options in command.arguments.items():
            self.add_argument(name, **options)

    def error(self, message: str) -> NoReturn:
        raise LlmSwitchError("명령의 모양이 맞지 않습니다.\n%s" % self._command.help())


def main(argv: Sequence[str] | None = None) -> int:
    """Run one command and return the exit code: 1 when a check failed, 2 when the command could not be carried out."""
    for stream in (sys.stdout, sys.stderr):
        _make_printable(stream)
    try:
        return _run(list(sys.argv[1:] if argv is None else argv))
    except LlmSwitchError as exc:
        _say(exc, file=sys.stderr)
    except OSError as exc:
        print("파일을 읽거나 쓰지 못했습니다: %s" % exc, file=sys.stderr)
    except KeyboardInterrupt:
        print("중단했습니다.", file=sys.stderr)
        return 130
    return 2


def _run(args: list[str]) -> int:
    name, rest = (args[0], args[1:]) if args else ("", [])
    asks_help = {"-h", "--help", "/?"}
    if name in ("", "help", *asks_help):
        _copy_example()
        print(_commands_text() + "\n")
        if llm_command() != "llm":
            print("llm 명령을 아직 설치하지 않았습니다. 그동안은 llm 대신 %s을(를) 입력하세요.\n" % llm_command())
        _show_roles(Controls(_config))
        return 0
    commands = {command.name: command for command in COMMANDS}
    if name not in commands:
        near = _closest(name, commands)
        raise LlmSwitchError(
            "'%s'은(는) 없는 명령입니다.%s\n명령 목록을 보려면 llm만 입력하세요."
            % (name, "\n  비슷한 명령: llm %s" % near if near else "")
        )
    command = commands[name]
    if command.sentence and len(rest) > 1:
        rest = ["--", *rest]  # none of them is an option
    elif asks_help.intersection(rest):
        print(command.help())
        return 0
    values = _Parser(command).parse_args(rest)
    _copy_example()
    return command.run(values)


def _say(text: object, **options: Any) -> None:
    """Print ``text`` with every `llm` command in it written as it has to be typed on this PC."""
    program = llm_command()
    if program != "llm":
        names = "|".join(command.name for command in COMMANDS)
        pattern = r"(?<!uv run )(?<![\w.\\/-])llm (?=(?:%s)(?![a-z]))" % names
        text = re.sub(pattern, lambda match: program + " ", str(text))
    print(text, **options)


def _make_printable(stream: Any) -> None:
    """A character that the console does not have becomes "?" instead of ending the program."""
    if not isinstance(stream, io.TextIOWrapper):
        return
    try:
        "한글".encode(stream.encoding)
        stream.reconfigure(errors="replace")
    except UnicodeEncodeError:  # nothing at all could be read
        stream.reconfigure(encoding="utf-8", errors="replace")


def _copy_example() -> None:
    path = default_config_path()
    example = path.with_name("config.example.toml")
    if path.exists() or not example.is_file():
        return
    with contextlib.suppress(FileExistsError), path.open("xb") as file:
        file.write(example.read_bytes())
        print("설정 파일이 없어서 config.example.toml을 복사해 만들었습니다: %s" % path)
        print("서버 주소나 모델이 다르면 이 파일의 맨 위 묶음(①~④)을 고치세요.\n")


def _config() -> Config:
    path = default_config_path()
    try:
        return load_config(path)
    except ConfigError as exc:
        problems = "".join("\n  - " + problem for problem in exc.problems)
        raise LlmSwitchError("설정 파일에 고칠 곳이 있습니다: %s%s" % (path, problems)) from None


def _known(kind: str, name: str, names: Iterable[str]) -> str:
    """``name`` if it exists. Otherwise the error gives the closest one."""
    names = list(names)
    if name in names:
        return name
    near = _closest(name, names)
    raise LlmSwitchError(
        "'%s'은(는) 없는 %s입니다.%s\n  쓸 수 있는 이름: %s"
        % (name, kind, "\n  비슷한 이름: %s" % near if near else "", ", ".join(names))
    )


def _closest(name: str, names: Iterable[str]) -> str:
    by_small_letters = {other.casefold(): other for other in names}
    found = difflib.get_close_matches(name.casefold(), by_small_letters, 1)
    return by_small_letters[found[0]] if found else ""


# ---- text


def _commands_text() -> str:
    lines = ["llm: 여러 AI 도구가 쓰는 모델을 한 곳에서 바꿉니다."]
    forms = ["llm " + command.usage for command in COMMANDS]
    width = max(map(_width, forms))
    for group in (DAILY, MODELS, SETUP, TROUBLE):
        lines += ["", group]
        lines += [
            "  %s  %s" % (_padded(form, width), command.about)
            for form, command in zip(forms, COMMANDS, strict=True)
            if command.group == group
        ]
    return "\n".join(lines)


def _show_roles(controls: Controls) -> None:
    _say("지금 쓰는 모델" if controls.running else "지금 정해 둔 모델 (%s)" % TURN_ON)
    print(_roles_text(controls.status))


def _roles_text(status: Mapping[str, Any]) -> str:
    roles = _table([role, ROLE_TITLES[role], status["roles"][role]] for role in _known_roles(status))
    return "\n".join([*roles, "  " + _preset_line(status)])


def _known_roles(status: Mapping[str, Any]) -> list[str]:
    """A relay that was started before an update does not know the newest role."""
    return [role for role in ROLES if role in status["roles"]]


def _preset_line(status: Mapping[str, Any]) -> str:
    return "프리셋: %s%s" % (status["preset"], " (일부 역할은 따로 바꿈)" if status["preset_modified"] else "")


def _table(rows: Iterable[Sequence[str]]) -> list[str]:
    rows = list(rows)
    widths = [max(map(_width, column)) for column in zip(*rows, strict=True)]
    return ["  " + "  ".join(map(_padded, row, widths, strict=True)).rstrip() for row in rows]


def _padded(text: str, width: int) -> str:
    return text + " " * (width - _width(text))


def _width(text: str) -> int:
    """Columns on the screen; a Korean letter takes two."""
    return sum(2 if unicodedata.east_asian_width(char) in "WF" else 1 for char in text)


# ---- daily use


def _start(args: argparse.Namespace) -> int:
    path = default_config_path()
    if not daemon.status(port=remote.PORT).running:
        _config()  # its mistakes are easier to read here than in the log of the relay
    _say(daemon.start(path, port=remote.PORT).message)
    _say("화면을 보려면: llm open")
    return 0


def _stop(args: argparse.Namespace) -> int:
    _say(daemon.stop(port=remote.PORT).message)
    return 0


def _status(args: argparse.Namespace) -> int:
    controls = Controls(_config)
    if not controls.running:
        _show_roles(controls)
        return 1
    status = controls.status
    uses = status["roles_last_hour"]
    print("중계기가 실행 중입니다. 화면: %s" % _page())
    print(_preset_line(status))
    print()
    roles = [
        [role, ROLE_TITLES[role], status["roles"][role], "%d건" % uses[role] if uses[role] else "없음"]
        for role in _known_roles(status)
    ]
    print("\n".join(_table([["역할", "", "모델", "최근 1시간 요청"], *roles])))
    print()
    print(
        "\n".join(
            _table(
                [
                    ["모델", "진행", "대기", "한도", "첫 응답", "속도", "영어 변환", ""],
                    *map(_model_row, status["models"]),
                ]
            )
        )
    )
    notices = [text for text in status["warnings"] if text not in status["config_problems"]]
    if status["config_problems"]:
        notices.insert(0, "설정 파일에 잘못된 곳이 있어 이전 설정으로 동작합니다: %s" % status["config_path"])
        notices[1:1] = status["config_problems"]
    if status["suggested_preset"]:
        from llmswitch.advice import bare

        text = "지금 쓰는 모델이 느립니다. 빠른 모델로 바꾸려면: llm use %s"
        notices.append(text % bare(status["suggested_preset"]))
    if notices:
        print("\n확인할 것")
        _say("\n".join("  - " + text for text in notices))
    return 0


def _model_row(model: Mapping[str, Any]) -> list[str]:
    first_ms = model["median_first_ms"]
    speed = model.get("tokens_per_s")  # a relay from before an update does not tell it
    marks = ["느림"] * model["slow"] + ["연속으로 실패해 잠시 뒤로 미룸"] * model["cooling"]
    return [
        model["name"],
        str(model["running"]),
        str(model["waiting"]),
        str(model["parallel"]),
        "기록 없음" if first_ms is None else "%.1f초" % (first_ms / 1000),
        "기록 없음" if speed is None else "초당 %.0f토큰" % speed,
        "켜짐" if model["translate"] else "꺼짐",
        ", ".join(marks),
    ]


def _page() -> str:
    return "http://%s:%d/" % (HOST, remote.PORT)


def _open(args: argparse.Namespace) -> int:
    import webbrowser

    if not daemon.status(port=remote.PORT).running:
        print(TURN_ON, file=sys.stderr)
        return 1
    if webbrowser.open(_page()):
        print("화면을 열었습니다: %s" % _page())
    else:
        print("브라우저를 열지 못했습니다. 이 주소를 브라우저에 붙여 넣으세요: %s" % _page())
    return 0


def _use(args: argparse.Namespace) -> int:
    controls = Controls(_config)
    name = _known("프리셋", args.preset, controls.status["presets"])
    controls.use_preset(name)
    _changed(controls, "%s 프리셋으로 바꿨습니다." % name, MOVED)
    print(_roles_text(controls.status))
    for text in _short_roles(controls).values():
        _say(text)
    return 0


def _set(args: argparse.Namespace) -> int:
    role = _known("역할", args.role, ROLES)
    controls = Controls(_config)
    model = _known_model(controls, args.model)
    controls.set_role(role, model)
    _changed(controls, "%s(%s) 역할을 %s 모델로 바꿨습니다." % (role, ROLE_TITLES[role], model), MOVED)
    if role in _short_roles(controls):
        _say(_short_roles(controls)[role])
    return 0


def _short_roles(controls: Controls) -> dict[str, str]:
    return controls.status.get("short_roles", {})  # a relay from before an update does not tell them


def _known_model(controls: Controls, name: str) -> str:
    return _known("모델", name, [model["name"] for model in controls.status["models"]])


def _changed(controls: Controls, text: str, start: str = "다음 요청부터 적용됩니다.") -> None:
    print("%s %s" % (text, start if controls.running else TURN_ON))


# ---- when models change


def _limit(args: argparse.Namespace) -> int:
    controls = Controls(_config)
    model = _known_model(controls, args.model)
    controls.set_limit(model, args.number)
    _changed(controls, "%s 모델에 동시에 보내는 요청을 %d개까지로 바꿨습니다." % (model, args.number))
    return 0


def _translation(args: argparse.Namespace) -> int:
    controls = Controls(_config)
    model = _known_model(controls, args.model)
    on = args.mode == "on"
    controls.set_translation(model, on)
    what = "한국어 질문을 영어로 바꿔 보냅니다." if on else "한국어 질문을 그대로 보냅니다."
    _changed(controls, "%s 모델에는 이제 %s" % (model, what))
    return 0


def _models(args: argparse.Namespace) -> int:
    from llmswitch import check

    cfg = _config()
    print("서버의 모델 목록을 config.toml과 비교합니다.\n", flush=True)
    return _report(check.compare_models(cfg))


# ---- set-up


def _install(args: argparse.Namespace) -> int:
    from llmswitch.install import apply as installer
    from llmswitch.install import proc

    changes = installer.plan(_config(), run=proc.run)
    print(installer.describe(changes))
    print()
    if args.dry_run:
        _say("미리 보기입니다. 아무것도 바꾸지 않았습니다. 이대로 바꾸려면: llm install")
        return 0
    print("이미 열려 있는 도구는 예전 설정을 계속 씁니다. 설치가 끝나면 닫았다가 다시 여세요.")
    tools = _open_tools()
    if tools:
        print("지금 실행 중인 도구: %s" % ", ".join(tools))
    print(flush=True)
    backup = installer.apply(changes, run=proc.run)
    print("설치했습니다. 바꾸기 직전의 파일은 %s 폴더에 있습니다." % backup)
    _say("첫 설치 전으로 되돌리려면: llm restore")
    if daemon.status(port=remote.PORT).running:
        _say("다음 할 일: llm test (도구마다 중계기로 연결되는지 시험합니다)")
    else:
        _say("다음 할 일: llm start (중계기가 꺼져 있으면 도구가 동작하지 않습니다)")
    return 0


def _open_tools() -> list[str]:
    """The tools that run under their own name right now. One started by node cannot be told from others."""
    from llmswitch.install import proc
    from llmswitch.install.apply import TOOL_TITLES

    if sys.platform != "win32":
        return []
    listed = proc.run(["tasklist", "/FO", "CSV", "/NH"], timeout=20).stdout.casefold()
    return [TOOL_TITLES[tool] for tool in ("hermes", "omo", "opencode", "omp") if '"%s.exe"' % tool in listed]


def _restore(args: argparse.Namespace) -> int:
    from llmswitch.install import apply as installer
    from llmswitch.install import proc
    from llmswitch.install.originals import Originals

    recorded = bool(Originals.load().entries)  # restoring clears the record
    restored = installer.restore(run=proc.run)
    if recorded:
        _end_autostart()
    if not recorded:
        print("설치 기록이 없어 아무 파일도 바꾸지 않았습니다.")
    elif restored:
        _list_restored(restored)
    else:
        print("바꾼 파일이 없습니다. 도구 설정은 이미 첫 설치 전과 같습니다.")
    _warn_of_relay_users(recorded)
    return 0


def _end_autostart() -> None:
    """No tool uses the relay any more, so nothing should start it at sign-in."""
    if sys.platform != "win32":
        return
    try:
        if (daemon.startup_folder() / daemon.AUTOSTART_NAME).exists():
            path = daemon.set_autostart(False)
            print("이제 Windows에 로그인해도 중계기가 자동으로 켜지지 않습니다. 지운 파일: %s" % path)
    except LlmSwitchError:
        pass  # a file of the user with the same name
    except OSError:
        print("중계기의 자동 시작은 끄지 못했습니다. 이 명령으로 끄세요: %s autostart off" % llm_command())


def _list_restored(restored: Sequence[Path]) -> None:
    print("첫 설치 전으로 되돌린 파일:")
    print("\n".join("  - %s" % path for path in restored))
    if any(path.stem == "llm" and not path.exists() for path in restored):
        folder = Path(__file__).resolve().parent.parent
        print("llm 명령 파일도 지웠습니다. 다시 쓰려면 %s 폴더에서 이 명령을 실행하세요:" % folder)
        print("  %s install" % llm_command())  # asked now: the launcher is gone
    print("도구 설정을 모두 첫 설치 전으로 되돌렸습니다.")


def _warn_of_relay_users(recorded: bool) -> None:
    """Name the tools that still need the relay: without a record, or when the stored originals already used it."""
    from llmswitch import bypass
    from llmswitch.install.apply import TOOL_TITLES

    titles = TOOL_TITLES | {"claude": "claude-local"}  # Claude Code itself never uses the relay
    try:
        using, unknown = bypass.relay_users(_config())
    except LlmSwitchError:  # restoring works without a valid config.toml; looking at the tools does not
        using, unknown = [], list(TOOLS)
    if unknown and not recorded:
        names = ", ".join(titles[tool] for tool in unknown)
        print("다음 도구가 아직 중계기를 쓰는지는 확인하지 못했습니다: %s" % names)
    if using:
        print("아직 중계기를 쓰도록 설정된 도구: %s" % ", ".join(titles[tool] for tool in using))
        print("중계기를 쓰기 전의 설정이 보관되어 있지 않아 llm restore로는 되돌릴 수 없습니다.")
        print("이 도구들의 설정을 직접 고치기 전에는 llmswitch를 지우지 마세요. 지우면 이 도구들이 동작하지 않습니다.")


def _autostart(args: argparse.Namespace) -> int:
    on = args.mode == "on"
    path = daemon.set_autostart(on, config_path=default_config_path())
    if on:
        print("Windows에 로그인할 때 중계기를 자동으로 켭니다. 만든 파일: %s" % path)
    else:
        print("자동으로 켜지 않습니다. 지금 켜져 있는 중계기는 그대로 둡니다.")
    return 0


# ---- trouble


def _check(args: argparse.Namespace) -> int:
    from llmswitch import check

    cfg = _config()
    print("설정과 서버를 확인합니다. 1~2분 걸릴 수 있습니다.\n", flush=True)
    return _report(check.run_checks(cfg, relay=lambda: daemon.status(port=remote.PORT)))


def _test(args: argparse.Namespace) -> int:
    livetest = importlib.import_module("llmswitch.livetest")
    cfg = _config()
    if args.parallel is None:
        print("도구를 실제로 실행해 봅니다. 길면 10분쯤 걸립니다. 그동안 이 창을 닫지 마세요.\n", flush=True)
        return _report(livetest.run_tools(cfg))
    print("요청 %d개를 동시에 보냅니다. 모델이 느린 날에는 15분쯤 걸립니다.\n" % args.parallel, flush=True)
    return _report(livetest.run_parallel(cfg, args.parallel))


def _translate(args: argparse.Namespace) -> int:
    from llmswitch.translate import quality

    text = " ".join(args.sentence)
    if args.check == bool(text):
        _Parser(_command("translate")).error("")
    cfg = _config()
    if args.check:
        print("정해 둔 문장 20개를 번역해 봅니다. 1~2분 걸립니다.\n", flush=True)
        return _report(quality.run(cfg))
    from llmswitch.translate.hangul import hangul_share

    if not hangul_share(text)[0]:
        print("한국어가 없는 문장이라 바꾸지 않고 그대로 보냅니다.")
        return 0
    english, korean, reader = quality.both_ways(cfg, text)
    if not english.ok:
        _say("번역하지 못했습니다: %s.\n원인을 확인하려면: llm check" % quality.reason_text(english.reason))
        return 1
    print("영어: %s" % english.text)
    again = korean.text if korean.ok else "되돌리지 못했습니다 (%s)" % quality.reason_text(korean.reason)
    print("다시 한국어(%s): %s" % (reader, again))
    return 0


def _cache(args: argparse.Namespace) -> int:
    import sqlite3

    from llmswitch.translate.cache import TranslationCache

    path = data_dir() / "cache.sqlite3"
    if not path.is_file():
        print("저장된 번역이 없습니다.")
        return 0
    try:
        count = TranslationCache.clear_file(path)
    except sqlite3.Error as exc:
        if getattr(exc, "sqlite_errorcode", 0) & 0xFF in (sqlite3.SQLITE_CORRUPT, sqlite3.SQLITE_NOTADB):
            text = (
                "번역을 저장한 파일이 손상되어 내용을 지울 수 없습니다. 이 파일에는 저장된 번역만 있으니 파일째 지우면 됩니다. "
                'cmd나 PowerShell 창에서 이 명령을 차례로 실행하세요:\n  llm stop\n  del "%s*"\n  llm start'
            )
            raise LlmSwitchError(text % path) from exc
        raise LlmSwitchError(
            "저장된 번역을 지우지 못했습니다. 다른 프로그램이 파일을 쓰고 있을 수 있습니다: %s\n"
            "중계기를 끄고 다시 지우세요. 이 명령을 차례로 실행하세요:\n  llm stop\n  llm cache clear\n  llm start"
            % path
        ) from exc
    print("저장된 번역 %d개를 지웠습니다." % count)
    return 0


def _report(findings: Iterable[Finding]) -> int:
    from llmswitch.advice import FAIL
    from llmswitch.check import format_findings

    findings = list(findings)
    _say(format_findings(findings))
    return int(any(finding.status == FAIL for finding in findings))


def _positive(text: str) -> int:
    number = int(text)
    if number < 1:
        raise ValueError
    return number


def _command(name: str) -> Command:
    return next(command for command in COMMANDS if command.name == name)


_ON_OFF = {"mode": {"choices": ["on", "off"]}}

COMMANDS = (
    Command("start", DAILY, "start", "중계기를 켭니다. 도구를 쓰는 동안 켜져 있어야 합니다.", _start),
    Command("stop", DAILY, "stop", "중계기를 끕니다.", _stop),
    Command("status", DAILY, "status", "역할마다 쓰는 모델, 속도, 문제를 보여줍니다.", _status),
    Command("open", DAILY, "open", "같은 내용을 보고 바꾸는 화면을 브라우저에서 엽니다.", _open),
    Command(
        "use",
        DAILY,
        "use 프리셋",
        "모든 역할의 모델을 정해 둔 조합으로 한 번에 바꿉니다.",
        _use,
        "use nemotron",
        {"preset": {}},
    ),
    Command(
        "set",
        DAILY,
        "set 역할 모델",
        "한 역할의 모델만 바꿉니다.",
        _set,
        "set lead inkling",
        {"role": {}, "model": {}},
    ),
    Command("models", MODELS, "models", "서버에 새로 생기거나 사라진 모델과 할 일을 보여줍니다.", _models),
    Command(
        "limit",
        MODELS,
        "limit 모델 숫자",
        "모델에 동시에 보내는 요청 수를 바꿉니다.",
        _limit,
        "limit nemotron 24",
        {"model": {}, "number": {"type": int}},
    ),
    Command(
        "translation",
        MODELS,
        "translation 모델 on|off",
        "한국어 질문을 영어로 바꿔 보낼지 정합니다.",
        _translation,
        "translation nemotron off",
        {"model": {}, **_ON_OFF},
    ),
    Command(
        "install",
        SETUP,
        "install [--dry-run]",
        "도구들이 중계기를 쓰도록 설정합니다. --dry-run은 바뀔 것만 보여줍니다.",
        _install,
        "install --dry-run",
        {"--dry-run": {"action": "store_true"}},
    ),
    Command("restore", SETUP, "restore", "도구 설정을 첫 설치 전으로 되돌립니다.", _restore),
    Command(
        "autostart",
        SETUP,
        "autostart on|off",
        "Windows에 로그인할 때 중계기를 켤지 정합니다.",
        _autostart,
        "autostart on",
        _ON_OFF,
    ),
    Command("check", TROUBLE, "check", "설정과 서버를 차례로 확인하고 고치는 법을 알려줍니다.", _check),
    Command(
        "test",
        TROUBLE,
        "test [--parallel 숫자]",
        "도구를 실제로 실행해 봅니다. --parallel은 요청을 한꺼번에 보내 봅니다.",
        _test,
        "test --parallel 24",
        {"--parallel": {"type": _positive}},
    ),
    Command(
        "translate",
        TROUBLE,
        "translate 문장|--check",
        "문장이 영어로 어떻게 바뀌는지 봅니다. --check는 정해 둔 문장 20개를 검사합니다.",
        _translate,
        "translate 이 파일만 고쳐 줘",
        {"sentence": {"nargs": "*"}, "--check": {"action": "store_true"}},
        sentence=True,
    ),
    Command(
        "cache",
        TROUBLE,
        "cache clear",
        "저장해 둔 번역을 모두 지웁니다.",
        _cache,
        arguments={"action": {"choices": ["clear"]}},
    ),
)


if __name__ == "__main__":
    sys.exit(main())
