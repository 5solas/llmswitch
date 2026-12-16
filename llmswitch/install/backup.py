"""Backup creation, listing, and byte-exact restoration for install operations."""

from __future__ import annotations

import json
import re
import shutil
from collections.abc import Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from llmswitch.errors import InstallError
from llmswitch.install import files

INDEX_FILENAME = "index.json"
BACKUP_VERSION = 1
_SAFE_LABEL_RE = re.compile(r"[^A-Za-z0-9._-]+")


def _sanitize_label(label: str) -> str:
    cleaned = _SAFE_LABEL_RE.sub("-", label.strip()).strip("-")
    return cleaned or "backup"


def _root_anchored_relpath(resolved_path: Path) -> str:
    """Build a relative posix path under ``files/`` preserving the full absolute path."""
    parts: list[str] = ["files"]
    if resolved_path.drive:
        drive_token = resolved_path.drive.rstrip(":").replace("\\", "_").replace("/", "_")
        drive_token = drive_token.strip("_") or "drive"
        parts.append(drive_token)
        remainder = resolved_path.parts[1:]
    else:
        remainder = resolved_path.parts[1:] if resolved_path.is_absolute() else resolved_path.parts
    for part in remainder:
        if part not in ("", "/", "\\"):
            parts.append(part)
    return "/".join(parts)


def _allocate_backup_dir(backups_root: Path, label: str, now: datetime | None = None) -> Path:
    stamp = (now or datetime.now(UTC)).strftime("%Y%m%d-%H%M%S")
    base_name = "%s-%s" % (stamp, _sanitize_label(label))
    backups_root.mkdir(parents=True, exist_ok=True)
    candidate = backups_root / base_name
    counter = 2
    while candidate.exists():
        candidate = backups_root / ("%s-%02d" % (base_name, counter))
        counter += 1
    candidate.mkdir(parents=True, exist_ok=False)
    return candidate


def create_backup(paths: Sequence[Path], backups_root: Path, *, label: str) -> Path:
    """Copy existing files into a timestamped backup folder and record an index for restore."""
    now = datetime.now(UTC)
    try:
        backup_dir = _allocate_backup_dir(Path(backups_root), label, now=now)
    except OSError as exc:
        raise InstallError("cannot create backup directory under %s: %s" % (backups_root, exc)) from exc

    entries: list[dict[str, Any]] = []
    seen: set = set()

    for item in paths:
        resolved = Path(item).resolve()
        key = str(resolved)
        if key in seen:
            continue
        seen.add(key)

        try:
            is_file = resolved.is_file()
            exists = resolved.exists()
        except OSError as exc:
            raise InstallError("cannot inspect %s for backup: %s" % (resolved, exc)) from exc

        if is_file:
            relpath = _root_anchored_relpath(resolved)
            destination = backup_dir.joinpath(*relpath.split("/"))
            try:
                destination.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(str(resolved), str(destination))
            except OSError as exc:
                raise InstallError("cannot back up %s: %s" % (resolved, exc)) from exc
            entries.append(
                {
                    "original": key,
                    "existed": True,
                    "backup_relpath": relpath,
                }
            )
        elif not exists:
            entries.append(
                {
                    "original": key,
                    "existed": False,
                    "backup_relpath": None,
                }
            )
        else:
            raise InstallError("cannot back up non-regular file: %s" % resolved)

    index_payload = {
        "version": BACKUP_VERSION,
        "label": label,
        "created_at": now.strftime("%Y-%m-%dT%H:%M:%SZ"),
        "entries": entries,
    }
    index_bytes = (json.dumps(index_payload, indent=2, ensure_ascii=False) + "\n").encode("utf-8")
    try:
        (backup_dir / INDEX_FILENAME).write_bytes(index_bytes)
    except OSError as exc:
        raise InstallError("cannot write backup index in %s: %s" % (backup_dir, exc)) from exc
    return backup_dir


def add_version(backup_dir: Path, path: Path, data: bytes) -> None:
    """Keep ``data``, what ``path`` held before, next to the files that ``create_backup`` copied."""
    files.write_atomic(copy_in(backup_dir, path), data)


def copy_in(backup_dir: Path, path: Path) -> Path:
    """Where a backup holds its copy of the resolved ``path``."""
    return backup_dir / _root_anchored_relpath(path)


def list_backups(backups_root: Path) -> list[str]:
    """Return sorted backup directory names under ``backups_root``."""
    root = Path(backups_root)
    try:
        if not root.is_dir():
            return []
        names = [entry.name for entry in root.iterdir() if entry.is_dir() and (entry / INDEX_FILENAME).is_file()]
    except OSError as exc:
        raise InstallError("cannot list backups in %s: %s" % (root, exc)) from exc
    return sorted(names)


def _load_validated_entries(backup_dir: Path) -> list[dict[str, Any]]:
    index_path = backup_dir / INDEX_FILENAME
    if not index_path.is_file():
        raise InstallError("backup not found: %s" % backup_dir)

    try:
        data = json.loads(index_path.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError) as exc:
        raise InstallError("cannot read backup index %s: %s" % (index_path, exc)) from exc

    entries = data.get("entries") if isinstance(data, dict) else None
    if not isinstance(entries, list):
        raise InstallError("invalid backup index: %s" % index_path)

    validated: list[dict[str, Any]] = []
    for entry in entries:
        if not isinstance(entry, dict) or "original" not in entry or "existed" not in entry:
            raise InstallError("malformed entry in backup index %s" % index_path)
        if entry["existed"]:
            relpath = entry.get("backup_relpath")
            if not isinstance(relpath, str) or not relpath:
                raise InstallError("missing backup_relpath in %s" % index_path)
            source = backup_dir.joinpath(*relpath.split("/"))
            if not source.is_file():
                raise InstallError("missing backup file: %s" % source)
        validated.append(entry)
    return validated


def backup_label(backup_dir: Path) -> str:
    """Return the label recorded in a backup's index, or "" when the index cannot be read."""
    try:
        data = json.loads((Path(backup_dir) / INDEX_FILENAME).read_text(encoding="utf-8-sig"))
    except OSError, ValueError:
        return ""
    label = data.get("label") if isinstance(data, dict) else None
    return label if isinstance(label, str) else ""


def backup_originals(backup_dir: Path) -> list[Path]:
    """Return the original location of every file a backup would put back or delete."""
    return [Path(entry["original"]) for entry in _load_validated_entries(Path(backup_dir))]


def _apply_restore_entry(backup_dir: Path, entry: dict[str, Any]) -> Path | None:
    original = Path(entry["original"])
    if entry["existed"]:
        if original.is_dir() and not original.is_symlink():
            raise InstallError("cannot restore file over directory: %s" % original)
        source = backup_dir.joinpath(*entry["backup_relpath"].split("/"))
        try:
            original.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(str(source), str(original))
        except OSError as exc:
            raise InstallError("cannot restore %s: %s" % (original, exc)) from exc
        return original
    try:
        if original.is_file() or original.is_symlink():
            original.unlink()
            return original
        if original.is_dir():
            raise InstallError("cannot remove directory created at file path: %s" % original)
    except OSError as exc:
        raise InstallError("cannot remove %s during restore: %s" % (original, exc)) from exc
    return None


def restore_backup(backup_dir: Path, *, only_paths: Sequence[Path] | None = None) -> list[Path]:
    """Restore every backed-up file and delete files that did not exist before the backup."""
    directory = Path(backup_dir)
    validated = _load_validated_entries(directory)
    selected_keys = {str(Path(path).resolve()) for path in only_paths} if only_paths is not None else None

    restored: list[Path] = []
    for entry in validated:
        if selected_keys is not None and str(Path(entry["original"]).resolve()) not in selected_keys:
            continue
        touched = _apply_restore_entry(directory, entry)
        if touched is not None:
            restored.append(touched)

    return restored
