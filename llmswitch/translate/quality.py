"""`llm translate --check`: twenty fixed Korean sentences, translated for real and checked by rules.

The rules find lost negations, scopes, numbers, paths, names and quotations. Whether a sentence reads well is for the
user to judge, so every finding also shows the English and its way back to Korean.
"""

from __future__ import annotations

import asyncio
import time
from collections.abc import Callable, Mapping

from llmswitch.config import Config, ModelSpec
from llmswitch.contracts import Finding
from llmswitch.network import open_client
from llmswitch.translate.common import Direction, TranslateResult
from llmswitch.translate.defaults import DEFAULT_TRANSLATION
from llmswitch.translate.sentences import SENTENCES, Sentence
from llmswitch.translate.translator import Translator

SECONDS = 120.0  # for all sentences together, once in each direction

_REASONS = {
    "timeout": "번역 모델이 시간 안에 답하지 않았습니다",
    "connect": "번역 모델이 있는 서버에 연결하지 못했습니다",
    "circuit-open": "번역이 연달아 실패해 잠시 멈췄습니다",
    "empty": "번역 모델이 빈 답을 보냈습니다",
    "truncated": "번역이 중간에 잘렸습니다",
    "placeholder": "코드나 경로를 대신하는 표시가 번역에서 사라졌습니다",
    "language": "번역 결과가 요청한 언어가 아닙니다",
    "length": "번역 결과가 원문보다 지나치게 짧습니다",
    "facts": "숫자나 코드에 쓰는 이름이 번역에서 빠졌습니다",
    "polarity": '"하지 마세요"나 "만" 같은 부정·범위 표현이 번역에서 빠졌습니다',
}
_UNREACHABLE = ("timeout", "connect", "circuit-open")


def run(
    cfg: Config,
    *,
    env: Mapping[str, str] | None = None,
    stored: Callable[[str], str] | None = None,
    seconds: float = SECONDS,
) -> list[Finding]:
    """One finding per sentence, or a single one when the translator cannot be used at all."""
    translator = cfg.models[cfg.translation.translator]
    reader = _reader(cfg)
    texts = [sentence.text for sentence in SENTENCES]
    english = asyncio.run(_translate(translator, texts, "ko-en", seconds, translator.api_key(env, stored)))
    reasons = {result.reason for result in english.values()}
    if all(_unreachable(reason) for reason in reasons):
        detail = "%s(%s): %s" % (translator.name, translator.model_id, reason_text(english[texts[0]].reason))
        fix = "이 명령으로 무엇이 문제인지 확인하고 안내대로 고치세요:\n  llm check"
        return [Finding("실패", "영어 변환 품질", detail, fix)]
    done = [result.text for result in english.values() if result.ok]
    korean = asyncio.run(_translate(reader, done, "en-ko", seconds, reader.api_key(env, stored)))
    return [
        _finding(number, sentence, english[sentence.text], korean, reader.name, cfg)
        for number, sentence in enumerate(SENTENCES, 1)
    ]


def both_ways(
    cfg: Config,
    text: str,
    *,
    env: Mapping[str, str] | None = None,
    stored: Callable[[str], str] | None = None,
    seconds: float = SECONDS,
) -> tuple[TranslateResult, TranslateResult, str]:
    """One text in English, that in Korean again, and the name of the model that wrote the Korean."""
    translator, reader = cfg.models[cfg.translation.translator], _reader(cfg)
    english = asyncio.run(_translate(translator, [text], "ko-en", seconds, translator.api_key(env, stored)))[text]
    if not english.ok:
        return english, english, reader.name
    korean = asyncio.run(_translate(reader, [english.text], "en-ko", seconds, reader.api_key(env, stored)))
    return english, korean[english.text], reader.name


def _reader(cfg: Config) -> ModelSpec:
    """Who turns the English back into Korean: a model that gets English questions, so that its view counts."""
    translator = cfg.models[cfg.translation.translator]
    return next((spec for spec in cfg.models.values() if spec.translate), translator)


def lost(sentence: Sentence, english: str) -> list[str]:
    """In Korean what the translation lost or turned around."""
    return [rule.meaning for rule in sentence.rules if not rule.holds(english)]


def reason_text(reason: str) -> str:
    """A ``TranslateResult.reason`` in Korean."""
    if reason.startswith("http-"):
        return "번역 모델이 오류 %s번을 돌려주었습니다" % reason.removeprefix("http-")
    return _REASONS.get(reason, "번역에 실패했습니다")


def advice(cfg: Config) -> str:
    """What to do about a model that translates badly."""
    current = cfg.translation.translator
    steps = []
    others = [name for name, spec in cfg.models.items() if name != current and not spec.translate]
    if others:
        steps.append(
            "번역을 다른 모델에 맡기려면 %s의 [translation] 묶음에서 이 줄을 바꾸고 저장하세요:\n"
            '  translator = "%s"' % (cfg.path.name, others[0])
        )
    reading = [name for name, spec in cfg.models.items() if spec.translate]
    if reading:
        steps.append(
            "또는 이 명령으로 변환을 끄고 한국어를 그대로 보내세요:\n%s"
            % "\n".join("  llm translation %s off" % name for name in reading)
        )
    return "\n".join(steps) or "지금은 변환을 쓰는 모델이 없어 그대로 두어도 됩니다."


def _unreachable(reason: str) -> bool:
    return reason in _UNREACHABLE or reason.startswith("http-")


async def _translate(
    spec: ModelSpec, texts: list[str], direction: Direction, seconds: float, key: str
) -> dict[str, TranslateResult]:
    async with open_client(spec.provider) as client:
        translator = Translator(spec, DEFAULT_TRANSLATION, client, key)
        return await translator.translate_many(texts, direction, time.monotonic() + seconds)


def _finding(
    number: int,
    sentence: Sentence,
    english: TranslateResult,
    korean: dict[str, TranslateResult],
    reader: str,
    cfg: Config,
) -> Finding:
    title = "%d. %s" % (number, sentence.text)
    if not english.ok:
        detail = "%s. 실제로 쓸 때는 이런 문장이 한국어 그대로 전달됩니다." % reason_text(english.reason)
        return Finding("확인 못 함" if _unreachable(english.reason) else "실패", title, detail, advice(cfg))
    back = korean[english.text]
    again = back.text if back.ok else "한국어로 되돌리지 못했습니다 (%s)" % reason_text(back.reason)
    detail = "영어: %s\n다시 한국어(%s): %s" % (english.text, reader, again)
    missing = lost(sentence, english.text)
    if not missing:
        return Finding("정상", title, detail)
    return Finding("실패", title, "번역에서 빠지거나 바뀐 것: %s\n%s" % (", ".join(missing), detail), advice(cfg))
