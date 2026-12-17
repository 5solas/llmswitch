"""SQLite translation cache with WAL concurrency and in-process single-flight."""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import logging
import sqlite3
import threading
import time
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any, TypedDict

from llmswitch.translate import common
from llmswitch.translate.common import Direction

logger = logging.getLogger(__name__)


class CacheStats(TypedDict):
    rows: int
    bytes: int
    journal_mode: str


LOCK_WAIT_S = 5.0  # for another program that is using the file
DAY_S = 86400.0
KEEP_DAYS = 30  # since a translation was used last; the question itself is stored with it
_HEX_CHARS = frozenset("0123456789abcdefABCDEF")
_QUERY_BATCH_SIZE = 500
_CREATE_TABLE_SQL = """
CREATE TABLE IF NOT EXISTS translations (
    key TEXT PRIMARY KEY,
    direction TEXT NOT NULL,
    source TEXT NOT NULL,
    target TEXT NOT NULL,
    created REAL NOT NULL,
    used REAL NOT NULL
)
"""


def cache_key(direction: Direction, model_id: str, text: str) -> str:
    """Deterministic SHA-256 cache key scoped by prompt version, model, direction and source text."""
    payload = "%s\0%s\0%s\0%s" % (common.PROMPT_VERSION, model_id, direction, text)
    return hashlib.sha256(payload.encode("utf-8", "surrogatepass")).hexdigest()


def _storable(text: str) -> str:
    """``text`` without halves of surrogate pairs, which SQLite refuses."""
    return text.encode("utf-8", "replace").decode("utf-8")


def _is_sha_prefix(value: str) -> bool:
    return len(value) >= 4 and all(character in _HEX_CHARS for character in value)


class TranslationCache:
    """Persistent SQLite cache (with memory fallback) and in-process single-flight deduplication."""

    def __init__(self, path: Path | None) -> None:
        self._lock = threading.Lock()
        self._inflight: dict[str, asyncio.Task[Any]] = {}
        self._inflight_waiters: dict[asyncio.Task[Any], int] = {}
        self._path: Path | None = None
        self.memory_fallback: bool = False
        self._journal_mode: str = "memory"
        self._closed: bool = False
        self._cleaned = 0.0  # when old translations were deleted last

        if path is None:
            self._connection, self._journal_mode = self._open_memory()
            return

        target_path = Path(path)
        try:
            self._connection, self._journal_mode = self._open_file(target_path)
            self._path = target_path
        except (OSError, sqlite3.Error) as exc:
            logger.warning(
                "번역 보관 파일 %s: 열지 못했습니다(%s). 중계기를 끌 때까지만 번역을 기억합니다.", target_path, exc
            )
            self.memory_fallback = True
            self._connection, self._journal_mode = self._open_memory()

    def _open_memory(self) -> tuple[sqlite3.Connection, str]:
        connection = sqlite3.connect(":memory:", check_same_thread=False)
        row = connection.execute("PRAGMA journal_mode").fetchone()
        journal_mode = str(row[0]).lower() if row and row[0] is not None else "memory"
        connection.execute(_CREATE_TABLE_SQL)
        connection.commit()
        return connection, journal_mode

    def _open_file(self, target_path: Path) -> tuple[sqlite3.Connection, str]:
        if target_path.is_dir():
            raise OSError("Cache path is a directory: %s" % target_path)
        target_path.parent.mkdir(parents=True, exist_ok=True)
        connection = sqlite3.connect(str(target_path), timeout=5.0, check_same_thread=False)
        try:
            connection.execute("PRAGMA busy_timeout=5000")
            connection.execute("PRAGMA secure_delete=ON")  # deleted questions leave nothing in unused space
            row = connection.execute("PRAGMA journal_mode=WAL").fetchone()
            journal_mode = str(row[0]).lower() if row and row[0] is not None else ""
            connection.execute(_CREATE_TABLE_SQL)
            connection.commit()
        except BaseException:
            connection.close()
            raise
        return connection, journal_mode

    def _get_many_sync(self, keys: list[str]) -> dict[str, str]:
        unique_keys = list(dict.fromkeys(keys))
        if not unique_keys:
            return {}
        now = time.time()
        found: dict[str, str] = {}
        with self._lock:
            self._delete_old(now)
            for offset in range(0, len(unique_keys), _QUERY_BATCH_SIZE):
                batch = unique_keys[offset : offset + _QUERY_BATCH_SIZE]
                placeholders = ",".join("?" for _ in batch)
                rows = self._connection.execute(
                    "SELECT key, target FROM translations WHERE key IN (%s)" % placeholders,
                    batch,
                ).fetchall()
                for row_key, row_target in rows:
                    found[str(row_key)] = str(row_target)
            if found:
                hit_keys = list(found.keys())
                for offset in range(0, len(hit_keys), _QUERY_BATCH_SIZE):
                    batch = hit_keys[offset : offset + _QUERY_BATCH_SIZE]
                    placeholders = ",".join("?" for _ in batch)
                    self._connection.execute(
                        "UPDATE translations SET used = ? WHERE key IN (%s)" % placeholders,
                        [now, *batch],
                    )
                self._connection.commit()
        return found

    def _delete_old(self, now: float) -> None:
        """Once a day. Looking for a translation comes before every new one, so this is the place."""
        if now - self._cleaned < DAY_S:
            return
        self._connection.execute("DELETE FROM translations WHERE used < ?", (now - KEEP_DAYS * DAY_S,))
        self._connection.commit()
        self._connection.execute("PRAGMA wal_checkpoint(TRUNCATE)")  # the old texts leave the main file too
        self._cleaned = now

    def delete_old(self) -> None:
        """For the relay's own daily cleaning, which does not wait for a translation."""
        with self._lock:
            self._delete_old(time.time())

    async def get_many(self, keys: list[str]) -> dict[str, str]:
        if not keys:
            return {}
        return await asyncio.to_thread(self._get_many_sync, keys)

    def _put_sync(self, key: str, direction: Direction, source: str, target: str) -> None:
        now = time.time()
        with self._lock:
            self._connection.execute(
                """
                INSERT INTO translations (key, direction, source, target, created, used)
                VALUES (?, ?, ?, ?, ?, ?)
                ON CONFLICT(key) DO UPDATE SET
                    direction = excluded.direction,
                    source = excluded.source,
                    target = excluded.target,
                    used = excluded.used
                """,
                (key, direction, _storable(source), _storable(target), now, now),
            )
            self._connection.commit()

    async def put(self, key: str, direction: Direction, source: str, target: str) -> None:
        await asyncio.to_thread(self._put_sync, key, direction, source, target)

    @staticmethod
    def _consume_task_result(done_task: asyncio.Task[Any]) -> None:
        # Retrieve any exception when no caller remains awaiting to avoid warnings on GC.
        if not done_task.cancelled():
            done_task.exception()

    async def once[T](self, key: str, make: Callable[[], Awaitable[T]]) -> T:
        """Deduplicate concurrent translations of the same key within this process."""
        task = self._inflight.get(key)
        if task is None or task.done():

            async def _runner() -> T:
                return await make()

            task = asyncio.create_task(_runner())
            self._inflight[key] = task
            self._inflight_waiters[task] = 0
            task.add_done_callback(self._consume_task_result)

        self._inflight_waiters[task] += 1
        try:
            return await asyncio.shield(task)
        finally:
            remaining = self._inflight_waiters.get(task, 0) - 1
            if remaining <= 0:
                self._inflight_waiters.pop(task, None)
                if not task.done():
                    task.cancel()
            else:
                self._inflight_waiters[task] = remaining
            if remaining <= 0 or task.done():
                if self._inflight.get(key) is task:
                    del self._inflight[key]

    def stats(self) -> CacheStats:
        with self._lock:
            row = self._connection.execute("SELECT COUNT(*) FROM translations").fetchone()
            row_count = int(row[0]) if row is not None else 0
        byte_size = 0
        if self._path is not None and not self.memory_fallback:
            for candidate in (self._path, Path(str(self._path) + "-wal")):
                try:
                    byte_size += candidate.stat().st_size
                except OSError:
                    pass
        return {"rows": row_count, "bytes": byte_size, "journal_mode": self._journal_mode}

    @staticmethod
    def read_stats(path: Path) -> CacheStats | None:
        """Stats of a cache file opened read-only (no WAL switch, no table creation); None if it is missing."""
        target = Path(path)
        if not target.is_file():
            return None
        connection = sqlite3.connect(target.resolve().as_uri() + "?mode=ro", uri=True, timeout=5.0)
        try:
            row = connection.execute("PRAGMA journal_mode").fetchone()
            journal_mode = str(row[0]).lower() if row and row[0] is not None else ""
            table = connection.execute(
                "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'translations'"
            ).fetchone()
            rows = 0
            if table is not None:
                count = connection.execute("SELECT COUNT(*) FROM translations").fetchone()
                rows = int(count[0]) if count is not None else 0
        finally:
            connection.close()
        byte_size = 0
        for candidate in (target, Path(str(target) + "-wal")):
            try:
                byte_size += candidate.stat().st_size
            except OSError:
                pass
        return {"rows": rows, "bytes": byte_size, "journal_mode": journal_mode}

    @staticmethod
    def clear_file(path: Path) -> int:
        """Delete every translation from the file, also what SQLite would leave in unused space. Returns how many.

        Raises ``sqlite3.Error`` and logs nothing: whoever asked for it is told.
        """
        with contextlib.closing(sqlite3.connect(path, timeout=LOCK_WAIT_S)) as connection:
            table = connection.execute("SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'translations'")
            if table.fetchone() is None:
                return 0
            count = connection.execute("DELETE FROM translations").rowcount
            connection.commit()
            connection.execute("VACUUM")
            connection.execute("PRAGMA wal_checkpoint(TRUNCATE)")
            return count

    def _match_clause(self, text_or_sha: str) -> tuple[str, tuple[str, ...]]:
        if _is_sha_prefix(text_or_sha):
            return "source = ? OR key LIKE ?", (text_or_sha, text_or_sha.lower() + "%")
        return "source = ?", (text_or_sha,)

    def find(self, text_or_sha: str) -> list[tuple[str, str, str]]:
        if not text_or_sha:
            return []
        where_clause, params = self._match_clause(text_or_sha)
        with self._lock:
            rows = self._connection.execute(
                "SELECT key, source, target FROM translations WHERE %s ORDER BY used DESC, key ASC" % where_clause,
                params,
            ).fetchall()
        return [(str(row[0]), str(row[1]), str(row[2])) for row in rows]

    def forget(self, text_or_sha: str) -> int:
        if not text_or_sha:
            return 0
        where_clause, params = self._match_clause(text_or_sha)
        with self._lock:
            cursor = self._connection.execute("DELETE FROM translations WHERE %s" % where_clause, params)
            self._connection.commit()
            return int(cursor.rowcount)

    def clear(self) -> int:
        with self._lock:
            cursor = self._connection.execute("DELETE FROM translations")
            self._connection.commit()
            return int(cursor.rowcount)

    def close(self) -> None:
        with self._lock:
            if not self._closed:
                self._connection.close()
                self._closed = True

    def __enter__(self) -> TranslationCache:
        return self

    def __exit__(self, exc_type: object, exc: object, tb: object) -> None:
        self.close()
