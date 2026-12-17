"""A relay whose fake server also plays the translator, for the tests of English questions and Korean answers."""

from __future__ import annotations

import hashlib
import re
from collections.abc import Awaitable, Callable
from typing import Any
from unittest import mock

from llmswitch.translate.common import SYSTEM_PROMPTS
from llmswitch.translate.defaults import DEFAULT_TRANSLATION
from tests.fakes.fake_model_server import Call
from tests.server_helpers import RelayCase

QUESTION = "이 저장소의 테스트를 실행하고 실패하는 부분을 알려 주세요."
SECOND = "두 번째 요청입니다. 실패한 테스트를 고쳐 주세요."
KOREAN = "네, 확인했습니다. 요청하신 테스트를 실행했고 실패한 부분을 아래에 정리해 드리겠습니다."
ENGLISH = "Sure, I ran the tests in this repository and here is a summary of the failures you asked about."
CORRECTED = "한국어로 옮긴 답변입니다."
INSTRUCTION = DEFAULT_TRANSLATION["answer"]["instruction"]
HANGUL_RE = re.compile("[가-힣]")


def translated(body: dict[str, Any]) -> str:
    """A translator that gives the same text for the same source, keeps placeholders and passes every check."""
    system, source = (message["content"] for message in body["messages"])
    kept = " ".join(re.findall(r"⟦\d+⟧", source))
    if system == SYSTEM_PROMPTS["en-ko"]:
        return (CORRECTED + " ") * (len(source) // 12 + 1) + kept
    digest = hashlib.md5(source.encode("utf-8", "surrogatepass")).hexdigest()[:8]
    facts = " ".join(re.findall(r"[0-9A-Za-z_.,:*/-]+", re.sub(r"⟦\d+⟧", " ", source)))
    return "Translated %s, not only" % digest + " text" * (len(source) // 5) + " %s %s" % (facts, kept)


def completion(text: str, **message: Any) -> dict[str, Any]:
    choice = {"index": 0, "message": {"role": "assistant", "content": text, **message}, "finish_reason": "stop"}
    return {"id": "c1", "choices": [choice], "usage": {"completion_tokens": 7}}


def users(call: Call) -> list[Any]:
    return [message["content"] for message in call.body["messages"] if message["role"] == "user"]


def system(call: Call) -> str:
    return "".join(message["content"] for message in call.body["messages"] if message["role"] == "system")


def to_korean(call: Call) -> bool:
    """Whether the translator was asked to correct an answer."""
    return call.body["messages"][0]["content"] == SYSTEM_PROMPTS["en-ko"]


class TranslationCase(RelayCase):
    """gemma translates and nemotron is the marked model. A test may replace ``translate`` and ``answer``."""

    async def asyncSetUp(self) -> None:
        await super().asyncSetUp()
        # The debug mode of asyncio keeps the stack of every task and callback; checking the files for changes on each
        # of them takes most of the time of a test. The files do not change while the tests run.
        self.enterContext(mock.patch("linecache.checkcache"))
        self.text = KOREAN  # what the asked models answer
        self.asked: list[Call] = []  # all but the translator's calls
        self.sources: list[str] = []  # what the translator was given
        self.translate: Callable[[Call], Awaitable[None]] = self.translate_well
        self.answer: Callable[[Call], Awaitable[None]] = self.answer_text
        self.upstream.answer = self._reply

    async def _reply(self, call: Call) -> None:
        messages = call.body.get("messages")
        if (
            messages
            and isinstance(messages[0], dict)
            and str(messages[0].get("content")).startswith(tuple(SYSTEM_PROMPTS.values()))
        ):
            self.sources.append(messages[1]["content"])
            await self.translate(call)
        else:
            self.asked.append(call)
            await self.answer(call)

    async def translate_well(self, call: Call) -> None:
        await call.reply(200, completion(translated(call.body)))

    async def translate_badly(self, call: Call) -> None:
        await call.reply(500, {"error": "비밀"})

    async def translate_never(self, call: Call) -> None:
        await call.closed.wait()

    async def answer_text(self, call: Call) -> None:
        if call.body.get("stream"):
            await call.text(*(self.text[start : start + 30] for start in range(0, len(self.text), 30)))
        else:
            await call.reply(200, completion(self.text))

    async def converse(self, *turns: tuple[str, str], messages: list[dict[str, Any]] | None = None) -> None:
        """Ask one (model, question) after the other, each with the whole conversation so far."""
        messages = [] if messages is None else messages
        for model, question in turns:
            messages.append({"role": "user", "content": question})
            await self.post({"model": model, "messages": messages, "stream": False})
            messages.append({"role": "assistant", "content": KOREAN})
