"""Hangul share calculation after stripping masked spans (standard library only)."""

from __future__ import annotations

from llmswitch.translate.common import HANGUL_RANGES, Direction
from llmswitch.translate.mask import strip_masked


def is_hangul(ch: str) -> bool:
    """Return whether ``ch`` is a single character within ``HANGUL_RANGES``."""
    if len(ch) != 1:
        return False
    codepoint = ord(ch)
    return any(low <= codepoint <= high for low, high in HANGUL_RANGES)


def hangul_share(text: str, direction: Direction = "ko-en") -> tuple[float, int]:
    """Return ``(share, letters)`` of Hangul among alphabetic characters after stripping masked spans."""
    cleaned = strip_masked(text, direction)
    letters = 0
    hangul_letters = 0
    for character in cleaned:
        if character.isalpha():
            letters += 1
            if is_hangul(character):
                hangul_letters += 1
    if letters == 0:
        return (0.0, 0)
    return (hangul_letters / letters, letters)
