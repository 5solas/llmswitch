"""Gives marked models English questions: one shared translator, and one ``Question`` for every request of a tool.

Everything here works on the OpenAI-shaped view a dialect makes of a request. Translating never fails a request: what
could not be translated is sent as the user wrote it, and the record says so. Texts go to the cache and the pairs only.
"""

from __future__ import annotations

import json
import logging
import sqlite3
import threading
import time
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

import httpx

from llmswitch.config import COMPACT, Config, ModelSpec, data_dir
from llmswitch.keys import KeyProblem, usable_key
from llmswitch.translate.cache import DAY_S, TranslationCache, cache_key
from llmswitch.translate.defaults import DEFAULT_TRANSLATION
from llmswitch.translate.hangul import is_hangul
from llmswitch.translate.mask import mask
from llmswitch.translate.messages import (
    Segment,
    SegmentPlan,
    apply_translations,
    last_message_is_user,
    plan_segments,
    strip_opt_out,
)
from llmswitch.translate.translator import Slots, Translator

if TYPE_CHECKING:
    from pathlib import Path

    from llmswitch.dialect import Dialect
    from llmswitch.records import Pairs, Record

_INPUT = DEFAULT_TRANSLATION["input"]
_ANSWER = DEFAULT_TRANSLATION["answer"]
_MIN_SHARE: float = _INPUT["min_hangul_share"]
_MANY_LETTERS = 10  # this much Korean in one paragraph is more than a name or a label

logger = logging.getLogger(__name__)


class Translation:
    """The translator model and its cache, shared by all requests."""

    def __init__(self, client: httpx.AsyncClient) -> None:
        self._client = client
        self._slots = Slots(_INPUT["parallel"])
        self._cache: TranslationCache | None = None
        self._in_use: tuple[ModelSpec, str, Translator] | None = None
        self._problem = ""  # the last one that was logged
        self._store_lock = threading.Lock()
        self._stopped = threading.Event()
        self._cleaner: threading.Thread | None = None

    @property
    def waiting(self) -> int:
        """How many requests to the translator wait for one to end."""
        return self._slots.waiting

    async def known(self, cfg: Config, texts: list[str]) -> dict[str, str]:
        """The translations there are already."""
        keys = {self._key(cfg, text): text for text in texts}
        try:
            found = await self._store().get_many(list(keys))
        except sqlite3.Error as exc:
            self._cache_failed(exc)
            return {}
        return {keys[key]: english for key, english in found.items()}

    async def to_english(self, cfg: Config, texts: list[str], until: float) -> tuple[dict[str, str], int]:
        """Translations of ``texts``, without those that failed, and the milliseconds spent in the translator's queue.

        The same texts at the same time are asked for once.

        All are kept, because the next steps of a tool loop must send the same bytes as this one. Only one with Korean
        left in it makes way for another, and only for one without.
        """

        async def make() -> tuple[dict[str, str], int]:
            translator = self._translator(cfg)
            if translator is None:
                return {}, 0
            results = await translator.translate_many(texts, "ko-en", until)
            done = {text: result.text for text, result in results.items() if result.ok}
            if len(done) == len(texts):
                self._problem = ""
            kept = await self.known(cfg, list(done))
            for text, english in done.items():
                if text in kept and (_korean_left(text, english) or not _korean_left(text, kept[text])):
                    done[text] = kept[text]
                else:
                    await self._keep(self._key(cfg, text), text, english)
            return done, max((result.queued_ms for result in results.values()), default=0)

        return await self._store().once("\0".join(self._key(cfg, text) for text in texts), make)

    async def to_korean(self, cfg: Config, text: str) -> str | None:
        """An answer in Korean, None when that failed."""
        translator = self._translator(cfg)
        if translator is None:
            return None
        until = time.monotonic() + 2 * _ANSWER["timeout_s"]  # as long in the queue as for the work
        result = await translator.translate(text, "en-ko", until)
        return result.text if result.ok else None

    def start_cleaning(self) -> None:
        """Delete old questions now and once a day, in a thread, so a bad file cannot hold up the relay."""
        if self._cleaner is None:
            self._cleaner = threading.Thread(target=self._clean_daily, name="cache-cleaning", daemon=True)
            self._cleaner.start()

    def _clean_daily(self) -> None:
        while not self._stopped.is_set():
            path = data_dir() / "cache.sqlite3"
            try:
                if path.is_file():  # a file is never made only to be cleaned
                    self._clean_once(path)
            except (OSError, sqlite3.Error) as exc:
                if not self._stopped.is_set():
                    self._warn(
                        "번역 보관 파일(cache.sqlite3)에서 오래된 글을 지우지 못했습니다(%s)." % type(exc).__name__
                    )
            self._stopped.wait(DAY_S)

    def _clean_once(self, path: Path) -> None:
        with self._store_lock:
            if self._stopped.is_set():
                return
            if self._cache is None:
                cache = TranslationCache(path)
                if cache.memory_fallback:  # the file is locked for now: try again the next time
                    cache.close()
                    return
                self._cache = cache
            cache = self._cache
        cache.delete_old()

    def close(self) -> None:
        self._stopped.set()
        with self._store_lock:
            if self._cache is not None:
                self._cache.close()

    def _translator(self, cfg: Config) -> Translator | None:
        spec = cfg.models[cfg.translation.translator]
        try:
            key = usable_key(spec)
        except KeyProblem as exc:
            self._warn("번역을 맡은 %s 모델을 쓸 수 없습니다. %s" % (spec.name, exc))
            return None
        if self._in_use is None or self._in_use[:2] != (spec, key):
            translator = Translator(spec, DEFAULT_TRANSLATION, self._client, key, self._slots)
            translator.on_failure = lambda reason: self._warn(
                "번역할 글이 밀려 있어 일부는 원문을 그대로 보냅니다."
                if reason == "busy"
                else "%s 모델이 번역하지 못해 원문을 그대로 보냅니다(%s)." % (spec.name, reason)
            )
            self._in_use = (spec, key, translator)
        return self._in_use[2]

    def _warn(self, problem: str) -> None:
        """Log a problem once, not for every request, until a question is translated again."""
        if problem != self._problem:
            self._problem = problem
            logger.warning("%s", problem)

    def _store(self) -> TranslationCache:
        with self._store_lock:
            if self._cache is None:
                self._cache = TranslationCache(data_dir() / "cache.sqlite3")
            return self._cache

    def _key(self, cfg: Config, text: str) -> str:
        return cache_key("ko-en", cfg.models[cfg.translation.translator].model_id, text)

    async def _keep(self, key: str, text: str, english: str) -> None:
        try:
            await self._store().put(key, "ko-en", text, english)
        except sqlite3.Error as exc:
            self._cache_failed(exc)

    def _cache_failed(self, exc: sqlite3.Error) -> None:
        self._warn("번역 보관 파일(cache.sqlite3)을 쓰지 못했습니다(%s)." % type(exc).__name__)


@dataclass(frozen=True)
class _English:
    """What the request looks like for marked models."""

    view: dict[str, Any]
    plan: SegmentPlan
    result: str  # for Record.input
    uncached: int  # for Record.history_uncached
    found: dict[str, str]
    queued_ms: int  # for Record.wait_ms


class Question:
    """The question of one request, prepared anew for every model that is asked."""

    def __init__(self, translation: Translation, pairs: Pairs, dialect: Dialect, body: dict[str, Any]) -> None:
        self._translation = translation
        self._pairs = pairs
        self._dialect = dialect
        view = dialect.to_view(body)
        stripped, self._opt_out = strip_opt_out(view)
        if stripped.get("messages") is not view.get("messages"):
            body = dialect.apply_view(body, stripped)
        self._body = body  # for models without the mark: the user's own words, without the "!en " marker
        self._view = stripped
        self._english: _English | None = None  # translated at most once, whichever models are asked
        self._sent_english = False

    async def prepare(self, cfg: Config, rec: Record, marked: bool, deadline: float) -> tuple[dict[str, Any], bool]:
        """The body for the model named in ``rec``, and whether its answer must be in Korean.

        A conversation to be shortened stays as it is: translating all of it would take minutes and stop halfway, and
        the tool looks for its own English headings in the answer.
        """
        marked = marked and rec.role != COMPACT
        rec.input = "compaction" if rec.role == COMPACT else "model-off"
        rec.answer = ""
        rec.hangul_left = False
        rec.skipped = rec.history_uncached = 0
        self._sent_english = marked
        if not marked:
            return self._body, False

        if self._english is None:
            # Other questions may come first, but half of the time is for the model that answers.
            now = time.monotonic()
            until = min(deadline, now + max(_INPUT["timeout_s"], (deadline - now) / 2))
            self._english = await self._translate(cfg, until)
            self._remember(rec, self._english)
            rec.wait_ms += self._english.queued_ms
        english = self._english
        rec.input = english.result
        rec.skipped = english.plan.korean_kept
        rec.history_uncached = english.uncached
        body = self._dialect.apply_view(self._body, english.view) if english.found else self._body
        if not english.plan.korean_turn:
            return body, False
        rec.answer = "not-checked"
        if self._opt_out or not cfg.translation.answer_korean:
            return body, False
        check = rec.role != "quick" and self._dialect.answer_can_be_checked(body)
        return self._dialect.inject_system(body, _ANSWER["instruction"]), check

    def inspect(self, content: bytes, rec: Record, *, moved: bool) -> None:
        """Look for Korean where English should be, in the bytes that are really sent.

        ``moved`` says that the texts are in other messages there than in the tool's request.
        """
        english = self._english
        if not self._sent_english or english is None:
            return
        asked = [s for s in _asked(english.plan) if s.latest or s.text in english.found]
        if not asked:
            return
        sent = json.loads(content)["messages"]
        if moved:
            rec.hangul_left = _korean_anywhere(sent, asked, english.found)
        else:
            # The instruction may have become a message of its own in front of the others.
            message = sent[asked[0].msg_index + len(sent) - len(self._body["messages"])]
            rec.hangul_left = _korean_in_message(message, asked, english.found)
        if rec.hangul_left and rec.input in ("translated", "cached"):
            rec.input = "hangul-left"

    async def _translate(self, cfg: Config, until: float) -> _English:
        plan = plan_segments(self._view, _MIN_SHARE)
        found: dict[str, str] = {}
        queued_ms = 0
        if plan.segments:
            found = await self._translation.known(cfg, list(dict.fromkeys(s.text for s in plan.segments)))
        # Only a new question is worth a wait. In a tool loop the question has been sent, so its bytes must stay.
        latest = dict.fromkeys(s.text for s in plan.segments if s.latest)
        new = [text for text in latest if text not in found or _korean_left(text, found[text])]
        if new:
            translated, queued_ms = await self._translation.to_english(cfg, new, until)
            found |= translated
        past = {s.msg_index for s in plan.segments if not s.latest and s.text not in found}
        return _English(
            view=apply_translations(self._view, plan, found),
            plan=plan,
            result=self._result(plan, found, bool(new)),
            uncached=len(past),
            found=found,
            queued_ms=queued_ms,
        )

    def _result(self, plan: SegmentPlan, found: dict[str, str], asked_now: bool) -> str:
        if not plan.korean_turn:
            messages = self._view.get("messages")
            has_user = isinstance(messages, list) and any(
                isinstance(m, dict) and m.get("role") == "user" for m in messages
            )
            return "no-korean" if has_user else "not-applicable"
        complete = all(s.text in found for s in _asked(plan))
        if not last_message_is_user(self._view):
            return "cached" if complete else "not-applicable"
        if not complete:
            return "failed"
        return "translated" if asked_now else "cached"

    def _remember(self, rec: Record, english: _English) -> None:
        """Keep a new question next to its translation, for the web page."""
        new = [s for s in english.plan.segments if s.latest]
        if any(s.text in english.found for s in new):
            self._pairs.add(
                tool=rec.tool,
                model=rec.model,
                source="\n\n".join(s.text for s in new),
                english="\n\n".join(english.found.get(s.text, s.text) for s in new),
            )


def _asked(plan: SegmentPlan) -> list[Segment]:
    """The Korean pieces of the latest user message."""
    if not plan.korean_turn:
        return []
    return [s for s in plan.segments if s.msg_index == plan.segments[-1].msg_index]


def _korean_in_message(message: dict[str, Any], asked: list[Segment], found: dict[str, str]) -> bool:
    """Whether one of the ``asked`` pieces is Korean in ``message``, which has their translations in their places."""
    shift = 0
    part = asked[0].part_index
    for segment in asked:
        if segment.part_index != part:
            part = segment.part_index
            shift = 0
        content = message["content"]
        text = content if part is None else content[part]["text"]
        start = segment.start + shift
        length = len(found.get(segment.text, segment.text))
        if _korean_left(segment.text, text[start : start + length]):
            return True
        shift += length - len(segment.text)
    return False


def _korean_anywhere(sent: list[dict[str, Any]], asked: list[Segment], found: dict[str, str]) -> bool:
    """Whether one of the ``asked`` pieces is not English, or not at all in the user messages of ``sent``."""
    texts: list[str] = []
    for message in sent:
        if message["role"] == "user":
            content = message["content"]
            texts += [content] if isinstance(content, str) else [part.get("text", "") for part in content]
    for segment in asked:
        english = found.get(segment.text, segment.text)
        if _korean_left(segment.text, english) or not any(english in text for text in texts):
            return True
    return False


def _korean_left(source: str, english: str) -> bool:
    """Whether a translation still holds Korean, not counting what the translator must copy, such as quoted words."""
    if not any(map(is_hangul, english)):
        return False
    for kept in mask(source, "ko-en").spans:
        english = english.replace(kept, " ")
    if _is_korean(english, 1):
        return True
    return any(_is_korean(paragraph, _MANY_LETTERS) for paragraph in english.split("\n\n"))


def _is_korean(text: str, at_least: int) -> bool:
    letters = sum(map(str.isalpha, text))
    hangul = sum(map(is_hangul, text))
    return hangul >= max(at_least, _MIN_SHARE * letters)
