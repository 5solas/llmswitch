"""Checks that an answer is Korean. An English one is held back until it has been translated.

Only for models with the translation mark, and only for answers in the OpenAI format.
"""

from __future__ import annotations

import json
import re
from typing import Any

from llmswitch.translate.answer import AnswerJudge, judge_text
from llmswitch.translate.common import DONE
from llmswitch.translate.defaults import DEFAULT_TRANSLATION
from llmswitch.translate.sse import split_events

_ANSWER = DEFAULT_TRANSLATION["answer"]
# What the judge acts on before the first words of the answer. Thinking models send thousands of events before that.
_OF_INTEREST_RE = re.compile(
    rb'"(?:content"\s*:\s*"[^"]|tool_calls"\s*:\s*\[\s*[^\s\]]|finish_reason"\s*:\s*"|error"\s*:\s*[^\sn]'
    rb'|index"\s*:\s*[1-9])|\[DONE\]'
)


class AnswerCheck:
    """One streamed answer. Once ``decided`` is true, the rest of the stream needs no check."""

    def __init__(self, now: float) -> None:
        self._judge = AnswerJudge(_ANSWER, notice=False, now=now)

    @property
    def decided(self) -> bool:
        return self._judge.decided

    @property
    def verdict(self) -> str:
        """For Record.answer."""
        return _verdict(self._judge.label)

    def feed(self, events: bytes, now: float) -> bytes:
        """Take whole events, or b"" when time has passed. Returns what the tool may have by now."""
        if not events:
            out = self._judge.tick(now)
        elif not self._judge.is_holding() and _OF_INTEREST_RE.search(events) is None:
            return events
        else:
            out = [passed for event in split_events(events) for passed in self._judge.feed(event, now)]
        return b"".join(event.raw for event in out)

    def end(self, now: float) -> bytes:
        """The stream is over. Unless ``decided`` is true now, the answer is English and waits for ``finish``."""
        return b"" if self.decided or self._judge.wants_remedy else self.feed(DONE.raw, now)

    @property
    def text(self) -> str:
        return self._judge.remedy_text()

    def finish(self, korean: str | None) -> bytes:
        """The rest of the stream: the answer in ``korean``, or as it came when there is no translation."""
        return b"".join(event.raw for event in self._judge.finish_remedy(korean))


def english_text(body: bytes) -> tuple[str, str]:
    """The verdict on a whole answer for Record.answer, and its text when that is English, else ""."""
    message = _message(_load(body))
    if message is None:
        return "not-checked", ""
    label = judge_text(message["content"], _ANSWER)[0]
    return _verdict(label), message["content"] if label == "english" else ""


def with_text(body: bytes, text: str) -> bytes:
    """A whole answer with another text."""
    data = _load(body)
    message = _message(data)
    assert message is not None
    message["content"] = text
    return json.dumps(data, ensure_ascii=False).encode("utf-8", "backslashreplace")


def _verdict(label: str | None) -> str:
    return "korean" if label == "korean" else "not-checked"


def _load(body: bytes) -> Any:
    try:
        return json.loads(body)
    except ValueError:
        return None


def _message(data: Any) -> dict[str, Any] | None:
    """The message of a whole answer, when it is one text and nothing else."""
    choices = data.get("choices") if isinstance(data, dict) else None
    if not isinstance(choices, list) or len(choices) != 1 or not isinstance(choices[0], dict):
        return None
    message = choices[0].get("message")
    if not isinstance(message, dict) or message.get("tool_calls") or not isinstance(message.get("content"), str):
        return None
    return message
