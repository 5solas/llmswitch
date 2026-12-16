"""Tests for the per-model limit on simultaneous requests."""

from __future__ import annotations

import asyncio
import time
import unittest
from unittest import mock

from llmswitch.limiter import Limiter, LimitTimeout, Ticket


async def settle() -> None:
    """Let every ready task run."""
    for _ in range(5):
        await asyncio.sleep(0)


class TestLimiter(unittest.IsolatedAsyncioTestCase):
    async def take(self, limiter: Limiter, model: str, role: str | None, count: int = 1) -> list[Ticket]:
        """Tickets that must be free right now."""
        return [await limiter.acquire(model, role, time.monotonic()) for _ in range(count)]

    def queue(self, limiter: Limiter, model: str, role: str | None) -> asyncio.Task[Ticket]:
        async def wait() -> Ticket:
            return await limiter.acquire(model, role, time.monotonic() + 30)

        task = asyncio.create_task(wait())
        self.addCleanup(task.cancel)
        return task

    def counts(self, limiter: Limiter, model: str) -> tuple[int, int]:
        entry = limiter.snapshot()[model]
        return entry["running"], entry["waiting"]

    async def test_busy_nemotron_does_not_block_gemma(self) -> None:
        limiter = Limiter({"nemotron": 2, "gemma": 2}, 0)
        await self.take(limiter, "nemotron", "build", 2)
        waiter = self.queue(limiter, "nemotron", "build")
        await settle()
        await self.take(limiter, "gemma", "quick")
        self.assertFalse(waiter.done())
        self.assertEqual(
            limiter.snapshot(),
            {
                "nemotron": {"running": 2, "waiting": 1, "limit": 2},
                "gemma": {"running": 1, "waiting": 0, "limit": 2},
            },
        )

    async def test_lead_enters_when_workers_fill_pool(self) -> None:
        limiter = Limiter({"nemotron": 24}, 2)
        await self.take(limiter, "nemotron", "build", 24)
        worker = self.queue(limiter, "nemotron", "build")
        direct = self.queue(limiter, "nemotron", None)
        await settle()
        await self.take(limiter, "nemotron", "lead", 2)
        third_lead = self.queue(limiter, "nemotron", "lead")
        await settle()
        self.assertFalse(worker.done() or direct.done() or third_lead.done())
        self.assertEqual(self.counts(limiter, "nemotron"), (26, 3))

    async def test_lead_slots_are_added_to_the_worker_slots(self) -> None:
        limiter = Limiter({"nemotron": 24}, 2)
        await self.take(limiter, "nemotron", "lead", 2)
        await self.take(limiter, "nemotron", "build", 24)
        self.assertEqual(self.counts(limiter, "nemotron"), (26, 0))

    async def test_leads_may_use_worker_slots_up_to_the_total(self) -> None:
        limiter = Limiter({"nemotron": 2}, 1)
        await self.take(limiter, "nemotron", "lead", 3)
        self.queue(limiter, "nemotron", "build")
        self.queue(limiter, "nemotron", "lead")
        await settle()
        self.assertEqual(self.counts(limiter, "nemotron"), (3, 2))

    async def test_waiting_lead_goes_first_then_arrival_order(self) -> None:
        limiter = Limiter({"nemotron": 1}, 0)
        (held,) = await self.take(limiter, "nemotron", "build")
        order: list[str] = []

        async def work(name: str, role: str) -> None:
            ticket = await limiter.acquire("nemotron", role, time.monotonic() + 30)
            order.append(name)
            ticket.release()

        tasks = []
        for name, role in (("a", "build"), ("b", "quick"), ("boss", "lead")):
            tasks.append(asyncio.create_task(work(name, role)))
            await settle()
        held.release()
        await asyncio.gather(*tasks)
        self.assertEqual(order, ["boss", "a", "b"])
        self.assertEqual(self.counts(limiter, "nemotron"), (0, 0))

    async def test_cancelled_waiter_frees_slot(self) -> None:
        limiter = Limiter({"nemotron": 1}, 0)

        async def request() -> None:
            ticket = await limiter.acquire("nemotron", "build", time.monotonic() + 30)
            try:
                await asyncio.sleep(30)
            finally:
                ticket.release()

        running = asyncio.create_task(request())
        await settle()
        waiting = asyncio.create_task(request())
        await settle()
        self.assertEqual(self.counts(limiter, "nemotron"), (1, 1))
        waiting.cancel()
        await asyncio.gather(waiting, return_exceptions=True)
        self.assertEqual(self.counts(limiter, "nemotron"), (1, 0))
        running.cancel()
        await asyncio.gather(running, return_exceptions=True)
        self.assertEqual(self.counts(limiter, "nemotron"), (0, 0))

    async def test_cancelled_in_the_moment_of_admission(self) -> None:
        limiter = Limiter({"nemotron": 1}, 0)
        (held,) = await self.take(limiter, "nemotron", "build")
        unlucky = self.queue(limiter, "nemotron", "build")
        next_one = self.queue(limiter, "nemotron", "build")
        await settle()
        held.release()  # the slot now belongs to the first waiter, which has not run yet
        unlucky.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await unlucky
        ticket = await asyncio.wait_for(next_one, 5)
        self.assertEqual(self.counts(limiter, "nemotron"), (1, 0))
        ticket.release()
        self.assertEqual(self.counts(limiter, "nemotron"), (0, 0))

    async def test_raising_limit_admits_waiters(self) -> None:
        limiter = Limiter({"nemotron": 1}, 0)
        await self.take(limiter, "nemotron", "build")
        waiters = [self.queue(limiter, "nemotron", "build") for _ in range(3)]
        await settle()
        limiter.set_limit("nemotron", 3)
        await settle()
        self.assertEqual([task.done() for task in waiters], [True, True, False])
        self.assertEqual(limiter.snapshot()["nemotron"], {"running": 3, "waiting": 1, "limit": 3})

    async def test_lowering_limit_waits_for_running_requests(self) -> None:
        limiter = Limiter({"nemotron": 3}, 0)
        held = await self.take(limiter, "nemotron", "build", 3)
        limiter.set_limit("nemotron", 1)
        waiter = self.queue(limiter, "nemotron", "build")
        await settle()
        for ticket in held[:2]:
            ticket.release()
        await settle()
        self.assertFalse(waiter.done())
        held[2].release()
        await settle()
        self.assertTrue(waiter.done())

    async def test_set_limit_adds_a_new_model(self) -> None:
        limiter = Limiter({}, 0)
        limiter.set_limit("fresh", 1)
        await self.take(limiter, "fresh", "build")
        self.assertEqual(self.counts(limiter, "fresh"), (1, 0))

    async def test_deadline_passes_while_waiting(self) -> None:
        limiter = Limiter({"nemotron": 1}, 0)
        (held,) = await self.take(limiter, "nemotron", "build")
        started = time.monotonic()
        with self.assertRaises(LimitTimeout) as ctx:
            await limiter.acquire("nemotron", "build", started + 0.05)
        self.assertLess(time.monotonic() - started, 5)
        self.assertRegex(str(ctx.exception), "[가-힣]")
        with self.assertRaises(LimitTimeout):
            await limiter.acquire("nemotron", "build", started - 1)
        self.assertEqual(self.counts(limiter, "nemotron"), (1, 0))
        held.release()
        await self.take(limiter, "nemotron", "build")

    async def test_deadline_in_the_same_turn_as_the_hand_over_keeps_the_slot(self) -> None:
        limiter = Limiter({"nemotron": 1}, 0)
        (held,) = await self.take(limiter, "nemotron", "build")
        real_wait = asyncio.wait

        async def late_wait(futures, timeout):  # type: ignore[no-untyped-def]
            held.release()  # the slot is handed over just as the time is up
            return await real_wait(futures, timeout=0)

        with mock.patch("llmswitch.limiter.asyncio.wait", late_wait):
            ticket = await limiter.acquire("nemotron", "build", time.monotonic() + 0.01)
        self.assertEqual(self.counts(limiter, "nemotron"), (1, 0))
        ticket.release()
        self.assertEqual(self.counts(limiter, "nemotron"), (0, 0))

    async def test_a_waiting_worker_is_not_starved_by_leads(self) -> None:
        limiter = Limiter({"nemotron": 1}, 0)
        (held,) = await self.take(limiter, "nemotron", "lead")
        order: list[str] = []
        tickets: list[Ticket] = []

        async def work(name: str, role: str) -> None:
            tickets.append(await limiter.acquire("nemotron", role, time.monotonic() + 30))
            order.append(name)

        tasks = [asyncio.create_task(work("worker", "build"))]
        await settle()
        for number in range(20):
            tasks.append(asyncio.create_task(work("lead%d" % number, "lead")))
            await settle()
        held.release()
        for _ in range(12):
            await settle()
            tickets.pop().release()
        await settle()
        self.assertEqual(order[:8], ["lead%d" % number for number in range(8)])
        self.assertEqual(order[8], "worker")
        self.assertEqual(order[9], "lead8")
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)

    async def test_promoted_worker_does_not_block_lead_extra_slots(self) -> None:
        limiter = Limiter({"nemotron": 2}, 1)
        await self.take(limiter, "nemotron", "build", 2)
        worker = self.queue(limiter, "nemotron", "build")
        await settle()
        for _ in range(10):  # more than enough passes to promote the worker
            (lead,) = await self.take(limiter, "nemotron", "lead")
            lead.release()
        await settle()
        self.assertFalse(worker.done())
        (lead,) = await self.take(limiter, "nemotron", "lead")  # still immediate
        self.assertEqual(self.counts(limiter, "nemotron"), (3, 1))
        lead.release()

    async def test_release_twice_frees_one_slot(self) -> None:
        limiter = Limiter({"nemotron": 2}, 0)
        first, _second = await self.take(limiter, "nemotron", "build", 2)
        first.release()
        first.release()
        self.assertEqual(self.counts(limiter, "nemotron"), (1, 0))


if __name__ == "__main__":
    unittest.main()
