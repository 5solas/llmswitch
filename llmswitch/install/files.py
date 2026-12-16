"""Whole-file reads and writes for the installer: a reader never sees half of a settings file."""

from __future__ import annotations

import contextlib
import os
import shutil
import tempfile
from collections.abc import Iterable
from pathlib import Path


def read(path: Path) -> bytes | None:
    """The bytes of ``path``, or None when nothing is there. A folder in its place raises OSError."""
    try:
        return path.read_bytes()
    except FileNotFoundError, NotADirectoryError:
        return None


def put(path: Path, data: bytes | None) -> None:
    """Make ``path`` hold ``data``; None means that the file must not exist."""
    if data is None:
        path.unlink(missing_ok=True)
    else:
        write_atomic(path, data)


def write_atomic(path: Path, data: bytes) -> None:
    """Replace ``path`` in one step. A new file is readable by its owner only, and executable if it is a script."""
    path.parent.mkdir(parents=True, exist_ok=True)
    temp: Path | None = None
    try:
        with tempfile.NamedTemporaryFile("wb", prefix=".llmswitch-", dir=path.parent, delete=False) as handle:
            temp = Path(handle.name)
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        if path.exists():
            shutil.copymode(path, temp)
        elif data.startswith(b"#!"):
            temp.chmod(0o755)
        os.replace(temp, path)
    except BaseException:
        if temp is not None:
            with contextlib.suppress(OSError):  # the first error is the one to report
                temp.unlink(missing_ok=True)
        raise


def missing_folders(path: Path) -> list[Path]:
    """The folders above ``path`` that do not exist yet, the innermost first."""
    missing = []
    for folder in path.parents:
        if folder.exists():
            break
        missing.append(folder)
    return missing


def remove_empty(folders: Iterable[Path]) -> None:
    """Remove those ``folders`` that are empty, inner ones first; one that holds anything stays."""
    for folder in sorted(set(folders), key=lambda folder: len(folder.parts), reverse=True):
        try:
            folder.rmdir()
        except OSError:
            continue
