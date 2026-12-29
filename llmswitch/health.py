"""Remembers which models fail in a row, how fast they start answering and how fast they write."""

from __future__ import annotations

from collections import defaultdict, deque
from dataclasses import dataclass, field
from statistics import median

FAILURES_BEFORE_COOLING = 3
COOLING_S = 60.0
BURST_S = 1.0  # what fails this soon after a counted failure belongs to the same moment
FIRST_OUTPUT_SAMPLES = 10  # few enough that the median follows today's speed
FIRST_OUTPUT_S = 3600.0  # older ones do not count, so that a new measurement shows after a quiet time
SPEED_TOKENS, SPEED_S = 50, 1.0  # a shorter answer says nothing about the speed


@dataclass
class _ModelHealth:
    failures: int = 0  # in a row, a burst counts once
    failed_at: float | None = None  # the last one that counted
    cooling_until: float | None = None
    first_ms: deque[tuple[float, int]] = field(default_factory=lambda: deque(maxlen=FIRST_OUTPUT_SAMPLES))
    speeds: deque[tuple[float, float]] = field(default_factory=lambda: deque(maxlen=FIRST_OUTPUT_SAMPLES))


class Health:
    """``now`` is any steadily growing clock in seconds, the same one for every call.

    Failures of the same moment count as one, or a single burst of refused requests would put a model last. They keep
    counting after a cooldown ends: one more failure starts the next one, one success clears all.
    """

    def __init__(self) -> None:
        self._models: defaultdict[str, _ModelHealth] = defaultdict(_ModelHealth)

    def record(self, model: str, ok: bool, first_ms: int | None, now: float) -> None:
        """Note one finished attempt. ``first_ms`` is None when no output arrived or it was not measured."""
        entry = self._models[model]
        if first_ms is not None:
            entry.first_ms.append((now, first_ms))
        if ok:
            entry.failures = 0
            entry.failed_at = None
            entry.cooling_until = None
            return
        if entry.failed_at is not None and now - entry.failed_at < BURST_S:
            return  # many requests that were refused together say no more than one of them
        entry.failed_at = now
        entry.failures += 1
        if entry.failures >= FAILURES_BEFORE_COOLING:
            entry.cooling_until = now + COOLING_S

    def cooling(self, model: str, now: float) -> bool:
        """Whether the model failed too often lately and should be tried last."""
        entry = self._models.get(model)
        return entry is not None and entry.cooling_until is not None and now < entry.cooling_until

    def median_first_ms(self, model: str, now: float | None = None) -> int | None:
        """Of the newest times; with ``now`` only of those that are not older than an hour."""
        entry = self._models.get(model)
        recent = [ms for ts, ms in entry.first_ms if now is None or now - ts <= FIRST_OUTPUT_S] if entry else []
        return int(median(recent)) if recent else None

    def record_speed(self, model: str, tokens: int, seconds: float, now: float) -> None:
        """Note a finished answer of ``tokens``, which came in ``seconds`` after its first output."""
        if tokens >= SPEED_TOKENS and seconds >= SPEED_S:
            self._models[model].speeds.append((now, tokens / seconds))

    def median_speed(self, model: str, now: float) -> float | None:
        """Tokens per second while an answer comes, of the newest answers of the last hour."""
        entry = self._models.get(model)
        recent = [speed for ts, speed in entry.speeds if now - ts <= FIRST_OUTPUT_S] if entry else []
        return median(recent) if recent else None
