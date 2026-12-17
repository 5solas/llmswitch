"""Unit tests for llmswitch.translate.cache."""

from __future__ import annotations

import asyncio
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

from llmswitch.translate import common
from llmswitch.translate.cache import TranslationCache, cache_key
from llmswitch.translate.common import TranslateResult


class CacheTest(unittest.IsolatedAsyncioTestCase):
    async def test_put_get_roundtrip_and_restart(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            db_path = Path(tmpdir) / "translation-cache.sqlite3"
            key = cache_key("ko-en", "gemma-4-26b", "안녕하세요")

            with TranslationCache(db_path) as first_cache:
                self.assertFalse(first_cache.memory_fallback)
                await first_cache.put(key, "ko-en", "안녕하세요", "Hello")
                self.assertEqual(await first_cache.get_many([key, "missing"]), {key: "Hello"})
                self.assertEqual(await first_cache.get_many([]), {})

            with TranslationCache(db_path) as reopened_cache:
                self.assertEqual(await reopened_cache.get_many([key]), {key: "Hello"})
                stats = reopened_cache.stats()
                self.assertEqual(stats["rows"], 1)
                self.assertGreater(stats["bytes"], 0)
                self.assertEqual(stats["journal_mode"], "wal")

    def test_key_changes_with_prompt_version_model_direction(self) -> None:
        base_key = cache_key("ko-en", "gemma-4-26b", "테스트")
        self.assertEqual(len(base_key), 64)
        self.assertNotEqual(base_key, cache_key("en-ko", "gemma-4-26b", "테스트"))
        self.assertNotEqual(base_key, cache_key("ko-en", "other-model", "테스트"))
        self.assertNotEqual(base_key, cache_key("ko-en", "gemma-4-26b", "다른 테스트"))

        with patch.object(common, "PROMPT_VERSION", "999"):
            patched_key = cache_key("ko-en", "gemma-4-26b", "테스트")
        self.assertNotEqual(base_key, patched_key)

    async def test_half_a_surrogate_pair(self) -> None:
        with TranslationCache(None) as cache:
            key = cache_key("ko-en", "gemma", "고쳐 \ud83d")
            await cache.put(key, "ko-en", "고쳐 \ud83d", "Fix \ud83d")
            self.assertEqual(list(await cache.get_many([key])), [key])

    async def test_single_flight_same_key(self) -> None:
        cache = TranslationCache(None)
        self.addCleanup(cache.close)
        expected = TranslateResult(ok=True, text="translated text", ms=12)

        async def slow_make() -> TranslateResult:
            await asyncio.sleep(0.05)
            return expected

        mock_make = AsyncMock(side_effect=slow_make)
        key = cache_key("ko-en", "gemma-4-26b", "동시 요청")
        results = await asyncio.gather(*(cache.once(key, mock_make) for _ in range(10)))

        self.assertEqual(mock_make.await_count, 1)
        self.assertEqual(results, [expected] * 10)

    async def test_single_flight_leader_cancelled_waiter_still_gets_result(self) -> None:
        cache = TranslationCache(None)
        self.addCleanup(cache.close)
        started = asyncio.Event()
        release = asyncio.Event()
        expected = TranslateResult(ok=True, text="survived leader cancel", ms=7)

        async def slow_make() -> TranslateResult:
            started.set()
            await release.wait()
            return expected

        mock_make = AsyncMock(side_effect=slow_make)
        key = cache_key("ko-en", "gemma-4-26b", "리더 취소")

        leader = asyncio.create_task(cache.once(key, mock_make))
        await started.wait()
        waiter = asyncio.create_task(cache.once(key, mock_make))
        await asyncio.sleep(0)

        leader.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await leader

        release.set()
        self.assertEqual(await waiter, expected)
        self.assertEqual(mock_make.await_count, 1)

    async def test_single_flight_waiter_cancelled_leader_still_gets_result(self) -> None:
        cache = TranslationCache(None)
        self.addCleanup(cache.close)
        started = asyncio.Event()
        release = asyncio.Event()
        expected = TranslateResult(ok=True, text="survived waiter cancel", ms=5)

        async def slow_make() -> TranslateResult:
            started.set()
            await release.wait()
            return expected

        mock_make = AsyncMock(side_effect=slow_make)
        key = cache_key("ko-en", "gemma-4-26b", "대기자 취소")

        leader = asyncio.create_task(cache.once(key, mock_make))
        await started.wait()
        waiter = asyncio.create_task(cache.once(key, mock_make))
        await asyncio.sleep(0)

        waiter.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await waiter

        release.set()
        self.assertEqual(await leader, expected)
        self.assertEqual(mock_make.await_count, 1)

    async def test_single_flight_error_propagates_and_does_not_poison_key(self) -> None:
        cache = TranslationCache(None)
        self.addCleanup(cache.close)
        started = asyncio.Event()
        release = asyncio.Event()

        async def failing_make() -> TranslateResult:
            started.set()
            await release.wait()
            raise RuntimeError("translator boom")

        key = cache_key("ko-en", "gemma-4-26b", "실패 키")
        leader = asyncio.create_task(cache.once(key, failing_make))
        await started.wait()
        waiter = asyncio.create_task(cache.once(key, failing_make))
        await asyncio.sleep(0)

        release.set()
        results = await asyncio.gather(leader, waiter, return_exceptions=True)
        self.assertTrue(all(isinstance(item, RuntimeError) for item in results), results)

        recovered = TranslateResult(ok=True, text="recovered", ms=3)
        recovery_make = AsyncMock(return_value=recovered)
        self.assertEqual(await cache.once(key, recovery_make), recovered)
        self.assertEqual(recovery_make.await_count, 1)

    async def test_single_flight_all_callers_cancelled_cancels_make(self) -> None:
        cache = TranslationCache(None)
        self.addCleanup(cache.close)
        started = asyncio.Event()
        release = asyncio.Event()
        make_cancelled = asyncio.Event()
        make_completed = False

        async def slow_make() -> TranslateResult:
            nonlocal make_completed
            started.set()
            try:
                await release.wait()
            except asyncio.CancelledError:
                make_cancelled.set()
                raise
            make_completed = True
            return TranslateResult(ok=True, text="should not complete", ms=10)

        key = cache_key("ko-en", "gemma-4-26b", "모두 취소")
        callers = [asyncio.create_task(cache.once(key, slow_make)) for _ in range(3)]
        await started.wait()
        await asyncio.sleep(0)

        for caller in callers:
            caller.cancel()
        results = await asyncio.gather(*callers, return_exceptions=True)
        self.assertTrue(all(isinstance(item, asyncio.CancelledError) for item in results), results)

        await asyncio.wait_for(make_cancelled.wait(), timeout=1.0)
        self.assertFalse(make_completed)
        self.assertNotIn(key, cache._inflight)

        fresh_result = TranslateResult(ok=True, text="fresh after cancel", ms=4)
        fresh_make = AsyncMock(return_value=fresh_result)
        self.assertEqual(await cache.once(key, fresh_make), fresh_result)
        self.assertEqual(fresh_make.await_count, 1)

    async def test_two_connections_wal(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            db_path = Path(tmpdir) / "shared.sqlite3"
            with TranslationCache(db_path) as cache_a, TranslationCache(db_path) as cache_b:
                for index in range(10):
                    key_a = cache_key("ko-en", "m", "문장 A %d" % index)
                    key_b = cache_key("ko-en", "m", "문장 B %d" % index)
                    await asyncio.gather(
                        cache_a.put(key_a, "ko-en", "문장 A %d" % index, "Sentence A %d" % index),
                        cache_b.put(key_b, "ko-en", "문장 B %d" % index, "Sentence B %d" % index),
                    )
                    got_from_b = await cache_b.get_many([key_a])
                    got_from_a = await cache_a.get_many([key_b])
                    self.assertEqual(got_from_b, {key_a: "Sentence A %d" % index})
                    self.assertEqual(got_from_a, {key_b: "Sentence B %d" % index})

                self.assertEqual(cache_a.stats()["rows"], 20)

    async def test_find_forget_clear(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            db_path = Path(tmpdir) / "manage.sqlite3"
            with TranslationCache(db_path) as cache:
                key_one = cache_key("ko-en", "m", "첫 번째 원문")
                key_two = cache_key("ko-en", "m", "두 번째 원문")
                key_three = cache_key("en-ko", "m", "Third source")
                await cache.put(key_one, "ko-en", "첫 번째 원문", "First target")
                await cache.put(key_two, "ko-en", "두 번째 원문", "Second target")
                await cache.put(key_three, "en-ko", "Third source", "세 번째 번역")

                by_text = cache.find("첫 번째 원문")
                self.assertEqual(len(by_text), 1)
                self.assertEqual(by_text[0], (key_one, "첫 번째 원문", "First target"))

                by_sha_prefix = cache.find(key_one[:8])
                self.assertEqual(len(by_sha_prefix), 1)
                self.assertEqual(by_sha_prefix[0][0], key_one)

                self.assertEqual(cache.forget(key_one[:8]), 1)
                self.assertEqual(cache.find("첫 번째 원문"), [])
                self.assertEqual(cache.stats()["rows"], 2)

                cleared_count = cache.clear()
                self.assertEqual(cleared_count, 2)
                self.assertEqual(cache.stats()["rows"], 0)

    async def test_unopenable_path_falls_back_to_memory(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            directory_path = Path(tmpdir)
            with self.assertLogs("llmswitch.translate.cache", level="WARNING"):
                cache = TranslationCache(directory_path)
            with cache:
                self.assertTrue(cache.memory_fallback)
                key = cache_key("ko-en", "m", "메모리 테스트")
                await cache.put(key, "ko-en", "메모리 테스트", "Memory test")
                self.assertEqual(await cache.get_many([key]), {key: "Memory test"})
                self.assertEqual(cache.stats()["rows"], 1)


class TestAge(unittest.IsolatedAsyncioTestCase):
    async def test_translations_nobody_used_for_30_days_are_deleted(self) -> None:
        day, now = 86400.0, time.time()
        with TranslationCache(None) as cache:
            for key, age in (("old", 31), ("recent", 29), ("in-use", 29)):
                with patch("time.time", return_value=now - age * day):
                    await cache.put(key, "ko-en", "질문", key)
            keys = ["old", "recent", "in-use"]
            with patch("time.time", return_value=now):
                self.assertEqual(await cache.get_many(keys), {"recent": "recent", "in-use": "in-use"})
            for later, left in ((20, ["recent", "in-use"]), (40, ["in-use"]), (80, [])):
                with patch("time.time", return_value=now + later * day):
                    self.assertEqual(sorted(await cache.get_many(["in-use"])), [key for key in left if key == "in-use"])
                    self.assertEqual(cache.stats()["rows"], len(left))


if __name__ == "__main__":
    unittest.main()
