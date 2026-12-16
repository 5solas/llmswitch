"""Install manifest persisted at ``<state_dir>/manifest.json``."""

from __future__ import annotations

import hashlib
import json
import os
import tempfile
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from llmswitch.errors import InstallError

MANIFEST_VERSION = 1


def normalize_newlines(text: str) -> str:
    """Normalize CRLF/CR line endings to LF."""
    return text.replace("\r\n", "\n").replace("\r", "\n")


def sha256_bytes(data: bytes) -> str:
    """Return the lowercase SHA-256 hex digest of raw bytes."""
    return hashlib.sha256(data).hexdigest()


def sha256_text(text: str) -> str:
    """Return the SHA-256 hex digest of UTF-8 text normalized to LF newlines."""
    return sha256_bytes(normalize_newlines(text).encode("utf-8"))


def sha256_file(path: Path) -> str:
    """Return the SHA-256 hex digest of an existing file's raw bytes."""
    try:
        return sha256_bytes(path.read_bytes())
    except OSError as exc:
        raise InstallError("cannot read %s: %s" % (path, exc)) from exc


def utc_now_iso() -> str:
    """Return the current UTC timestamp as an ISO-8601 string."""
    return datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


@dataclass
class Manifest:
    """Record of what llmswitch installed so upgrades and cleanups stay safe."""

    path: Path
    version: int = MANIFEST_VERSION
    tool_version: str = ""
    site_fingerprint: str = ""
    updated_at: str = ""
    owned_files: dict[str, str] = field(default_factory=dict)
    owned_agents: dict[str, str] = field(default_factory=dict)
    managed_json: dict[str, dict[str, Any]] = field(default_factory=dict)
    hermes_keys: dict[str, Any] = field(default_factory=dict)

    @classmethod
    def load(cls, path: Path) -> Manifest:
        """Load a manifest from disk, returning an empty Manifest when missing."""
        target = Path(path)
        if not target.exists():
            return cls(path=target)
        try:
            raw_text = target.read_text(encoding="utf-8-sig")
            data = json.loads(raw_text)
        except (OSError, ValueError) as exc:
            raise InstallError("cannot load install manifest %s: %s" % (target, exc)) from exc
        if not isinstance(data, dict):
            raise InstallError("install manifest %s must contain a JSON object" % target)

        owned_files = data.get("owned_files", {})
        owned_agents = data.get("owned_agents", {})
        managed_json = data.get("managed_json", {})
        hermes_keys = data.get("hermes_keys", {})
        if (
            not isinstance(owned_files, dict)
            or not isinstance(owned_agents, dict)
            or not isinstance(managed_json, dict)
            or not isinstance(hermes_keys, dict)
        ):
            raise InstallError("install manifest %s has invalid section types" % target)

        return cls(
            path=target,
            version=int(data.get("version", MANIFEST_VERSION)),
            tool_version=str(data.get("tool_version", "")),
            site_fingerprint=str(data.get("site_fingerprint", "")),
            updated_at=str(data.get("updated_at", "")),
            owned_files={str(k): str(v) for k, v in owned_files.items()},
            owned_agents={str(k): str(v) for k, v in owned_agents.items()},
            managed_json={str(k): dict(v) for k, v in managed_json.items() if isinstance(v, dict)},
            hermes_keys=dict(hermes_keys),
        )

    def to_dict(self) -> dict[str, Any]:
        """Serialize the manifest payload to a JSON-compatible dictionary."""
        return {
            "version": self.version,
            "tool_version": self.tool_version,
            "site_fingerprint": self.site_fingerprint,
            "updated_at": self.updated_at,
            "owned_files": dict(sorted(self.owned_files.items())),
            "owned_agents": dict(sorted(self.owned_agents.items())),
            "managed_json": {k: self.managed_json[k] for k in sorted(self.managed_json)},
            "hermes_keys": {k: self.hermes_keys[k] for k in sorted(self.hermes_keys)},
        }

    def save(self, path: Path | None = None) -> Path:
        """Persist the manifest atomically to disk with LF newlines."""
        target = Path(path) if path is not None else self.path
        target.parent.mkdir(parents=True, exist_ok=True)
        payload = json.dumps(self.to_dict(), indent=2, ensure_ascii=False) + "\n"
        fd, temp_name = tempfile.mkstemp(prefix=".manifest-", suffix=".tmp", dir=str(target.parent))
        temp_path = Path(temp_name)
        try:
            with os.fdopen(fd, "wb") as handle:
                handle.write(payload.encode("utf-8"))
            os.replace(str(temp_path), str(target))
        except OSError as exc:
            if temp_path.exists():
                try:
                    temp_path.unlink()
                except OSError:
                    pass
            raise InstallError("cannot save install manifest %s: %s" % (target, exc)) from exc
        self.path = target
        return target


def load(path: Path) -> Manifest:
    """Load an install manifest from ``path``, returning an empty one when missing."""
    return Manifest.load(path)
