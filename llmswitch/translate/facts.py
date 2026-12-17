"""Finds numbers and code names of a Korean question that its English translation has lost.

The check must not refuse correct translations: numbers may be written in other ways ("3번" -> "three times"), and
plain English words inside the question may change their form. What cannot be told apart from a correct wording passes.
"""

from __future__ import annotations

import re

_PLACEHOLDER_RE = re.compile(r"⟦\d+⟧")
# Python's \w and \b also know Korean letters, which follow a name without a space: "retry_count는".
_START, _END = r"(?<![A-Za-z0-9_])", r"(?![A-Za-z0-9_])"
_WORD = r"[A-Za-z_][A-Za-z0-9_]*"

_OPTION = r"(?<![\w-])--?[A-Za-z][A-Za-z0-9_]*(?:-[A-Za-z0-9_]+)*"
_ADDRESS = r"(?:(?<![A-Za-z0-9._+-])[A-Za-z0-9._+-]{1,64})?@[A-Za-z0-9_-]+(?:[./][A-Za-z0-9_-]+)*"
_CHAIN = _START + _WORD + r"(?:(?:\.|::)" + _WORD + r")+"
_CALL = _START + _WORD + r"(?=\(\))"
_SYMBOL = _START + r"[A-Za-z](?:\+\+|\#)"  # C++, C#
_NAME = _START + _WORD + r"(?:(?<=\d)(?:\.\d+)+)?"  # "python3.14"
_TOKEN_RE = re.compile(
    r"(?P<option>%s)|(?P<address>%s)|(?P<chain>%s)|(?P<call>%s)|(?P<symbol>%s)|(?P<name>%s)"
    % (_OPTION, _ADDRESS, _CHAIN, _CALL, _SYMBOL, _NAME)
)
_INITIALS_RE = re.compile(r"(?:[A-Za-z]\.)+[A-Za-z]")  # "e.g", "p.m"
_HUMP_RE = re.compile(r"[a-z][A-Z]|[A-Z]{2}[a-z]{2}")  # userId, HTTPServer, but not APIs
_VERSION_RE = re.compile(r"[vV]\d+(?:\.\d+)*")
# A dash that starts a line and goes on with a word or a number and Korean text, as in "-DB 연결 확인".
# Not an option ("-rf 옵션", "-rf를") and not a negative number ("-1을"). A word may be followed directly by Korean
# text only if it is no short lowercase word that could be an option: it holds a capital or a dot, or has 4 letters.
_PARTICLE = "으?로|[을를은는과와에이의인]|보다|부터|까지"
_AFTER_NUMBER = "이상|이하|미만|초과|도|대신|또는|이면|보다"  # what follows a negative number after a space
_BULLET_RE = re.compile(
    r"^([ \t]*)-(?=(?:(?P<direct>(?=[A-Za-z0-9_]*[A-Z]|[A-Za-z0-9_]{4}|[A-Za-z0-9_]*\.))?"
    r"(?P<word>[A-Za-z_][A-Za-z0-9_]+|[A-Za-z](?:\+\+|\#))(?:[.,/+:()#-][A-Za-z0-9_.,/+:()#-]*)?"
    r"(?:(?:[ \t]+[A-Za-z0-9_.,/+:()#-]+){0,3}[ \t]+(?!옵션|플래그|스위치)[가-힣]|(?(direct)(?!옵션|플래그|스위치)[가-힣]|(?!)))"
    r"|\d[\d,.]*+(?:[ \t]+(?!%s)|(?!%s|도))[가-힣]))" % (_AFTER_NUMBER, _PARTICLE),
    re.MULTILINE,
)
_LOOSE_RE = re.compile(r"[\s\-_]+")
# What people write out in English.
_LONG_FORMS = {
    "DB": "database",
    "DBS": "database",
    "PR": "pull request",
    "MR": "merge request",
    "UI": "interface",
    "OS": "operating system",
    "PC": "computer",
    "ID": "identifier",
    "OK": "okay|fine|good|all right|approv",
    "FE": "front-?end",
    "BE": "back-?end",
    "QA": "quality",
    "AI": "artificial",
    "IT": "information technology",
    "AM": r"a\.m",
    "PM": r"p\.m",
    "VS": "versus",
    "TODO": "to-?do",
    "ASAP": "as soon as possible",
}

_OPERAND = r"[A-Za-z0-9_](?:[A-Za-z0-9_.]*[A-Za-z0-9_])?"
_OPERATOR_RE = re.compile(
    r"(?<![A-Za-z0-9_.])(?P<left>%s)(?P<space>[ \t]*)"
    r"(?P<operator>\*\*|\+=|-=|\*=|->|=>|==|!=|<=|>=|&&|\|\||[*+<>&])"
    r"(?P=space)(?=(?P<right>%s))" % (_OPERAND, _OPERAND)  # the same space on both sides, unlike "REST **API**"
)
_MORE = r"\b(?:more|greater|larger|bigger|higher|longer|above|over|exceed\w*|after|least|under|in|then|to)\b"
_LESS = r"\b(?:less|fewer|smaller|lower|shorter|below|under|before|most|within|up to)\b"
_SAID_AS = {
    "*": r"\b(?:times|multipl\w+|twice|doubl\w+|tripl\w+)\b",
    "**": r"\b(?:power|squared?|cubed?)\b",
    "+": r"\b(?:and|plus|add\w*|with|combin\w+)\b",
    "+=": r"\b(?:add\w*|increas\w+|increment\w*)\b",
    "-=": r"\b(?:subtract\w*|decreas\w+|decrement\w*)\b",
    "*=": r"\bmultipl\w+\b",
    "->": r"\b(?:to|into|then|returns?)\b",
    "=>": r"\b(?:to|into|then|returns?)\b",
    "==": r"\b(?:is|are|equals?|same)\b",
    "!=": r"\b(?:not|differ\w*|unequal|other than)\b|n['’]t\b",
    ">": _MORE,
    ">=": _MORE,
    "<": _LESS,
    "<=": _LESS,
    "&&": r"\band\b|\bboth\b",
    "&": r"\band\b|\bboth\b",
    "||": r"\bor\b",
}
_MARKS_RE = re.compile(r"[\s`'\"“”‘’]+")

_GROUPED = r"\d{1,3}(?:,\d{3}){1,6}(?!\d)"  # no more groups: a long run of "111," must not be read again and again
_DIGITS = r"(?<!\d)(?>%s|\d+)" % _GROUPED
_NUMBER_RE = re.compile(r"(?:%s)(?:\.\d+)*" % _DIGITS)
_DATE_RE = re.compile(r"(?<!\d)(?:19|20)\d\d([-./])\s?(\d{1,2})\1\s?\d{1,2}(?!\d)")
_SCALES = {"십": 10, "백": 100, "천": 1000, "만": 10**4, "억": 10**8, "조": 10**12}
_AMOUNT_RE = re.compile(r"((?:%s)(?:\.\d+)?)([십백천만억조]+)" % _DIGITS)
_AMOUNTS_RE = re.compile(r"(?:(?:%s)(?:\.\d+)?[십백천만억조]+\s?)+" % _DIGITS)
_MAYBE_SCALES = ("만", "조")  # also the word "only" and a group of people
_PARTICLE_RE = re.compile(_PARTICLE)
_SIGNED_RE = re.compile(r"(?<![\w)\]%~.,:-])[-−](?=\d)")

_MONTHS = ("jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec")
_ONE_RE = re.compile(
    r"\b(?:an?|one|once|first|single|singular|each|every|per|another|initial\w*|top|primary|hourly|daily|weekly"
    r"|monthly|yearly|annual\w*)\b",
    re.IGNORECASE,
)
_MORE_THAN_ONE_RE = re.compile(
    r"\b(?:(?:more|greater|larger|over|above) than (?:one|1|a single)|multiple|several)\b", re.I
)
_SAME_TIME = {
    (24, "시간"): "day|clock",
    (7, "일"): "week",
    (30, "일"): "month",
    (365, "일"): "year",
    (12, "개월"): "year",
    (60, "분"): "hour",
    (60, "초"): "minute",
    (100, "%"): "complete|full|entire|absolute|total",
    (2, "진수"): "binary",
    (8, "진수"): "octal",
    (10, "진수"): "decimal",
    (16, "진수"): "hex",
    (2, "진법"): "binary",
    (8, "진법"): "octal",
    (10, "진법"): "decimal",
    (16, "진법"): "hex",
}

_ONES = "zero one two three four five six seven eight nine ten eleven twelve thirteen fourteen fifteen sixteen"
_ONES += " seventeen eighteen nineteen"
_TENS = "twenty thirty forty fifty sixty seventy eighty ninety"
_ORDINALS = "first second third fourth fifth sixth seventh eighth ninth tenth eleventh twelfth thirteenth fourteenth"
_ORDINALS += " fifteenth sixteenth seventeenth eighteenth nineteenth twentieth"
_PLAIN: dict[str, int] = {word: value for value, word in enumerate(_ONES.split())}
_PLAIN |= {word: value for value, word in enumerate(_ORDINALS.split(), 1)}
_PLAIN |= {word + "s": value for value, word in enumerate(_ORDINALS.split(), 1) if value > 2}  # "two thirds"
_PLAIN |= {word: 10 * value for value, word in enumerate(_TENS.split(), 2)}
_LARGE = {"hundred": 100, "thousand": 1000, "million": 10**6, "billion": 10**9, "trillion": 10**12}
_LARGE |= {"k": 1000, "m": 10**6, "b": 10**9}
_OTHER_WORDS: dict[str, tuple[float, ...]] = {
    "zero": (0,),
    "no": (0,),
    "none": (0,),
    "nothing": (0,),
    "without": (0,),
    "single": (1,),
    "once": (1,),
    "twice": (2,),
    "double": (2,),
    "doubled": (2,),
    "both": (2,),
    "pair": (2,),
    "couple": (2,),
    "few": (3,),
    "thrice": (3,),
    "triple": (3,),
    "tripled": (3,),
    "quarter": (4, 15, 25, 0.25),
    "quarters": (4, 45, 75, 0.75),
    "half": (0.5, 2, 30, 50),
    "halve": (0.5, 2, 50),
    "dozen": (12,),
    "noon": (12,),
    "midnight": (0, 12, 24),
}
_WORDS_RE = re.compile(r"(?:%s|\d+)(?:\.\d+)?|[a-z]+|[^\sa-z\d-]" % _GROUPED, re.IGNORECASE)


def missing(source: str, english: str) -> list[str]:
    """The numbers, names and operators of ``source`` that are not in ``english``, as they are in the source.

    Both are masked texts: what stands for a placeholder is checked elsewhere.
    """
    source = _PLACEHOLDER_RE.sub(" ⟦⟧ ", source)
    english = _PLACEHOLDER_RE.sub(" ⟦⟧ ", english)
    # "-DB 연결" is a list item, not an option: the word after the dash is checked without it
    bullets = [word for word in (match.group("word") for match in _BULLET_RE.finditer(source)) if word]
    source = _BULLET_RE.sub(r"\1 ", source)
    lost = _lost_operators(source, english)
    for word in dict.fromkeys(bullets):  # a plain word passes elsewhere, but the item is about this word
        if word.isalpha() and not word.isupper() and not _word_kept(word, english):
            lost.append(word)
    rest = list(source)
    kept: dict[tuple[str, str], bool] = {}  # the same name again and again must not search the translation again
    for match in _TOKEN_RE.finditer(source):
        kind = str(match.lastgroup)
        text = match.group()
        if (kind, text) not in kept:
            kept[kind, text] = _name_kept(kind, text, english)
        if not kept[kind, text]:
            lost.append(text)
        rest[match.start() : match.end()] = "_" * len(text)  # its digits are no number
    return list(dict.fromkeys(lost + _lost_numbers("".join(rest), english)))


def _word_kept(word: str, english: str) -> bool:
    """A word that heads a list item: a short one must be there as it is, a longer one may change its form."""
    if re.search(_START + word, english, re.IGNORECASE) or _has(_LONG_FORMS.get(word.upper(), "(?!)"), english):
        return True
    stem = word[:-1] if len(word) > 4 and word[-1] in "ye" else word
    return len(word) > 3 and _LOOSE_RE.sub("", stem).casefold() in _LOOSE_RE.sub("", english).casefold()


def _name_kept(kind: str, name: str, english: str) -> bool:
    if kind == "option":
        return re.search(r"(?<![\w-])%s(?![A-Za-z0-9_-])" % re.escape(name), english) is not None
    if _INITIALS_RE.fullmatch(name):
        return True
    if kind == "symbol":  # "C++17" holds the version, which is checked as a number
        return re.search(_START + re.escape(name) + r"(?![A-Za-z_])", english) is not None
    if kind != "name" or ("_" in name and name.strip("_")):
        return _exact(name, english)
    if _HUMP_RE.search(name):
        return _product_kept(name, english)
    if any(map(str.isdigit, name)):  # "python3" may become "Python 3", and "utf8" "UTF-8"
        if _LOOSE_RE.sub("", name).casefold() in _LOOSE_RE.sub("", english).casefold():
            return True
        return _VERSION_RE.fullmatch(name) is not None and _has("version " + re.escape(name[1:]), english)
    if name.isupper() and len(name) > 1:
        spread = "[ -]?".join(map(re.escape, name)) if 3 < len(name) <= 64 else re.escape(name)  # "WIFI" -> "Wi-Fi"
        return _has(spread + "s?", english) or _has(r"(?:%s)\w*" % _LONG_FORMS.get(name, "(?!)"), english)
    return True  # a plain word


def _exact(name: str, english: str) -> bool:
    return re.search(_START + re.escape(name) + r"(?:s|es)?" + _END, english) is not None


def _product_kept(name: str, english: str) -> bool:
    """A mixed-case name is a product ("MacOS", "VSCode", "iPhone15") or a code name ("userId").

    A name that begins with a capital may differ in case, spaces and hyphens, but must keep a capital ("QR code").
    Any other name must stay as it is, except for a space between its letters and its last digits ("iPhone 15").
    """
    if _exact(name, english):
        return True
    if len(name) > 64:
        return False
    if name[0].isupper():
        spread = _START + "[ -]?".join(map(re.escape, name)) + r"(?:s|es)?" + _END
        return any(any(map(str.isupper, found.group())) for found in re.finditer(spread, english, re.IGNORECASE))
    tail = re.fullmatch(r"(\D+)(\d+)", name)
    return tail is not None and re.search(_START + re.escape(tail[1]) + "[ -]?" + tail[2] + _END, english) is not None


def _has(pattern: str, english: str) -> bool:
    return re.search(_START + "(?:%s)" % pattern + _END, english, re.IGNORECASE) is not None


def _lost_operators(source: str, english: str) -> list[str]:
    found = list(_OPERATOR_RE.finditer(source))
    if not found:
        return []
    packed = _MARKS_RE.sub("", english).casefold()
    lost = []
    for match in found:
        left, operator, right = match.group("left", "operator", "right")
        if (left + operator + right).casefold() in packed or (operator == "+" and "%s-%s" % (left, right) in english):
            continue
        if not re.search(_SAID_AS[operator], english, re.IGNORECASE):
            lost.append(left + operator + right)
    return lost


def _lost_numbers(source: str, english: str) -> list[str]:
    numbers = list(_NUMBER_RE.finditer(source))
    if not numbers:
        return []
    said = _values(english)
    months = {match.start(2) for match in _DATE_RE.finditer(source)}
    amounts = {start: either for group in _AMOUNTS_RE.finditer(source) for start, either in _amounts(group)}
    signs = {match.end() for match in _SIGNED_RE.finditer(source)}
    lost = []
    for match in numbers:
        start, text = match.start(), match.group()
        after = "월" if start in months else source[match.end() : match.end() + 32]
        if start in amounts:
            scale = after[: len(after) - len(after.lstrip("".join(_SCALES)))]
            kept = bool(amounts[start] & said)
            if not kept and scale in _MAYBE_SCALES:
                kept = _value_kept(text, after[1:], said, english, listed=False)
        else:
            kept = _value_kept(text, after, said, english) or (text.count(".") == 2 and _date_kept(text, said, english))
        if kept and start in signs:
            kept = re.search(r"(?:[-−]|\b(?:minus|negative)\s)\s?%s(?!\d)" % re.escape(text), english) is not None
        if not kept:
            lost.append(text)
    return lost


def _parts_kept(text: str, said: set[float]) -> bool:
    """Whether "400,401,403" is in the translation as a list of the numbers it is made of.

    "1,024" is one number, so "1 and 24" is no list: no part may begin with a zero, and the first has two digits at
    least, so that "1,500" is no "1 or 500".
    """
    parts = text.split(",")
    if "." in text or len(parts[0]) < 2 or any(part.startswith("0") for part in parts):
        return False
    return all(float(part) in said for part in parts)


def _date_kept(text: str, said: set[float], english: str) -> bool:
    """Whether "2024.12.17" is in the translation as a date with the name of the month."""
    year, month, day = text.split(".")
    return len(year) == 4 and {float(year), float(day)} <= said and _value_kept(month, "월", said, english)


def _value_kept(text: str, after: str, said: set[float], english: str, listed: bool = True) -> bool:
    """Whether the number ``text`` is in the translation. ``after`` is the text that follows it in the source."""
    if text.count(".") > 1:
        return re.search(r"(?<![\d.])%s(?!\.?\d)" % re.escape(text), english) is not None
    value = float(text.replace(",", ""))
    if value in said or (value % 1 == 0.5 and 0.5 in said):
        return True
    unit = after.lstrip()
    if listed and "," in text and _parts_kept(text, said):
        return True
    if unit.startswith("월") and 1 <= value <= 12:
        return re.search(r"\b" + _MONTHS[int(value) - 1], english, re.IGNORECASE) is not None
    if value == 2 and unit.startswith("번째") and re.search(r"\bsecond\b", english, re.IGNORECASE):
        return True  # "a second server" is no length of time
    if value == 2 and re.match(r"[가-힣]?\s?이상", unit):
        return _MORE_THAN_ONE_RE.search(english) is not None
    if value == 1 and re.match("[가-힣]", unit) and not _PARTICLE_RE.match(unit):
        return _ONE_RE.search(english) is not None  # "1시간마다" -> "every hour"
    if re.match("시(?!간)|:", unit) and 12 < value <= 24:
        return value - 12 in said
    if unit.startswith("년") and value < 100:
        return bool({1900 + value, 2000 + value} & said)
    return any(
        value == number and unit.startswith(name) and re.search(r"\b(?:%s)" % words, english, re.IGNORECASE)
        for (number, name), words in _SAME_TIME.items()
    )


def _amounts(group: re.Match[str]) -> list[tuple[int, set[float]]]:
    """Where each number in "1만 5천" begins, with the sum of all and its own share, one of which must be said."""
    shares = []
    total = section = 0.0
    for match in _AMOUNT_RE.finditer(group.string, group.start(), group.end()):
        value = share = float(match.group(1).replace(",", ""))
        for letter in match.group(2):
            share *= _SCALES[letter]
            if _SCALES[letter] < 10**4:
                value *= _SCALES[letter]
            else:
                total += (section + value) * _SCALES[letter]
                section = value = 0.0
        section += value
        shares.append((match.start(), share))
    return [(start, {total + section, share}) for start, share in shares]


def _values(english: str) -> set[float]:
    """Every number in an English text, in digits or in words."""
    found: set[float] = set()
    total = current = 0.0  # of the number that is being spelled out
    counting = False
    before = ""
    for word in [*(match.group().lower() for match in _WORDS_RE.finditer(english)), ""]:
        value = None
        if word[:1].isdigit():
            value = float(word.replace(",", ""))
            found.add(value)
        elif word in _PLAIN and not (word == "second" and (counting or before in ("a", "per", "every", "each"))):
            value = float(_PLAIN[word])
        found.update(_OTHER_WORDS.get(word, ()))
        joined = value is not None and (not current % 100 or (value < 10 and 20 <= current % 100 and not current % 10))
        if counting and value is not None and not (joined and value < 100):  # "three four" are two numbers
            found.add(total + current)
            total = current = 0.0
        if value is not None:
            current += value
            counting = True
        elif word in _LARGE and (counting or before in ("a", "an")):
            current = (current if counting else 1.0) * _LARGE[word]
            counting = True
            if _LARGE[word] >= 1000:
                total, current = total + current, 0.0
        elif counting and not (word == "and" and before in _LARGE):
            found.add(total + current)
            total = current = 0.0
            counting = False
        before = word
    return found
