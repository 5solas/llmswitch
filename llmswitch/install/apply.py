"""Plans, applies and restores the settings of every tool."""

from __future__ import annotations

import contextlib
import importlib
import os
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass, field, replace
from pathlib import Path

from llmswitch.config import HOME_ENV, TOOLS, Config, home_dir
from llmswitch.contracts import HermesSetting, RunCommand
from llmswitch.errors import InstallError
from llmswitch.install import files, proc
from llmswitch.install.backup import add_version, create_backup
from llmswitch.install.manifest import sha256_bytes
from llmswitch.install.originals import Originals, backups_dir, keep, key, remove_install_backups

KIND_FILE = "file"
KIND_HERMES = "hermes"
TOOL_TITLES = {
    "hermes": "Hermes",
    "omo": "omo",
    "opencode": "opencode2",
    "omp": "omp",
    "claude": "Claude Code",
    "llm": "llm 명령",
}
LLMMANAGER_MARK = b"llmmanager-fingerprint"
LLMMANAGER_NOTE = "이 파일에는 예전 프로그램 llmmanager가 만든 설정이 들어 있습니다. 백업한 뒤 바꿉니다."
OPENCODE = ("opencode", "service")


@dataclass(frozen=True)
class Change:
    """One settings file to write, or one ordered batch of `hermes config` calls."""

    tool: str  # one of config.TOOLS or "llm"
    path: Path
    kind: str  # KIND_FILE (content = full new bytes) | KIND_HERMES (settings/unset)
    keys: list[str]  # dotted key names shown by --dry-run, never values
    content: bytes | None = None
    settings: list[HermesSetting] = field(default_factory=list)
    unset: list[str] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)  # Korean, shown before applying


def plan(cfg: Config, *, run: RunCommand = proc.run) -> list[Change]:
    """Every change an install would make. Reads files and asks Hermes where its settings are; writes nothing."""
    home = home_dir()
    changes: list[Change] = []
    for tool in TOOLS:
        module = importlib.import_module("llmswitch.tools." + tool)
        changes += module.build(cfg, home, run=run) if tool == "hermes" else module.build(cfg, home)
    return [_with_llmmanager_note(change) for change in changes]


def describe(changes: Sequence[Change]) -> str:
    """The text of --dry-run: files, key names and notes, never a value."""
    lines: list[str] = []
    for change in changes:
        title = TOOL_TITLES.get(change.tool, change.tool)
        if _targets(change):
            lines.append("[%s] %s: %s" % (title, _effect(change), change.path))
            removed = [key for key in change.keys if key in change.unset]
            lines += ["  - %s" % key for key in change.keys if key not in removed]
            lines += ["  - %s (지움)" % key for key in removed]
        else:
            lines.append("[%s] 바꾸지 않음" % title)
        lines += ["  알림: %s" % note for note in change.notes]
    return "\n".join(lines)


def apply(changes: Sequence[Change], *, run: RunCommand = proc.run, say: Callable[[str], None] = print) -> Path:
    """Make the changes and return the folder with this run's backup. A failure undoes the whole run.

    ``say`` gets Korean lines about progress and about what the user still has to do.
    """
    tools = _owners(changes)
    try:
        before = {path: files.read(path) for path in tools}
        folders = [folder for path in tools for folder in files.missing_folders(path)]
    except OSError as exc:
        raise InstallError("바꿀 파일을 읽지 못해 멈췄습니다. 아무것도 바꾸지 않았습니다.\n  %s" % exc) from exc
    originals = Originals.load()
    env_files = {path for path, tool in tools.items() if _is_env(path, tool)}
    stuck = _drop_untouched(originals, env_files)
    # Never copied before Hermes has really changed it: it holds keys, and no setting of ours belongs there.
    spared = {path for path in env_files if key(path) not in originals.entries or path in stuck}
    copied = [path for path in tools if path not in spared]
    backup = _backup(copied, "install")
    added: list[Path] = []
    try:
        added = originals.remember({path: before[path] for path in copied}, tools)
        originals.note_edits({path: before[path] for path in copied}, backup, skip=added)
        for change in changes:
            _write(change, run, say)
        after = {path: files.read(path) for path in tools}
        changed = [path for path in spared if after[path] != before[path]]
        for path in changed:
            data = before[path]
            if data is not None:
                add_version(backup, path, data)
        added += originals.remember({path: before[path] for path in changed}, tools)
        originals.note_edits({path: before[path] for path in changed}, backup, skip=added)
        originals.mark_installed({path: after[path] for path in (*copied, *changed)})
    except BaseException as exc:  # Ctrl+C too: never leave a tool with half of its settings
        outcome = _undo(before, tools, folders, originals, added, backup)
        if isinstance(exc, (InstallError, OSError)):
            raise InstallError("설치하지 못했습니다. %s\n%s" % (exc, outcome)) from exc
        say(outcome)
        raise
    if "opencode" in tools.values():
        _restart_opencode(run, say)
    return backup


def restore(*, run: RunCommand = proc.run, say: Callable[[str], None] = print) -> list[Path]:
    """Put every file back to what it was before the first install. Returns the files that changed.

    The record is kept until all of them are back, so a failed restore can be repeated.
    """
    originals = Originals.load()
    recorded = [Path(entry.path) for entry in originals.entries.values() if _is_env(Path(entry.path), entry.tool)]
    stuck = {key(path) for path in _drop_untouched(originals, recorded)}  # no install changed these
    entries = [entry for entry in originals.entries.values() if key(Path(entry.path)) not in stuck]
    if not entries:
        say("되돌릴 설정이 없습니다. llm install로 설치한 기록이 없거나 이미 되돌렸습니다.")
        return []
    targets: list[tuple[Path, bytes | None]] = []
    edited: list[Path] = []
    try:
        for entry in entries:
            path, original = Path(entry.path), originals.content(entry)
            current = files.read(path)
            if current == original:
                continue
            targets.append((path, original))
            if current is not None and (entry.edited or sha256_bytes(current) != entry.installed):
                edited.append(path)
    except OSError as exc:
        raise InstallError("파일을 읽지 못해 멈췄습니다. 아무것도 되돌리지 않았습니다.\n  %s" % exc) from exc
    if edited:
        kept = _backup(edited, "edited-after-install")
        say("설치한 뒤에 내용이 바뀐 파일이 있습니다. 되돌리기 직전의 내용은 %s 폴더에 따로 보관했습니다." % kept)
        for path in edited:
            say("  - %s" % path)
    overwritten = ["  - %s\n    보관한 폴더: %s" % (entry.path, folder) for entry in entries for folder in entry.edited]
    if overwritten:
        say("다음 파일은 llm install을 다시 실행하기 전에도 바뀌어 있었습니다. 그때의 내용도 보관되어 있습니다.")
        for line in overwritten:
            say(line)
        for folder in {Path(folder) for entry in entries for folder in entry.edited}:
            if folder.is_dir():
                keep(folder)

    failed = _put_all(targets)
    if failed:
        raise InstallError(
            "다음 파일을 되돌리지 못했습니다. 이 파일을 쓰는 프로그램을 닫고 llm restore를 다시 실행하세요.\n%s"
            % _listed(failed)
        )
    files.remove_empty(Path(folder) for entry in entries for folder in entry.folders)
    try:
        originals.clear()
    except OSError as exc:
        raise InstallError(
            "파일은 모두 되돌렸지만 설치 기록을 지우지 못했습니다. llm restore를 다시 실행하세요.\n  %s" % exc
        ) from exc
    left = remove_install_backups()
    if left:
        say("다음 백업 폴더는 지우지 못했습니다. 안에 키가 있을 수 있으니 직접 지우세요.\n%s" % _listed(left))
    tools = {entry.tool for entry in entries}
    if "opencode" in tools:
        _restart_opencode(run, say)
    if "hermes" in tools:
        say("Hermes에 열려 있던 대화는 설치했을 때의 모델을 계속 씁니다. 새 대화를 시작하세요.")
    return [path for path, _ in targets]


def _with_llmmanager_note(change: Change) -> Change:
    try:
        found = LLMMANAGER_MARK in (files.read(change.path) or b"")
    except OSError:
        return change  # apply() reports it
    return replace(change, notes=[LLMMANAGER_NOTE, *change.notes]) if found else change


def _targets(change: Change) -> list[Path]:
    """The files ``change`` writes. `hermes config set` may also touch the .env next to its settings."""
    if change.kind == KIND_HERMES:
        return [change.path, change.path.with_name(".env")] if change.settings or change.unset else []
    return [change.path]


def _is_env(path: Path, tool: str) -> bool:
    return tool == "hermes" and path.name == ".env"


def _drop_untouched(originals: Originals, paths: Iterable[Path]) -> list[Path]:
    try:
        return originals.drop_untouched(paths)
    except OSError as exc:
        raise InstallError("보관된 파일을 정리하지 못해 멈췄습니다. 설정은 바꾸지 않았습니다.\n  %s" % exc) from exc


def _effect(change: Change) -> str:
    try:
        current = files.read(change.path)
    except OSError:
        return "읽을 수 없음"
    if current is None:
        return "새로 만듦"
    return "그대로" if change.kind == KIND_FILE and current == change.content else "바꿈"


def _owners(changes: Iterable[Change]) -> dict[Path, str]:
    """Every file to be written, with links followed, and its tool. Refuses anything under ~/.claude."""
    protected = (home_dir() / ".claude").resolve()
    owners: dict[Path, str] = {}
    for change in changes:
        for target in _targets(change):
            path = target.resolve()
            if path.is_relative_to(protected):
                raise InstallError(
                    "Claude Code의 설정 폴더는 바꾸지 않습니다. 아무것도 바꾸지 않았습니다.\n  %s" % path
                )
            owners[path] = change.tool
    return owners


def _backup(paths: Iterable[Path], label: str) -> Path:
    try:
        return create_backup(list(paths), backups_dir(), label=label)
    except InstallError as exc:
        raise InstallError("백업을 만들지 못해 멈췄습니다. 설정은 바꾸지 않았습니다.\n  %s" % exc) from exc


def _write(change: Change, run: RunCommand, say: Callable[[str], None]) -> None:
    if not _targets(change):
        return
    if change.kind == KIND_HERMES:
        from llmswitch.tools import hermes  # which needs Change from this module

        say("Hermes 설정을 바꾸는 중입니다. 1~2분 걸립니다.")
        hermes.write_settings(change, run)
        return
    if change.content is None:
        raise InstallError("쓸 내용이 없습니다: %s" % change.path)
    path = change.path.resolve()
    if files.read(path) != change.content:
        files.put(path, change.content)


def _put_all(targets: Iterable[tuple[Path, bytes | None]]) -> list[Path]:
    """Write each file, going on after a failure. Returns the files that failed."""
    failed = []
    for path, data in targets:
        try:
            files.put(path, data)
        except OSError:
            failed.append(path)
    return failed


def _undo(
    before: dict[Path, bytes | None],
    tools: dict[Path, str],
    folders: list[Path],
    originals: Originals,
    added: list[Path],
    backup: Path,
) -> str:
    """Put back what this run changed and say in Korean how that went."""
    changed = []
    for path, data in before.items():
        try:
            same = files.read(path) == data
        except OSError:
            same = False
        if not same:
            changed.append((path, data))
    failed = _put_all(changed)
    files.remove_empty(folders)
    if failed:
        with contextlib.suppress(OSError):  # .env, which was not copied when it seemed to stay as it was
            originals.remember({path: before[path] for path in failed}, tools)
        return (
            "이번에 바꾼 파일 중 다음은 되돌리지 못했습니다. 이 파일을 쓰는 프로그램을 닫고 llm restore를 실행하면 "
            "첫 설치 전으로 돌아갑니다.\n%s\n이번 설치 직전의 파일은 %s 폴더에 있습니다." % (_listed(failed), backup)
        )
    for take_back in (lambda: originals.unnote_edits(backup), lambda: originals.forget(added)):
        with contextlib.suppress(OSError):  # the files are back; the record only keeps what it would not need
            take_back()
    return "이번에 바꾼 파일은 모두 설치 직전으로 되돌렸습니다."


def _restart_opencode(run: RunCommand, say: Callable[[str], None]) -> None:
    """Restart opencode's background service, but only a running one: `restart` would start it."""
    home = str(home_dir())
    env = {"USERPROFILE": home, "HOME": home} if os.environ.get(HOME_ENV) else None
    status = run([*OPENCODE, "status"], timeout=30, env=env)
    if status.error or (status.ok and "stopped" in status.stdout.lower()):
        return  # not installed, or not running
    if status.ok and run([*OPENCODE, "restart"], timeout=60, env=env).ok:
        say("켜져 있던 opencode 서비스를 새 설정으로 다시 시작했습니다.")
    else:
        say("opencode 서비스를 다시 시작하지 못했습니다. opencode를 쓰고 있다면 실행하세요: opencode service restart")


def _listed(paths: Iterable[Path]) -> str:
    return "\n".join("  - %s" % path for path in paths)
