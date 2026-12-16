"""Limits how many requests run at the same time, separately for every model."""

from __future__ import annotations

import asyncio
import time
from collections import deque
from dataclasses import dataclass, field

from llmswitch.errors import LlmSwitchError


class LimitTimeout(LlmSwitchError):
    """No slot became free before the deadline."""


MAX_PASSED = 8  # leads that may go before the oldest waiting worker


@dataclass
class _Pool:
    """Slots of one model. Waiters are futures that get their result once a slot is theirs."""

    limit: int
    leads: int = 0  # running
    workers: int = 0  # running
    lead_queue: deque[asyncio.Future[None]] = field(default_factory=deque)
    worker_queue: deque[asyncio.Future[None]] = field(default_factory=deque)
    passed: int = 0  # leads admitted while the oldest worker waited

    def admit(self, lead_extra: int) -> None:
        """Hand free slots to waiters: leads first, then workers, each in order of arrival.

        A worker that has been passed over by ``MAX_PASSED`` leads takes the next free worker slot before any lead,
        so steady lead traffic cannot keep it waiting for ever. Free slots a worker may not use still go to leads.
        """
        total = self.limit + lead_extra
        while self.leads + self.workers < total:
            worker_fits = bool(self.worker_queue) and self.workers < self.limit
            if worker_fits and self.passed >= MAX_PASSED:
                self._admit_worker()
            elif self.lead_queue:
                self.lead_queue.popleft().set_result(None)
                self.leads += 1
                if self.worker_queue:
                    self.passed += 1
            elif worker_fits:
                self._admit_worker()
            else:
                break

    def forget(self, queue: deque[asyncio.Future[None]], waiter: asyncio.Future[None]) -> None:
        """Drop a waiter that gave up. Nobody is passed over any more once no worker waits."""
        queue.remove(waiter)
        if not self.worker_queue:
            self.passed = 0

    def _admit_worker(self) -> None:
        self.worker_queue.popleft().set_result(None)
        self.workers += 1
        self.passed = 0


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
                pool.forget(queue, waiter)
            raise
        if not waiter.done():
            pool.forget(queue, waiter)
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
