"""Remembers which models fail in a row and how fast they start answering."""

from __future__ import annotations

from collections import defaultdict, deque
from dataclasses import dataclass, field
from statistics import median

FAILURES_BEFORE_COOLING = 3
COOLING_S = 60.0
FIRST_OUTPUT_SAMPLES = 10  # few enough that the median follows today's speed


@dataclass
class _ModelHealth:
    failures: int = 0  # in a row
    cooling_until: float | None = None
    first_ms: deque[int] = field(default_factory=lambda: deque(maxlen=FIRST_OUTPUT_SAMPLES))


class Health:
    """``now`` is any steadily growing clock in seconds, the same one for every call.

    Failures keep counting after a cooldown ends: one more failure starts the next one, one success clears all.
    """

    def __init__(self) -> None:
        self._models: defaultdict[str, _ModelHealth] = defaultdict(_ModelHealth)

    def record(self, model: str, ok: bool, first_ms: int | None, now: float) -> None:
        """Note one finished attempt. ``first_ms`` is None when no output arrived or it was not measured."""
        entry = self._models[model]
        if first_ms is not None:
            entry.first_ms.append(first_ms)
        if ok:
            entry.failures = 0
            entry.cooling_until = None
            return
        entry.failures += 1
        if entry.failures >= FAILURES_BEFORE_COOLING:
            entry.cooling_until = now + COOLING_S

    def cooling(self, model: str, now: float) -> bool:
        """Whether the model failed too often lately and should be tried last."""
        entry = self._models.get(model)
        return entry is not None and entry.cooling_until is not None and now < entry.cooling_until

    def median_first_ms(self, model: str) -> int | None:
        entry = self._models.get(model)
        return int(median(entry.first_ms)) if entry and entry.first_ms else None
