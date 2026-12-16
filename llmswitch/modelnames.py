"""Comparing model ids: which one was meant, which belong together, and what to call a new one in config.toml."""

from __future__ import annotations

import re
from collections.abc import Collection, Iterable
from difflib import SequenceMatcher

CLOSE_ENOUGH = 0.6


def _words(model_id: str) -> list[str]:
    """The parts of the id without its organization: "nvidia/NVIDIA-Nemotron-3.5" gives nemotron, 3, 5."""
    organization, _, name = model_id.casefold().rpartition("/")
    words = re.findall(r"[a-z0-9]+", name)
    if len(words) > 1 and words[0] == organization and re.fullmatch(r"[a-z]{4,}", words[1]):
        return words[1:]
    return words


def _stems(model_id: str) -> list[str]:
    """Words that can name a model family, without a version stuck to them: "Qwen4" gives qwen."""
    return [match[0] for word in _words(model_id) if (match := re.match(r"[a-z]{3,}", word))]


def _family(model_id: str) -> str:
    return next(iter(_stems(model_id)), "")


def _likeness(left: str, right: str) -> float:
    """1.0 for the same name in other letter case. The organization does not count: one offers unlike models."""
    left, right = ("-".join(_words(model_id)) or model_id.casefold() for model_id in (left, right))
    return SequenceMatcher(None, left, right).ratio()


def closest(wanted: str, offered: Iterable[str], count: int = 3) -> list[str]:
    """The offered ids with a name like ``wanted``, best first; empty when none is similar."""
    organization = wanted.casefold().rpartition("/")[0]

    def rank(model_id: str) -> tuple[float, bool]:  # of two equal names the one of the same organization is first
        return _likeness(wanted, model_id), model_id.casefold().rpartition("/")[0] == organization

    similar = [model_id for model_id in offered if _likeness(wanted, model_id) >= CLOSE_ENOUGH]
    return sorted(similar, key=rank, reverse=True)[:count]


def resembling(known: Collection[str], offered: Iterable[str]) -> list[str]:
    """The offered ids of the same model family as one of ``known``, best first."""
    families = {_family(model_id) for model_id in known} - {""}
    related = [model_id for model_id in offered if families.intersection(_stems(model_id))]
    return sorted(related, key=lambda model_id: -max(_likeness(model_id, other) for other in known))


def short_name(model_id: str, taken: Collection[str]) -> str:
    """A free name for ``[models.<name>]`` that needs no quotes: as few words of the id as make it unique."""
    words = _words(model_id) or ["model"]
    for count in range(1, len(words) + 1):
        name = "-".join(words[:count])
        if name not in taken:
            return name
    number = 2
    while "%s-%d" % (name, number) in taken:
        number += 1
    return "%s-%d" % (name, number)
