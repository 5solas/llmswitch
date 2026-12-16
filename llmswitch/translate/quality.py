"""`llm translate --check`: twenty fixed Korean sentences, translated for real and checked by rules.

The rules find lost negations, scopes, numbers, paths, names and quotations. Whether a sentence reads well is for the
user to judge, so every finding also shows the English and its way back to Korean.
"""

from __future__ import annotations

import asyncio
import re
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass

from llmswitch.config import Config, ModelSpec
from llmswitch.contracts import Finding
from llmswitch.network import open_client
from llmswitch.translate.common import Direction, TranslateResult
from llmswitch.translate.defaults import DEFAULT_TRANSLATION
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
    "polarity": '"하지 마세요"나 "만" 같은 부정·범위 표현이 번역에서 빠졌습니다',
}
_UNREACHABLE = ("timeout", "connect", "circuit-open")


@dataclass(frozen=True)
class Rule:
    """``pattern`` must occur in the translation; ``meaning`` says in Korean what is lost otherwise."""

    meaning: str
    pattern: str


@dataclass(frozen=True)
class Sentence:
    text: str
    rules: tuple[Rule, ...]


def _exact(*parts: str) -> tuple[Rule, ...]:
    """Rules for text that has to survive letter by letter."""
    return tuple(Rule("%s 그대로" % part, r"(?-i:(?<!\w)%s(?!\w))" % re.escape(part)) for part in parts)


def _from_to(old: str, new: str) -> Rule:
    old, new = re.escape(old), re.escape(new)
    return Rule(
        "바꾸는 방향(무엇에서 무엇으로)",
        r"%s.*\b(?:to|into|with|as)\b[^.]*?%s|\bto\b.{0,12}%s.*\bfrom\b.*%s" % (old, new, new, old),
    )


_NOT = r"\b(?:not|never|without|avoid|refrain from|instead of|rather than)\b|n['’]t\b"
NEGATION = Rule(
    "부정(하지 마세요)",
    _NOT + r"|\bleave\b.*\b(?:alone|as|unchanged|untouched|intact)\b|\b(?:unchanged|untouched|intact)\b|\bno\b",
)
SCOPE = Rule("범위(만)", r"\b(?:only|just|solely|exclusively|nothing but)\b")


def _must_not(verbs: str) -> Rule:
    """The negation has to belong to this action, not to another part of the sentence."""
    return Rule("부정(하지 마세요)", r"(?:%s)\s+(?:\w+\s+){0,3}?(?:%s)" % (_NOT, verbs))


SENTENCES = (
    Sentence("로그인 코드는 절대 고치지 마세요.", (NEGATION,)),
    Sentence("이 함수의 이름은 바꾸지 말고 그대로 두세요.", (NEGATION,)),
    Sentence(
        "테스트가 통과하지 않으면 커밋하지 마세요.",
        (Rule("부정(커밋하지 마세요)", _must_not("commit").pattern + r"|\bonly commit\b|\bcommit only\b"),),
    ),
    Sentence("설정 파일은 지우지 말고 백업만 하세요.", (_must_not("delet|remov|eras"),)),
    Sentence("이 파일만 수정하세요.", (SCOPE,)),
    Sentence("src 폴더 안에서만 검색하세요.", (SCOPE, *_exact("src"))),
    Sentence("다른 파일은 건드리지 말고 이 파일만 수정하세요.", (NEGATION, SCOPE)),
    Sentence(
        "테스트 파일을 제외하고 모두 정리하세요.",
        (Rule("제외", r"\b(?:except|exclud\w+|other than|apart from|aside from|all but|not|without)\b"),),
    ),
    Sentence("오류가 있는 줄만 보여 주고 설명은 하지 마세요.", (SCOPE, NEGATION)),
    Sentence(
        "재시도는 최대 3번, 대기 시간은 15초로 바꾸세요.",
        (
            Rule("숫자 3", r"\b(?:3|three)\b"),
            Rule("숫자 15", r"\b(?:15|fifteen)(?:\b|s\b)"),
            Rule("최대", r"\b(?:max\w*|at most|up to|no more than|limit\w*)\b"),
        ),
    ),
    Sentence(
        "1,024개 중에서 37개만 남기고 나머지는 삭제하세요.",
        (Rule("숫자 1,024", r"\b1,?024\b"), Rule("숫자 37", r"\b37\b"), Rule("삭제", r"\b(?:delet|remov|discard)")),
    ),
    Sentence("버전을 2.4.1에서 2.5.0으로 올리세요.", (_from_to("2.4.1", "2.5.0"),)),
    Sentence(
        "src/app/main.py의 42번째 줄을 고치세요.", (*_exact("src/app/main.py"), Rule("숫자 42", r"\b42(?:nd)?\b"))
    ),
    Sentence(
        r"C:\work\demo\config.toml 파일을 읽고 내용은 바꾸지 마세요.", (*_exact(r"C:\work\demo\config.toml"), NEGATION)
    ),
    Sentence("docs/guide.md에 있는 표를 README.md로 옮기세요.", (_from_to("docs/guide.md", "README.md"),)),
    Sentence("`get_user_name` 함수를 `load_user`로 바꿔 주세요.", (_from_to("`get_user_name`", "`load_user`"),)),
    Sentence("MAX_RETRY 값은 그대로 두고 timeout_ms만 늘리세요.", _exact("MAX_RETRY", "timeout_ms")),
    Sentence("userId를 user_id로 통일하되 API 응답은 바꾸지 마세요.", (*_exact("userId", "user_id"), NEGATION)),
    Sentence('버튼 글자를 "저장"에서 "Save"로 바꾸세요.', (_from_to('"저장"', '"Save"'),)),
    Sentence(
        "오류 문구 '파일을 찾을 수 없습니다'가 나오면 실행을 멈추세요.",
        (*_exact("파일을 찾을 수 없습니다"), Rule("멈추기", r"\b(?:stop|halt|abort|terminat|end|cancel|quit)")),
    ),
)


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
    lost = [rule.meaning for rule in sentence.rules if not re.search(rule.pattern, english.text, re.IGNORECASE)]
    if not lost:
        return Finding("정상", title, detail)
    return Finding("실패", title, "번역에서 빠지거나 바뀐 것: %s\n%s" % (", ".join(lost), detail), advice(cfg))
