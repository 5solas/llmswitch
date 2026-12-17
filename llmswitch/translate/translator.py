"""Async Gemma translator client with masking, chunking, validation and circuit breaker.

Answer (``en-ko``) translation shares the input circuit breaker and ``input.*`` settings
(``temperature``, ``chunk_chars``, ``parallel``, ``breaker_failures``, ``breaker_s``).
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
import time
from collections.abc import Callable, Sequence
from dataclasses import replace
from typing import Any, Literal

import httpx

from llmswitch import network
from llmswitch.config import ModelSpec
from llmswitch.translate.common import (
    PROMPT_VERSION,
    SYSTEM_PROMPTS,
    Direction,
    TranslateResult,
    build_request_body,
    strip_thought,
)
from llmswitch.translate.facts import missing
from llmswitch.translate.hangul import hangul_share
from llmswitch.translate.mask import Masked, mask, split_chunks, unmask

__all__ = ["PROMPT_VERSION", "SYSTEM_PROMPTS", "Translator", "polarity_ok", "strip_thought"]

logger = logging.getLogger(__name__)

_PLACEHOLDER_TOKEN_RE = re.compile(r"⟦\d+⟧")

# High-precision Korean negation/prohibition/scope markers; avoids stems (만들/만큼), conjunctions (하지만),
# numerals (10만), 잘못하-, and standalone 그만.
_KOREAN_POLARITY_RE = re.compile(
    r"않"
    r"|(?<!잘)못하"
    r"|(?:^|[\s(\[\"'“‘「『])못(?=\s)"
    r"|지\s*마(?=$|[\s.,!?;:)\]}\"'”’」』]|요(?=$|[\s.,!?;:])|라(?=$|[\s.,!?;:])|세요|십시오|시)"
    r"|지\s*말"
    r"|(?<![가-힣])말고(?=$|[\s.,!?;:)\]}\"'”’」』])"
    r"|마세요|마라"
    r"|금지"
    r"|없이"
    r"|빼고|제외"
    r"|(?<=\S)(?<!지)(?<![0-9])(?<!\A그)(?<![\s(\[\"'“‘「『]그)만(?=$|[\s.,!?;:)\]}\"'”’」』])"
)

_ENGLISH_POLARITY_RE = re.compile(
    r"\b(?:not|no|never|none|nothing|neither|nor|without|avoid(?:ing|ed|s)?|except(?:ing)?|"
    r"only|just|solely|exclusively|exclud(?:e|es|ed|ing)|forbid(?:den|s|ding)?|"
    r"prohibit(?:s|ed|ing)?|refrain(?:s|ed|ing)?|untouched|unchanged|intact)\b"
    r"|n['’]t\b"
    r"|\bleave\b[^.!?\r\n]{0,60}\balone\b"
    r"|\bkeep(?:ing|s)?\b[^.!?\r\n]{0,60}\bthe same\b"
    r"|\brestrict(?:s|ing)?\b[^.!?\r\n]{0,60}\bto\b|\brestricted to\b"
    r"|\beverything but\b"
    r"|\bas(?:[ -]is| it is| they are)(?=\s*(?:$|[.,;:!?)]|(?:and|but|while|then|or)\b))",
    re.IGNORECASE,
)


def _now() -> float:
    return time.monotonic()


def _has_translatable_content(masked_text: str) -> bool:
    return bool(_PLACEHOLDER_TOKEN_RE.sub("", masked_text).strip())


def _restore_outer_whitespace(original_chunk: str, translated_core: str) -> str:
    leading_length = len(original_chunk) - len(original_chunk.lstrip())
    trailing_length = len(original_chunk) - len(original_chunk.rstrip())
    leading_whitespace = original_chunk[:leading_length]
    trailing_whitespace = original_chunk[len(original_chunk) - trailing_length :] if trailing_length > 0 else ""
    return leading_whitespace + translated_core + trailing_whitespace


# The translator was not asked, or only when the time was nearly over. That says nothing about the translator.
_NOT_ASKED = ("busy", "circuit-open")


def _is_backend_failure(reason: str) -> bool:
    return reason in ("connect", "timeout", "empty") or reason.startswith("http-")


def polarity_ok(source: str, result: str) -> bool:
    """Check that Korean negation/scope markers outside masked spans have an English counterpart."""
    # Masking rather than stripping keeps placeholder tokens adjacent to particles such as "`a.py`만".
    masked_source = mask(source, "ko-en").text
    if _KOREAN_POLARITY_RE.search(masked_source) is None:
        return True
    masked_result = mask(result, "ko-en").text
    return _ENGLISH_POLARITY_RE.search(masked_result) is not None


class Slots(asyncio.Semaphore):
    """Counts who waits."""

    waiting = 0

    async def acquire(self) -> Literal[True]:
        self.waiting += 1
        try:
            return await super().acquire()
        finally:
            self.waiting -= 1


class _Queue:
    """Measures how long one call of the translator waits for slots while it holds none itself."""

    def __init__(self) -> None:
        self.waited_s = 0.0
        self._held = 0
        self._since = _now()  # when it last had no slot

    def got_slot(self) -> None:
        self.gave_up()
        self._held += 1

    def freed_slot(self) -> None:
        self._held -= 1
        self._since = _now()

    def gave_up(self) -> None:
        """Waiting is over, with or without a slot."""
        if not self._held:
            self.waited_s, self._since = self.waited_s + _now() - self._since, _now()


class Translator:
    """Calls an OpenAI-compatible translator model with masking, chunking, validation and circuit breaker.

    Answer (``en-ko``) translation shares the input circuit breaker and ``input.*`` settings
    (``temperature``, ``chunk_chars``, ``parallel``, ``breaker_failures``, ``breaker_s``); only
    ``min_hangul_share`` and ``timeout_s`` are read from the ``answer`` section for ``en-ko``.
    ``slots`` limits the requests that run at the same time; translators can share it. ``timeout_s`` is the time for one
    request and starts when it has a slot. The deadline of a translation includes the wait for slots; when that was the
    reason why the time was not enough, the translation fails with "busy", which does not count against the translator.
    """

    def __init__(
        self,
        spec: ModelSpec,
        translation: dict[str, Any],
        client: httpx.AsyncClient,
        api_key: str | None,
        slots: asyncio.Semaphore | None = None,
    ) -> None:
        self._spec = spec
        self._input_config: dict[str, Any] = dict(translation.get("input", {}))
        self._answer_config: dict[str, Any] = dict(translation.get("answer", {}))
        self._client = client
        self._api_key = api_key or ""
        self._endpoint = spec.base_url.rstrip("/") + "/chat/completions"
        self._slots = slots or Slots(max(1, int(self._input_config.get("parallel", 4))))
        self._consecutive_failures = 0
        self._open_until: float | None = None
        self._trial_in_flight = False
        self._switch = True  # whether requests switch the thinking off; some servers refuse that
        self.on_failure: Callable[[str], None] | None = None

    def breaker_open(self, now: float) -> bool:
        """Return whether the circuit breaker blocks new requests at monotonic timestamp ``now``."""
        return self._trial_in_flight or (self._open_until is not None and now < self._open_until)

    def _notify_failure(self, reason: str) -> None:
        callback = self.on_failure
        if callback is not None:
            callback(reason)

    def _begin_request(self, now: float) -> tuple[bool, bool]:
        if self.breaker_open(now):
            return (False, False)
        if self._open_until is not None:
            self._trial_in_flight = True
            return (True, True)
        return (True, False)

    def _finish_request(
        self,
        *,
        is_trial: bool,
        backend_failure: str,
        first_failure: str,
        any_ok: bool,
    ) -> None:
        if is_trial:
            self._trial_in_flight = False

        if backend_failure:
            self._consecutive_failures += 1
            threshold = int(self._input_config.get("breaker_failures", 3))
            cooldown_seconds = float(self._input_config.get("breaker_s", 60.0))
            if is_trial or (threshold > 0 and self._consecutive_failures >= threshold):
                self._open_until = _now() + cooldown_seconds
            self._notify_failure(backend_failure)
            return

        if any_ok or (is_trial and first_failure not in _NOT_ASKED):
            self._consecutive_failures = 0
            self._open_until = None

        if first_failure:
            self._notify_failure(first_failure)

    def _build_headers(self) -> dict[str, str]:
        headers: dict[str, str] = {
            "Accept": "application/json",
            "Content-Type": "application/json",
        }
        if self._api_key:
            headers["Authorization"] = "Bearer %s" % self._api_key
        return headers

    async def _run_chunk(
        self, chunk: str, direction: Direction, deadline: float, queue: _Queue
    ) -> tuple[str | None, str]:
        """Wait for a slot until ``deadline``, then call the translator with a time limit of its own.

        A translation without some number or name of ``chunk`` gets one more try, which is told what was lost.
        """
        queued = self._slots.locked()
        try:
            async with asyncio.timeout(deadline - _now()):
                await self._slots.acquire()
        except TimeoutError:
            queue.gave_up()
            return (None, "busy")
        queue.got_slot()
        try:
            now = _now()
            if self._open_until is not None and now < self._open_until:  # it failed for others in the meantime
                return (None, "circuit-open")
            config = self._input_config if direction == "ko-en" else self._answer_config
            limit = float(config.get("timeout_s", 30.0))
            translated, reason = await self._call_chunk(chunk, direction, min(limit, deadline - now))
            if reason == "timeout" and queued and deadline - now < limit:
                reason = "busy"
            if translated is None or direction != "ko-en" or not self._input_config.get("facts_check", True):
                return (translated, reason)
            lost = missing(chunk, translated)
            if lost:
                translated, _ = await self._call_chunk(chunk, direction, min(limit, deadline - _now()), lost)
                if translated is None or missing(chunk, translated):
                    return (None, "facts")
            return (translated, "")
        finally:
            self._slots.release()
            queue.freed_slot()

    async def _call_chunk(
        self, chunk: str, direction: Direction, seconds: float, lost: Sequence[str] = ()
    ) -> tuple[str | None, str]:
        """One translation. A server that refuses the request is asked again without switching the thinking off."""
        until, switch = _now() + seconds, self._switch
        translated, reason = await self._post(chunk, direction, seconds, lost, switch)
        if switch and reason in ("http-400", "http-422"):
            without, why = await self._post(chunk, direction, until - _now(), lost, False)
            if not why:
                self._switch = False
                return (without, "")
        return (translated, reason)

    async def _post(
        self, chunk: str, direction: Direction, seconds: float, lost: Sequence[str], switch: bool
    ) -> tuple[str | None, str]:
        body = build_request_body(self._spec, self._input_config, chunk, direction, lost, switch=switch)
        try:
            # Escaped to ASCII, because the text may hold half of a surrogate pair, which UTF-8 cannot.
            content = json.dumps(body).encode("ascii")
            request = self._client.build_request(
                "POST", self._endpoint, content=content, headers=self._build_headers(), timeout=seconds
            )
            async with asyncio.timeout(seconds):
                response = await network.send(self._client, request)
        except TimeoutError, httpx.TimeoutException:
            return (None, "timeout")
        except Exception:
            logger.debug("Translator request failed with client exception.", exc_info=True)
            return (None, "connect")

        if not (200 <= response.status_code < 300):
            return (None, "http-%d" % response.status_code)

        try:
            payload = response.json()
        except ValueError:
            return (None, "empty")

        if not isinstance(payload, dict):
            return (None, "empty")
        choices = payload.get("choices")
        if not isinstance(choices, list) or not choices or not isinstance(choices[0], dict):
            return (None, "empty")

        choice = choices[0]
        if choice.get("finish_reason") == "length":
            return (None, "truncated")

        message = choice.get("message")
        if not isinstance(message, dict):
            return (None, "empty")
        content = message.get("content")
        if not isinstance(content, str):
            return (None, "empty")

        cleaned = strip_thought(content).strip()
        if not cleaned:
            return (None, "empty")
        return (_restore_outer_whitespace(chunk, cleaned), "")

    async def _translate_chunks(
        self,
        chunks: list[str],
        direction: Direction,
        deadline: float,
        queue: _Queue,
    ) -> tuple[list[str] | None, str]:
        async def run_chunk(index: int, chunk: str) -> tuple[int, str | None, str]:
            translated, reason = await self._run_chunk(chunk, direction, deadline, queue)
            return (index, translated, reason)

        results: list[str] = [""] * len(chunks)
        tasks: list[asyncio.Task[tuple[int, str | None, str]]] = []
        for index, chunk in enumerate(chunks):
            if not _has_translatable_content(chunk):
                results[index] = chunk
            else:
                tasks.append(asyncio.create_task(run_chunk(index, chunk)))

        if not tasks:
            return (results, "")

        pending: set[asyncio.Task[tuple[int, str | None, str]]] = set(tasks)

        async def cancel_pending(remaining_tasks: set[asyncio.Task[tuple[int, str | None, str]]]) -> None:
            for task in remaining_tasks:
                if not task.done():
                    task.cancel()
            if remaining_tasks:
                await asyncio.gather(*remaining_tasks, return_exceptions=True)

        busy = False
        try:
            while pending:
                done, pending = await asyncio.wait(pending, return_when=asyncio.FIRST_COMPLETED)
                for completed in done:
                    try:
                        index, translated, reason = completed.result()
                    except Exception:
                        logger.debug("Translator chunk task failed unexpectedly.", exc_info=True)
                        await cancel_pending(pending)
                        return (None, "connect")
                    if reason == "busy":  # the time is over for all; another one may know more about the translator
                        busy = True
                        continue
                    if reason or translated is None:
                        await cancel_pending(pending)
                        return (None, reason or "empty")
                    results[index] = translated
        except asyncio.CancelledError:
            await cancel_pending(pending)
            raise

        return (None, "busy") if busy else (results, "")

    def _validate(self, source: str, restored: str, direction: Direction) -> str:
        if not restored.strip():
            return "empty"

        share, letters = hangul_share(restored, direction)
        if direction == "ko-en":
            min_share = float(self._input_config.get("min_hangul_share", 0.2))
            if letters > 0 and share >= min_share:
                return "language"
        else:
            min_share = float(self._answer_config.get("min_hangul_share", 0.3))
            if share < min_share and (letters > 0 or hangul_share(source, direction)[1] > 0):
                return "language"

        source_length = len(source.strip())
        if source_length > 0 and len(restored.strip()) * 4 < source_length:
            return "length"

        if direction == "ko-en" and bool(self._input_config.get("polarity_check", True)):
            if not polarity_ok(source, restored):
                return "polarity"

        return ""

    async def _translate_one(
        self,
        text: str,
        masked: Masked,
        direction: Direction,
        deadline: float,
        queue: _Queue,
    ) -> TranslateResult:
        started = _now()

        def fail(reason: str) -> TranslateResult:
            elapsed_ms = max(0, int((_now() - started) * 1000))
            logger.debug("Translation failed (reason=%s, direction=%s, ms=%d).", reason, direction, elapsed_ms)
            return TranslateResult(ok=False, text=text, reason=reason, ms=elapsed_ms)

        if deadline <= started:
            return fail("busy")

        chunk_chars = max(1, int(self._input_config.get("chunk_chars", 4000)))
        chunks = split_chunks(masked.text, chunk_chars)

        translated_chunks, chunk_error = await self._translate_chunks(chunks, direction, deadline, queue)
        if chunk_error or translated_chunks is None:
            return fail(chunk_error or "empty")

        joined = "\n\n".join(translated_chunks)
        if not joined.strip():
            return fail("empty")

        restored = unmask(joined, masked)
        if restored is None:
            return fail("placeholder")

        validation_error = self._validate(text, restored, direction)
        if validation_error:
            return fail(validation_error)

        elapsed_ms = max(0, int((_now() - started) * 1000))
        return TranslateResult(ok=True, text=restored, reason="", ms=elapsed_ms)

    async def _translate_batch(
        self,
        texts: list[str],
        direction: Direction,
        deadline: float,
    ) -> dict[str, TranslateResult]:
        unique_texts = list(dict.fromkeys(texts))
        if not unique_texts:
            return {}

        results: dict[str, TranslateResult] = {}
        to_translate: list[tuple[str, Masked]] = []
        for item in unique_texts:
            masked = mask(item, direction)
            if not _has_translatable_content(masked.text):
                results[item] = TranslateResult(ok=True, text=item, reason="", ms=0)
            else:
                to_translate.append((item, masked))

        if not to_translate:
            return results

        allowed, is_trial = self._begin_request(_now())
        if not allowed:
            self._notify_failure("circuit-open")
            for item, _ in to_translate:
                results[item] = TranslateResult(ok=False, text=item, reason="circuit-open", ms=0)
            return results

        queue = _Queue()
        tasks = [
            asyncio.create_task(self._translate_one(item, masked, direction, deadline, queue))
            for item, masked in to_translate
        ]
        try:
            batch_results = await asyncio.gather(*tasks)
        except asyncio.CancelledError:
            for task in tasks:
                if not task.done():
                    task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            if is_trial:
                self._trial_in_flight = False
            raise
        except BaseException:
            if is_trial:
                self._trial_in_flight = False
            raise

        backend_failure = ""
        first_failure = ""
        any_ok = False
        for (item, _), result in zip(to_translate, batch_results, strict=True):
            results[item] = replace(result, queued_ms=int(queue.waited_s * 1000))
            if result.ok:
                any_ok = True
            else:
                if not first_failure:
                    first_failure = result.reason
                if not backend_failure and _is_backend_failure(result.reason):
                    backend_failure = result.reason

        if backend_failure:  # the others waited for this one
            for item, result in results.items():
                if result.reason == "busy":
                    results[item] = replace(result, reason=backend_failure)

        self._finish_request(
            is_trial=is_trial,
            backend_failure=backend_failure,
            first_failure=first_failure,
            any_ok=any_ok,
        )
        return results

    async def translate(self, text: str, direction: Direction, deadline: float) -> TranslateResult:
        """Translate ``text`` in ``direction`` before monotonic ``deadline``."""
        return (await self._translate_batch([text], direction, deadline))[text]

    async def translate_many(
        self,
        texts: list[str],
        direction: Direction,
        deadline: float,
    ) -> dict[str, TranslateResult]:
        """Translate unique ``texts`` concurrently before one shared deadline."""
        return await self._translate_batch(texts, direction, deadline)
