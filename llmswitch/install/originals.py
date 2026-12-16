"""The state before the first install: the bytes of every file llmswitch has ever touched, stored once per file."""

from __future__ import annotations

import json
import os
import re
import shutil
from collections.abc import Iterable, Mapping
from dataclasses import asdict, dataclass, field, replace
from pathlib import Path

from llmswitch.config import data_dir
from llmswitch.errors import InstallError
from llmswitch.install import files
from llmswitch.install.backup import copy_in
from llmswitch.install.manifest import sha256_bytes

INDEX = "index.json"
_INSTALL_BACKUP = re.compile(r"\d{8}-\d{6}-install(-\d+)?")
_KEPT = "kept"


@dataclass(frozen=True)
class Original:
    """One file as it was before llmswitch first touched it."""

    path: str
    tool: str
    stored: str = ""  # name of the copy in the originals folder; "" when the file did not exist
    sha256: str = ""  # of the original bytes
    installed: str = ""  # sha256 of what the last finished install left there; "" when none finished
    folders: list[str] = field(default_factory=list)  # folders that did not exist either
    edited: list[str] = field(default_factory=list)  # backup folders with versions that were not ours or the original


class UnreadableRecord(InstallError):
    """The index cannot be used. ``step`` tells in Korean what to do, because install and restore stop until then."""

    def __init__(self, index: Path, *, damaged: bool) -> None:
        self.step = "기록 파일을 열어 둔 프로그램이 있으면 닫고 다시 시도하세요: %s" % index
        if damaged:
            self.step = (
                "기록 파일의 내용이 손상되었습니다: %s\n"
                "이 파일이 있는 %s 폴더의 이름을 originals-old로 바꾸면 다시 설치할 수 있습니다. 다만 그 뒤의 llm restore는 "
                "지금 설정까지만 되돌립니다. 첫 설치 전의 설정은 %s 안에서 날짜가 가장 오래된 폴더에 있으니, 필요하면 그 "
                "폴더를 먼저 다른 곳에 복사해 두세요." % (index, index.parent.name, index.parent.parent)
            )
        super().__init__("설치 기록을 읽지 못해 멈췄습니다. 아무것도 바꾸지 않았습니다.\n" + self.step)


def backups_dir() -> Path:
    return data_dir() / "backups"


def originals_dir() -> Path:
    return backups_dir() / "originals"


def install_backups() -> list[Path]:
    """The folders with what each install replaced."""
    return [path for path in backups_dir().glob("*-install*") if _INSTALL_BACKUP.fullmatch(path.name)]


def keep(folder: Path) -> None:
    """Mark a backup that the user was told about, because it holds an edit that is nowhere else."""
    (folder / _KEPT).touch()


def remove_install_backups() -> list[Path]:
    """Delete what the installs copied, which may hold keys, except for the marked ones. Returns what is left."""
    folders = [folder for folder in install_backups() if not (folder / _KEPT).exists()]
    for folder in folders:
        shutil.rmtree(folder, ignore_errors=True)
    return [folder for folder in folders if folder.exists()]


def key(path: Path) -> str:
    """Identifies a resolved path; on Windows its spelling in upper or lower case does not matter."""
    return os.path.normcase(str(path))


class Originals:
    """The record on disk. Every change is saved at once; the index is written after the bytes it names."""

    def __init__(self, entries: Iterable[Original] = ()) -> None:
        self.entries = {key(Path(entry.path)): entry for entry in entries}

    @classmethod
    def load(cls) -> Originals:
        """An unreadable record raises: going on would store installed files as if they were the originals."""
        index = originals_dir() / INDEX
        try:
            raw = files.read(index)
            return cls() if raw is None else cls(Original(**entry) for entry in json.loads(raw)["entries"])
        except (OSError, ValueError, TypeError, KeyError) as exc:
            raise UnreadableRecord(index, damaged=not isinstance(exc, OSError)) from exc

    def remember(self, before: Mapping[Path, bytes | None], tools: Mapping[Path, str]) -> list[Path]:
        """Store the files that have no original yet, and return those. Call it before anything is written."""
        added = [path for path in before if key(path) not in self.entries]
        taken = {entry.stored for entry in self.entries.values()}
        number = 0
        for path in added:
            data = before[path]
            stored = ""
            if data is not None:
                while not stored or stored in taken:
                    number += 1
                    stored = "%04d.bin" % number
                taken.add(stored)
                files.write_atomic(originals_dir() / stored, data)
            self.entries[key(path)] = Original(
                path=str(path),
                tool=tools[path],
                stored=stored,
                sha256="" if data is None else sha256_bytes(data),
                folders=[str(folder) for folder in files.missing_folders(path)],
            )
        if added:
            self._save()
        return added

    def mark_installed(
        self, before: Mapping[Path, bytes | None], after: Mapping[Path, bytes | None], backup: Path
    ) -> None:
        """Note what a finished install left, so that ``restore`` notices later edits.

        Edits made since the install before it are noted too, with ``backup``, the folder that holds them:
        the new hash would hide them.
        """
        for path, data in after.items():
            entry, found = self.entries[key(path)], before[path]
            edited = entry.edited
            if found is not None and sha256_bytes(found) not in (entry.installed, entry.sha256):
                edited = [*edited, str(backup)]
            installed = "" if data is None else sha256_bytes(data)
            self.entries[key(path)] = replace(entry, installed=installed, edited=edited)
        self._save()

    def forget(self, paths: Iterable[Path]) -> None:
        """Drop files from the record, with their copies: an install that failed has put them back."""
        dropped = [self.entries.pop(key(path)) for path in paths]
        if not self.entries:
            self.clear()
        elif dropped:
            self._save()
            for entry in dropped:
                if entry.stored:
                    (originals_dir() / entry.stored).unlink(missing_ok=True)

    def drop_untouched(self, paths: Iterable[Path]) -> None:
        """Delete the copies of files that no install has changed. Older versions copied Hermes' .env every time."""
        dropped = []
        for path in paths:
            entry = self.entries.get(key(path))
            if entry is None:
                continue
            current = files.read(path)
            unchanged = ("" if current is None else sha256_bytes(current)) == entry.sha256
            finished = any(other.installed for other in self.entries.values() if other.tool == entry.tool)
            if unchanged or (finished and entry.installed == entry.sha256):
                dropped.append(path)
                for folder in install_backups():
                    copy = copy_in(folder, path)
                    if str(folder) not in entry.edited and copy.is_file():
                        copy.unlink()
        self.forget(dropped)

    def content(self, entry: Original) -> bytes | None:
        """The original bytes, or None when the file did not exist."""
        if not entry.stored:
            return None
        source = originals_dir() / entry.stored
        data = files.read(source)
        if data is None or sha256_bytes(data) != entry.sha256:
            raise InstallError(
                "보관해 둔 원본이 없거나 손상되어 멈췄습니다. 아무것도 되돌리지 않았습니다.\n  원래 파일: %s\n  보관한 원본: %s"
                % (entry.path, source)
            )
        return data

    def clear(self) -> None:
        self.entries.clear()
        (originals_dir() / INDEX).unlink(missing_ok=True)  # first: without it the rest means nothing
        shutil.rmtree(originals_dir(), ignore_errors=True)

    def _save(self) -> None:
        data = {"version": 1, "entries": [asdict(entry) for entry in self.entries.values()]}
        text = json.dumps(data, indent=2, ensure_ascii=False) + "\n"
        files.write_atomic(originals_dir() / INDEX, text.encode("utf-8"))


def recorded_path(tool: str, name: str) -> Path | None:
    """Where the installed file ``name`` of ``tool`` is, if it has been installed."""
    paths = [Path(entry.path) for entry in Originals.load().entries.values() if entry.tool == tool]
    return next((path for path in paths if path.name == name), None)
