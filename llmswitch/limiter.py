"""Limits how many requests run at the same time, separately for every model."""

from __future__ import annotations

import asyncio
import time
from collections import deque
from dataclasses import dataclass, field

from llmswitch.errors import LlmSwitchError


class LimitTimeout(LlmSwitchError):
    """No slot became free before the deadline."""


@dataclass
class _Pool:
    """Slots of one model. Waiters are futures that get their result once a slot is theirs."""

    limit: int
    leads: int = 0  # running
    workers: int = 0  # running
    lead_queue: deque[asyncio.Future[None]] = field(default_factory=deque)
    worker_queue: deque[asyncio.Future[None]] = field(default_factory=deque)

    def admit(self, lead_extra: int) -> None:
        """Hand free slots to waiters: leads first, then workers, each in order of arrival."""
        total = self.limit + lead_extra
        while self.lead_queue and self.leads + self.workers < total:
            self.lead_queue.popleft().set_result(None)
            self.leads += 1
        while self.worker_queue and self.workers < self.limit and self.leads + self.workers < total:
            self.worker_queue.popleft().set_result(None)
            self.workers += 1


class Ticket:
    """One occupied slot. Release it exactly when the request ends; a second release does nothing."""

    def __init__(self, limiter: Limiter, model: str, lead: bool) -> None:
        self._limiter = limiter
        self._model = model
        self._lead = lead
        self._released = False

    def release(self) -> None:
        if not self._released:
            self._released = True
            self._limiter._free(self._model, self._lead)


class Limiter:
    """Up to ``limit`` workers run per model. ``lead`` may fill every slot plus ``lead_extra`` more.

    Use from one event loop only. After assigning ``lead_extra``, call ``set_limit`` so waiters notice.
    """

    def __init__(self, limits: dict[str, int], lead_extra: int) -> None:
        self.lead_extra = lead_extra
        self._pools = {model: _Pool(limit) for model, limit in limits.items()}

    async def acquire(self, model: str, role: str | None, deadline: float) -> Ticket:
        """Wait for a slot until ``deadline`` (``time.monotonic()``), then raise ``LimitTimeout``."""
        pool = self._pools[model]
        lead = role == "lead"
        queue = pool.lead_queue if lead else pool.worker_queue
        waiter: asyncio.Future[None] = asyncio.get_running_loop().create_future()
        queue.append(waiter)
        pool.admit(self.lead_extra)
        if waiter.done():
            return Ticket(self, model, lead)
        try:
            await asyncio.wait((waiter,), timeout=max(0.0, deadline - time.monotonic()))
        except BaseException:  # cancelled, usually because the tool went away
            if waiter.done():  # the slot arrived together with the cancellation
                self._free(model, lead)
            else:
                queue.remove(waiter)
            raise
        if not waiter.done():
            queue.remove(waiter)
            raise LimitTimeout("%s 모델에 보낸 요청이 많아 제한 시간 안에 차례가 오지 않았습니다." % model)
        return Ticket(self, model, lead)

    def _free(self, model: str, lead: bool) -> None:
        pool = self._pools[model]
        if lead:
            pool.leads -= 1
        else:
            pool.workers -= 1
        pool.admit(self.lead_extra)

    def set_limit(self, model: str, n: int) -> None:
        """Change or add a model's limit. Running requests always finish; a higher limit admits waiters now."""
        pool = self._pools.setdefault(model, _Pool(n))
        pool.limit = n
        pool.admit(self.lead_extra)

    def snapshot(self) -> dict[str, dict[str, int]]:
        return {
            model: {
                "running": pool.leads + pool.workers,
                "waiting": len(pool.lead_queue) + len(pool.worker_queue),
                "limit": pool.limit,
            }
            for model, pool in self._pools.items()
        }
