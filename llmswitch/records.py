"""What the relay remembers about requests: numbers and names, never message text."""

from __future__ import annotations

import json
import logging
import re
import time
from collections import Counter, deque
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict, dataclass
from datetime import date, timedelta
from itertools import islice
from pathlib import Path
from typing import Any, NamedTuple

from llmswitch.config import ROLES

KEEP_RECENT = 500
KEEP_USES = 20_000  # more than an hour of requests, see Records.by_role
KEEP_DAYS = 30
KEEP_PAIRS = 50

_DAILY_RE = re.compile(r"\d{8}\.jsonl")

logger = logging.getLogger(__name__)


@dataclass
class Record:
    """One request of a tool. The exchange fills it in while it runs."""

    ts: float = 0.0  # time.time() at arrival
    id: str = ""
    tool: str = ""
    requested: str = ""  # the model name the tool asked for
    role: str | None = None
    model: str = ""  # config name of the model that was asked last
    upstream_model: str = ""  # its id on the server
    fallback_from: str | None = None  # the assigned model, when another one was asked instead
    status: int = 0
    error: str = ""  # plain Korean, without secrets or message text
    wait_ms: int = 0  # spent waiting for free slots, of the model and of the translator
    first_ms: int = 0  # arrival until the first output
    total_ms: int = 0
    out_tokens: int = 0
    limit: int = 0  # the longest answer the request allowed, as it was sent to the model; 0 when it named none
    output: int = 0  # the longest answer config.toml allowed this model at that time
    cut: bool = False  # the answer reached its longest length and stopped there
    input: str = "not-applicable"
    answer: str = ""
    hangul_left: bool = False
    skipped: int = 0
    history_uncached: int = 0
    canary: str = ""  # the marker `llm test` put into its question
    tools: bool = False  # the request offered tools to the model; nothing of the tools themselves is kept


class Cut(NamedTuple):
    """Where an answer was cut: ``limit`` and ``output`` as in ``Record``."""

    model: str
    limit: int
    output: int


class Records:
    """The newest requests in memory, and all of them in one file per day. Use from one thread."""

    def __init__(self, folder: Path) -> None:
        self._folder = folder
        self._recent: deque[Record] = deque(maxlen=KEEP_RECENT)
        self._uses: deque[tuple[float, str]] = deque(maxlen=KEEP_USES)
        self._trouble: deque[tuple[float, str]] = deque(maxlen=KEEP_USES)  # see translation_trouble
        self._cuts: deque[tuple[float, Cut]] = deque(maxlen=KEEP_USES)  # see cut_answers
        self._last_used: dict[tuple[str, str], float] = {}
        self._writer = ThreadPoolExecutor(1, "records")  # one thread keeps the order
        self._cleaned = ""
        self._warned = False

    def add(self, rec: Record) -> None:
        """Keep a finished request. Returns at once; a thread writes the file."""
        self._recent.appendleft(rec)
        self._trouble.extend((rec.ts, kind) for kind in _trouble(rec))
        if rec.cut and rec.tools:
            self._cuts.append((rec.ts, Cut(rec.model, rec.limit, rec.output)))
        if rec.role is not None:
            self._uses.append((rec.ts, rec.role))
            path = (rec.tool, rec.role)
            self._last_used[path] = max(rec.ts, self._last_used.get(path, rec.ts))
        self._writer.submit(self._write, rec.ts, json.dumps(asdict(rec), ensure_ascii=False))

    def recent(self, n: int) -> list[dict[str, Any]]:
        """Newest first."""
        return [asdict(rec) for rec in islice(self._recent, n)]

    def last_used(self) -> dict[tuple[str, str], float]:
        """When each tool last used each role since the start, also when the record itself is gone."""
        return dict(self._last_used)

    def by_role(self, since_s: float) -> dict[str, int]:
        """Requests per role in the last ``since_s`` seconds; a role nobody used counts 0."""
        start = time.time() - since_s
        counts = Counter(role for ts, role in self._uses if ts >= start)
        return {role: counts[role] for role in ROLES}

    def translation_trouble(self, since_s: float) -> dict[str, int]:
        """Requests of the last ``since_s`` seconds whose translation went wrong.

        ``failed``: the question stayed Korean; ``left``: the translation has Korean in it; ``answer``: the answer
        could not be turned into Korean.
        """
        start = time.time() - since_s
        counts = Counter(kind for ts, kind in self._trouble if ts >= start)
        return {kind: counts[kind] for kind in ("failed", "left", "answer")}

    def cut_answers(self, since_s: float) -> dict[Cut, int]:
        """Answers of the last ``since_s`` seconds that stopped at their longest length, counted.

        Only for requests with tools, which are the work itself: titles and summaries are kept short on purpose.
        """
        start = time.time() - since_s
        return dict(Counter(cut for ts, cut in self._cuts if ts >= start))

    def close(self) -> None:
        """Wait until everything is written."""
        self._writer.shutdown()

    def _write(self, ts: float, line: str) -> None:
        name = time.strftime("%Y%m%d.jsonl", time.localtime(ts))
        try:
            self._folder.mkdir(parents=True, exist_ok=True)
            with (self._folder / name).open("a", encoding="utf-8", errors="backslashreplace", newline="\n") as file:
                file.write(line + "\n")
            if name != self._cleaned:
                self._cleaned = name
                self._delete_old(date.fromtimestamp(ts))
        except OSError as exc:
            if not self._warned:
                self._warned = True
                logger.warning("요청 기록을 %s 폴더에 쓰지 못했습니다: %s", self._folder, exc.strerror)

    def _delete_old(self, today: date) -> None:
        oldest = (today - timedelta(days=KEEP_DAYS)).strftime("%Y%m%d.jsonl")
        for path in self._folder.iterdir():
            if _DAILY_RE.fullmatch(path.name) and path.name < oldest:
                path.unlink()


def _trouble(rec: Record) -> list[str]:
    found = []
    if rec.input == "failed":
        found.append("failed")
    elif rec.hangul_left or rec.input == "hangul-left":
        found.append("left")
    if rec.answer == "failed":
        found.append("answer")
    return found


class Pairs:
    """The newest translated questions next to their English text. Memory only."""

    def __init__(self) -> None:
        self._pairs: deque[dict[str, Any]] = deque(maxlen=KEEP_PAIRS)

    def add(self, *, tool: str, model: str, source: str, english: str) -> None:
        # Half a surrogate pair could not be sent to the web page.
        source, english = (text.encode("utf-8", "replace").decode("utf-8") for text in (source, english))
        self._pairs.appendleft({"ts": time.time(), "tool": tool, "model": model, "source": source, "english": english})

    def recent(self, n: int) -> list[dict[str, Any]]:
        """Newest first."""
        return list(islice(self._pairs, n))
