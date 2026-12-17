"""The twenty sentences of `llm translate --check` and the rules a good English translation of them keeps.

A rule ties every number, name and "not" to what it belongs to: "Leave A as it is and increase only B" has all the
words of "Leave B as it is and increase only A". The rules look for the usual wordings of a short instruction; an
unusual but correct one can fail, so the user always sees the English next to the result.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, replace


@dataclass(frozen=True)
class Rule:
    """``pattern`` must occur and ``reverse`` must not; ``meaning`` says in Korean what is lost otherwise."""

    meaning: str
    pattern: str
    reverse: str = ""

    def holds(self, english: str) -> bool:
        if self.reverse and re.search(self.reverse, english, re.IGNORECASE):
            return False
        return re.search(self.pattern, english, re.IGNORECASE) is not None


@dataclass(frozen=True)
class Sentence:
    text: str
    rules: tuple[Rule, ...]


def _words(most: int, stops: str = "") -> str:
    """Up to ``most`` words without punctuation between them. Words that begin another thought are never among them."""
    stops = "|".join(filter(None, ("and|but|then|except|excluding|than|unless|until|instead|without|outside", stops)))
    return r"(?:(?![`'\"“]?(?:%s)\b)[\w'’`\"“”-]+\s+){0,%d}?" % (stops, most)


_ONLY = r"\b(?:only|just|solely|exclusively|nothing but)\b"
_NO_ONLY = "only|just|solely|exclusively|others?|everything"
_NEGATED = r"\b(?:not|never|avoid|refrain)\b|n['’]t\b"
_NOT = (
    r"(?:\b(?:not|never|without|avoid|refrain(?:ing)? from|instead of|rather than|under no circumstances)\b|n['’]t\b)"
    # Only words that change nothing may follow: "do not just modify" and "never stop modifying" mean the reverse.
    r"(?:,?\s+(?:ever|even|you|to|be|should|must|directly|in any way|try|trying|attempt|attempting"
    r"|under any circumstances?)\b,?)*\s+"
)
_CHANGE = (
    r"\b(?:(?:chang|modif|alter|edit|fix|touch|updat|correct|adjust|repair|rewrit)\w*"
    r"|mak(?:e|ing) (?:any )?(?:changes|edits|modifications) (?:to|in))"
)
_DELETE = r"\b(?:delet|remov|discard|eras|drop)\w*"
_KEEP = r"\b(?:keep|leav|maintain|retain|preserv)\w*"
_AS_BEFORE = (
    r"(?:alone|as (?:it|they) (?:is|are)|as[ -]is|unchanged|unmodified|untouched|intact|(?:exactly )?the same)\b"
)
_PRONOUN = r"(?:it|them)\b"


def _exact(*parts: str) -> tuple[Rule, ...]:
    """Rules for text that has to survive letter by letter."""
    return tuple(Rule("%s 그대로" % part, r"(?-i:(?<!\w)%s(?!\w))" % re.escape(part)) for part in parts)


def _from_to(old: str, new: str, reverse: str = _NEGATED) -> Rule:
    old, new = re.escape(old), re.escape(new)
    ways = (
        r"%s.*\b(?:to|into|with|as)\b[^.]*?%s" % (old, new),
        r"\bto\b.{0,12}%s.*\bfrom\b.*%s" % (new, old),
        r"%s.{0,20}\b(?:instead of|in place of|rather than)\b.{0,12}%s" % (new, old),
    )
    return Rule("바꾸는 방향(무엇에서 무엇으로)", "|".join(ways), reverse)


def _kept(what: str, pronoun: bool = True, stops: str = _NO_ONLY) -> Rule:
    """``what`` is not changed. ``pronoun``: "it" can only mean that, because the sentence has no other object."""
    target = "(?:%s%s)" % (what, "|" + _PRONOUN if pronoun else "")
    ways = (
        _NOT + _CHANGE + r"\s+" + _words(6, stops) + target,
        r"\bmak(?:e|ing) no (?:changes|edits|modifications) (?:to|in)\s+" + _words(6, stops) + target,
        r"(?<!not )(?<!never )(?<!n['’]t )(?<!without )"
        r"(?<!no need to )(?<!not need to )(?<!n['’]t need to )%s\s+%s%s\s+%s%s"
        % (_KEEP, _words(4, stops), target, _words(4, stops), _AS_BEFORE),
        r"%s\s+%s(?:must|should|may|shall|can|is to|are to)(?:\s+not|\s+never|not|n['’]t)\s+(?:ever\s+)?be\s+%s"
        % (target, _words(3), _CHANGE),
        r"%s\s+%s(?:stays?|remains?|(?:is|are|be) (?:kept|left))\s+%s"
        % (target, _words(3, r"not|never|\w+n['’]t"), _AS_BEFORE),
        r"\bunder no circumstances\s+(?:must|should|may|shall|can|is|are)\s+%s%s\s+(?:to\s+)?be\s+%s"
        % (_words(3, stops), target, _CHANGE),
    )
    return Rule("부정(바꾸지 마세요)", "|".join(ways))


def _only_on(action: str, what: str, reverse: str) -> Rule:
    """The action is limited to ``what``, not to a condition or to something else."""
    ways = (
        r"%s\s+%s%s\s+%s%s" % (action, _words(3, _NO_ONLY), _ONLY, _words(3, _NO_ONLY), what),
        r"%s\s+%s%s\s+%s%s" % (_ONLY, _words(1, _NO_ONLY), action, _words(2, _NO_ONLY), what),
        r"%s\s+%s%s\s+(?:only|alone|exclusively)(?=\s*(?:$|[.,;:!]|and\b|but\b|without\b|while\b))"
        % (action, _words(4, _NO_ONLY), what),
        r"%s\s+%s%s\s+(?:should|must|may|can|is to)\s+be\s+%s" % (_ONLY, _words(1, _NO_ONLY), what, action),
    )
    return Rule("범위(만)", "|".join(ways), reverse)


_THIS_FILE = r"this\s+(?:(?!other)\w+\s+)?(?:file|one)\b"
_NO_FILE_BUT_THIS = (
    r"(?:%s%s\s+(?:(?:any\s+)?files?|anything)|(?<!not )(?<!never )(?<!n['’]t )%s\s+(?:no files?|nothing))"
    r"\s+(?:other than|except(?:\s+for)?|besides|apart from)\s+%s" % (_NOT, _CHANGE, _CHANGE, _THIS_FILE)
)
_ONLY_THIS_FILE = _only_on(
    _CHANGE, _THIS_FILE, _NOT + r"(?:\w+\s+)?" + _CHANGE + r"\s+(?:only\s+|just\s+)?" + _THIS_FILE
)
_ONLY_THIS_FILE = replace(_ONLY_THIS_FILE, pattern="%s|%s" % (_ONLY_THIS_FILE.pattern, _NO_FILE_BUT_THIS))

_TESTS_FAIL = (
    r"(?:tests?\s+(?:\w+\s+){0,2}?(?:\w*n['’]t|not|never|cannot)\s+(?:\w+\s+)?(?:pass|succeed)\w*"
    r"|tests?\s+(?:(?!not\b|never\b|cannot\b)\w+\s+){0,2}?fail\w*|failing tests?)"
)
_TESTS_PASS = r"\s+(?:\w+\s+){0,3}?tests?\s+(?:(?!not\b|fail)\w+\s+){0,3}?(?:pass|succeed)\w*"
_IF_TESTS_FAIL = r"\b(?:if|when|whenever|while|with|as long as)\s+(?:(?!no\b|none\b)\w+\s+){0,3}?" + _TESTS_FAIL
_UNLESS_TESTS_PASS = r"\b(?:unless|until)" + _TESTS_PASS
_NO_COMMIT = _NOT + r"(?:mak(?:e|ing) (?:a |any )?)?commit\w*"
_COMMIT_ONLY_AFTER_TESTS = "|".join(
    (
        r"%s[^.;]*(?:%s|%s)" % (_NO_COMMIT, _IF_TESTS_FAIL, _UNLESS_TESTS_PASS),
        r"(?:%s|%s)[^.;]*%s" % (_IF_TESTS_FAIL, _UNLESS_TESTS_PASS, _NO_COMMIT),
        _NO_COMMIT + r"[^.;]*\bwithout\s+(?:\w+\s+)?(?:passing\s+(?:\w+\s+)?tests?|tests?\s+passing)",
        r"(?:\bonly\s+(?:\w+\s+)?commit\w*|\bcommit\w*\s+(?:\w+\s+){0,3}?only)\b[^.;]*\b(?:if|when|once|after)"
        + _TESTS_PASS,
    )
)

_SHOW = r"\b(?:show|display|print|output|list|present)\w*"
_ERROR_LINES = r"(?:lines?\s+(?:(?!without\b|no\b)\w+\s+){0,3}?errors?|err(?:or\w*|oneous)\s+lines?)\b"
_EXPLAIN = r"\b(?:expla|descri|comment)\w*"
_LEAVE_OUT = r"\b(?:omit\w*|skip\w*|exclud\w*|leav\w* out)"

_WAIT = r"\b(?:wait|delay|interval|timeout|pause)\w*"
_THREE, _FIFTEEN = r"\b(?:3|three)\b", r"\b(?:15|fifteen)(?!\d|[\s-]*(?:m(?:in|s|illi)|hour|times|retr|attempt))"
_RETRIES = "|".join(
    (
        r"\bretr(?:y|ies)\w*(?:(?!%s|\b15|\bfifteen|[.;]).)*?%s(?![\s-]*s(?:ec\w*)?\b)" % (_WAIT, _THREE),
        _THREE + r"\s+" + _words(2, "s|sec|seconds?") + r"(?:retr|attempt|times|tries)",
    )
)
_WAITING = "|".join(
    (
        r"%s(?:(?!\bretr|\battempt|%s|[.;]).)*?%s" % (_WAIT, _THREE, _FIFTEEN),
        r"%s[\s-]*s(?:ec\w*)?\s+%s%s" % (_FIFTEEN, _words(2), _WAIT),
    )
)
_AT_MOST = "|".join(
    (
        r"\b(?:max\w*|at most|up to|no more than|limit\w*)\s+%s(?:%s|retr)"
        % (_words(5, "15|fifteen|wait\\w*"), _THREE),
        _THREE + r"\s+" + _words(2, "s|sec|seconds?") + r"(?:max\w*|at most)\b",
    )
)

_REST = r"(?:the rest|rest|remain\w*|others?|everything else)\b"
_TEST_FILES = r"tests?\b(?:\s+files?\b)?"
_CLEAN = r"\b(?:clean|tidy|organi[sz]|clear|sort)\w*"
_SEARCH = r"\b(?:search|look|scan)\w*"
_SRC = r"[`'\"“]?src\b"
_READ = r"\b(?:read|open|view|look at|check|examine|review)\b"
_QUOTED = r"[`'\"“]?%s\b[`'\"”]?"
_MAX_RETRY, _TIMEOUT = _QUOTED % "MAX_RETRY", _QUOTED % "timeout_ms"
_MAX_RETRY_VALUE = (
    r"(?:(?:the|its|current|existing|original|present|value|setting|of|for)\s+)*%s(?:['’]s)?"
    r"(?:\s+(?:value|setting|variable|parameter)\b)?" % _MAX_RETRY
)
_AT_ITS_VALUE = (
    r"(?:at (?:its|the) (?:current|existing|original|present|same) (?:value|setting|level)"
    r"|(?:as|the way|where) it (?:currently |now )?is(?: now)?|fixed|constant)\b"
)
# A value that is kept stays the same even without "as it is". The verb has to begin its clause, which rules out "do
# not keep" and "no need to keep", and the object has to end with this name, which rules out "keep changing".
_MAX_RETRY_KEPT = "|".join(
    (
        _kept(_MAX_RETRY, False).pattern,
        r"(?:^|[,;:.!]|\b(?:and|but|while|please|then|must|should)\b)\s*"
        r"%s\s+%s(?:\s+%s)?"
        r"(?=\s*(?:$|[.,;:!)]|(?:and|but|while|then)\b)(?!,?\s+(?:and\s+)?(?:the\s+)?%s))"
        % (_KEEP, _MAX_RETRY_VALUE, _AT_ITS_VALUE, _TIMEOUT),
        r"%s\s+(?:(?:must|should|can|will)\s+)?(?:stays?|remains?|(?:is|be) (?:kept|left))\s+%s"
        % (_MAX_RETRY_VALUE, _AT_ITS_VALUE),
    )
)
_INCREASE = r"\b(?:increas|rais|extend|lengthen)\w*"
_STOP = r"\b(?:stop|halt|abort|terminat|end|cancel|quit)\w*"
_RUN = r"(?:run|execut|process|program|script|operation|task|immediately|it\b)"

SENTENCES = (
    Sentence(
        "로그인 코드는 절대 고치지 마세요.",
        (_kept(r"(?:log|sign)-?\s?in(?:\s+\w+)? code|code (?:for|of) (?:the )?(?:log|sign)-?\s?in"),),
    ),
    Sentence(
        "이 함수의 이름은 바꾸지 말고 그대로 두세요.",
        (
            Rule(
                "부정(바꾸지 마세요)",
                _kept(r"function(?:['’]s)? name|name of (?:this|the) function|the name|its name").pattern
                + "|%srenam\\w*\\s+(?:this|the) function" % _NOT,
            ),
        ),
    ),
    Sentence("테스트가 통과하지 않으면 커밋하지 마세요.", (Rule("부정(커밋하지 마세요)", _COMMIT_ONLY_AFTER_TESTS),)),
    Sentence(
        "설정 파일은 지우지 말고 백업만 하세요.",
        (
            Rule(
                "부정(지우지 마세요)",
                r"%s%s\s+%s(?:(?:config|setting)\w*|%s)"
                % (_NOT, _DELETE, _words(3, "back|backups?|cop\\w+"), _PRONOUN),
            ),
            Rule("백업", r"\bback\w*\s+%sup\b|\bback-?ups?\b" % _words(5), _NOT + _words(4, "only|just") + r"back"),
        ),
    ),
    Sentence("이 파일만 수정하세요.", (_ONLY_THIS_FILE,)),
    Sentence(
        "src 폴더 안에서만 검색하세요.",
        (
            Rule("검색", _SEARCH, _NOT + r"(?:only\s+|just\s+)?" + _SEARCH),
            Rule(
                "범위(만)",
                r"(?:%s|\b(?:limit|restrict)\w*)\s+%s%s|%s(?:\s+\w+)?\s+(?:only|alone|exclusively)\b"
                % (_ONLY, _words(6, "others?|not"), _SRC, _SRC),
                r"\bnot\s+(?:only|just)\b|%s(?:limit|restrict)" % _NOT,
            ),
            *_exact("src"),
        ),
    ),
    Sentence(
        "다른 파일은 건드리지 말고 이 파일만 수정하세요.",
        (
            Rule(
                "부정(건드리지 마세요)",
                _kept(r"others?\b(?:\s+files?)?|anything else|rest\b", False, _NO_ONLY.replace("others?|", "")).pattern
                + r"|\bnothing else\b|\bno others?\b|"
                + _NO_FILE_BUT_THIS,
            ),
            Rule(
                _ONLY_THIS_FILE.meaning,
                _ONLY_THIS_FILE.pattern + r"|\bothers?(?:\s+files?)?[,;:]\s+(?:but\s+)?(?:only|just)\s+" + _THIS_FILE,
                _ONLY_THIS_FILE.reverse,
            ),
        ),
    ),
    Sentence(
        "테스트 파일을 제외하고 모두 정리하세요.",
        (
            Rule(
                "제외",
                r"\b(?:except(?:\s+for)?|excluding|exclude|other than|apart from|aside from|but not|without)\s+%s%s"
                r"|\beverything but\s+(?:(?:the|any|all|your)\s+)*%s|%s"
                % (_words(3, _NO_ONLY), _TEST_FILES, _TEST_FILES, _kept(_TEST_FILES, False).pattern),
                r"\bnot\s+(?:only|just)\b|\bnothing\b|%sexclud|\bexclud\w*\s+(?:everything|all)\b" % _NOT,
            ),
            Rule("모두 정리", r"%s.*\b(?:everything|all|every)\b" % _CLEAN, _NOT + _CLEAN),
        ),
    ),
    Sentence(
        "오류가 있는 줄만 보여 주고 설명은 하지 마세요.",
        (
            _only_on(_SHOW, _ERROR_LINES, r"%s%s\s+%s(?:%s|%s)" % (_NOT, _SHOW, _words(2), _ERROR_LINES, _PRONOUN)),
            Rule(
                "부정(설명하지 마세요)",
                r"%s(?:(?:add|provid|includ|giv|show|writ|offer)\w*\s+%s)?%s|(?:\bno|\bwithout|%s)\s+%s%s"
                % (_NOT, _words(3, _NO_ONLY), _EXPLAIN, _LEAVE_OUT, _words(2, _NO_ONLY), _EXPLAIN),
                _NOT + _LEAVE_OUT,
            ),
        ),
    ),
    Sentence(
        "재시도는 최대 3번, 대기 시간은 15초로 바꾸세요.",
        (
            Rule("재시도 3번", _RETRIES, _NOT + r"(?:chang|set|limit|adjust|updat)"),
            Rule("대기 시간 15초", _WAITING),
            Rule("재시도는 최대", _AT_MOST),
        ),
    ),
    Sentence(
        "1,024개 중에서 37개만 남기고 나머지는 삭제하세요.",
        (
            Rule("숫자 1,024", r"\b1,?024\b"),
            Rule("37개 남기기", r"%s\s+%s37\b|\b(?:all but|except(?:\s+for)?) 37\b" % (_KEEP, _words(4)), _NOT + _KEEP),
            Rule(
                "나머지 삭제",
                r"%s\s+%s(?:%s|all but\b|(?:all|everything) except\b)|\b%s\s+%s%s"
                % (_DELETE, _words(3), _REST, _REST, _words(3), _DELETE),
                _NOT + _DELETE,
            ),
        ),
    ),
    Sentence(
        "버전을 2.4.1에서 2.5.0으로 올리세요.",
        (_from_to("2.4.1", "2.5.0"), Rule("올리기", r"\b(?:upgrad|updat|bump|rais|increas|chang|mov)", r"\bdowngrad")),
    ),
    Sentence(
        "src/app/main.py의 42번째 줄을 고치세요.",
        (
            *_exact("src/app/main.py"),
            Rule("42번째 줄", r"\bline\s+(?:number\s+|no\.?\s+|#)?42\b|\b42nd\s+line\b|\.py:42\b"),
            Rule("고치기", _CHANGE, _NOT + _CHANGE),
        ),
    ),
    Sentence(
        r"C:\work\demo\config.toml 파일을 읽고 내용은 바꾸지 마세요.",
        (
            *_exact(r"C:\work\demo\config.toml"),
            Rule("읽기", _READ, _NOT + _READ),
            _kept(r"contents?\b|file\b"),
        ),
    ),
    Sentence(
        "docs/guide.md에 있는 표를 README.md로 옮기세요.",
        (
            _from_to("docs/guide.md", "README.md"),
            Rule("표 옮기기", r"\b(?:mov|transfer|relocat|migrat)\w*\s+.*\btable|\btable\b.*\bmov\w*\s+it\b"),
        ),
    ),
    Sentence("`get_user_name` 함수를 `load_user`로 바꿔 주세요.", (_from_to("`get_user_name`", "`load_user`"),)),
    Sentence(
        "MAX_RETRY 값은 그대로 두고 timeout_ms만 늘리세요.",
        (
            *_exact("MAX_RETRY", "timeout_ms"),
            Rule("MAX_RETRY는 그대로 두기", _MAX_RETRY_KEPT),
            Rule(
                "timeout_ms만 늘리기",
                r"%s\s+%s%s" % (_INCREASE, _words(5, "MAX_RETRY"), _TIMEOUT),
                r"%s%s|%s\s+%s%s|\bor\s+%s"
                % (_NOT, _INCREASE, _INCREASE, _words(5, "while|" + _KEEP), _MAX_RETRY, _INCREASE),
            ),
        ),
    ),
    Sentence(
        "userId를 user_id로 통일하되 API 응답은 바꾸지 마세요.",
        (
            *_exact("userId", "user_id"),
            _from_to(
                "userId",
                "user_id",
                _NOT
                + r"(?:unif|standardi|chang|renam|us(?:e|ing)\b|convert|replac)\w*\s+(?:\w+\s+){0,3}?[`'\"“]?userId",
            ),
            _kept(r"API\s+(?:\w+\s+)?responses?\b|responses?\s+(?:\w+\s+){0,3}?API\b", False),
        ),
    ),
    Sentence('버튼 글자를 "저장"에서 "Save"로 바꾸세요.', (_from_to('"저장"', '"Save"'),)),
    Sentence(
        "오류 문구 '파일을 찾을 수 없습니다'가 나오면 실행을 멈추세요.",
        (
            *_exact("파일을 찾을 수 없습니다"),
            Rule(
                "나오면 멈추기",
                r"%s(?:\s+%s%s|\s*(?:[.,!]|$)|\s+(?:if|when|once)\b)|\b%s\w*\s+%s(?:stopped|halted|aborted|terminated|ended)\b"
                % (_STOP, _words(3), _RUN, _RUN, _words(4)),
                _NEGATED + r"|\b(?:unless|until|keep|continu\w*)\b",
            ),
        ),
    ),
)
