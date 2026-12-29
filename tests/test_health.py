"""Tests for failure cooldown and first-output times."""

from __future__ import annotations

import unittest

from llmswitch.health import Health


class TestHealth(unittest.TestCase):
    def setUp(self) -> None:
        self.health = Health()

    def test_three_failures_in_a_row_cool_for_sixty_seconds(self) -> None:
        self.health.record("inkling", False, None, 100.0)
        self.health.record("inkling", False, None, 101.0)
        self.assertFalse(self.health.cooling("inkling", 101.0))
        self.health.record("inkling", False, None, 102.0)
        self.assertTrue(self.health.cooling("inkling", 102.0))
        self.assertTrue(self.health.cooling("inkling", 161.9))
        self.assertFalse(self.health.cooling("inkling", 162.0))
        self.assertFalse(self.health.cooling("gemma", 102.0))

    def test_burst_counts_once(self) -> None:
        for start in (100.0, 130.0):
            for number in range(24):
                self.health.record("inkling", False, None, start + number / 100)
            self.assertFalse(self.health.cooling("inkling", start + 0.5))
        self.health.record("inkling", False, None, 160.0)
        self.assertTrue(self.health.cooling("inkling", 160.0))

    def test_success_resets_the_count_and_ends_cooling(self) -> None:
        for now, ok in enumerate((False, False, True, False, False)):
            self.health.record("inkling", ok, None, float(now * 10))
        self.assertFalse(self.health.cooling("inkling", 40.0))
        self.health.record("inkling", False, None, 50.0)
        self.assertTrue(self.health.cooling("inkling", 51.0))
        self.health.record("inkling", True, 10, 52.0)
        self.assertFalse(self.health.cooling("inkling", 52.0))

    def test_still_failing_after_cooling_cools_again_at_once(self) -> None:
        for now in (0.0, 1.0, 2.0):
            self.health.record("inkling", False, None, now)
        self.health.record("inkling", False, None, 70.0)
        self.assertTrue(self.health.cooling("inkling", 71.0))

    def test_median_first_output(self) -> None:
        self.assertIsNone(self.health.median_first_ms("gemma"))
        self.health.record("gemma", False, None, 0.0)
        self.assertIsNone(self.health.median_first_ms("gemma"))
        for ms in (100, 9000, 300):
            self.health.record("gemma", True, ms, 0.0)
        self.assertEqual(self.health.median_first_ms("gemma"), 300)
        self.health.record("gemma", True, 400, 0.0)
        self.assertEqual(self.health.median_first_ms("gemma"), 350)
        self.assertIsNone(self.health.median_first_ms("inkling"))

    def test_median_follows_recent_speed(self) -> None:
        for _ in range(200):
            self.health.record("inkling", True, 60000, 0.0)
        for _ in range(10):
            self.health.record("inkling", True, 500, 0.0)
        self.assertEqual(self.health.median_first_ms("inkling"), 500)

    def test_samples_older_than_an_hour_do_not_count(self) -> None:
        for _ in range(10):
            self.health.record("inkling", True, 60000, 0.0)
        self.assertEqual(self.health.median_first_ms("inkling", 3600.0), 60000)
        self.assertIsNone(self.health.median_first_ms("inkling", 3600.5))
        self.health.record("inkling", True, 500, 3601.0)
        self.assertEqual(self.health.median_first_ms("inkling", 3601.0), 500)

    def test_median_speed(self) -> None:
        self.assertIsNone(self.health.median_speed("gemma", 0.0))
        for tokens, seconds in ((100, 2.0), (3000, 10.0), (900, 10.0)):
            self.health.record_speed("gemma", tokens, seconds, 0.0)
        self.assertEqual(self.health.median_speed("gemma", 0.0), 90.0)
        self.assertIsNone(self.health.median_speed("inkling", 0.0))

    def test_short_answers_say_nothing_about_the_speed(self) -> None:
        self.health.record_speed("gemma", 49, 10.0, 0.0)
        self.health.record_speed("gemma", 5000, 0.9, 0.0)  # it was ready before it was sent
        self.health.record_speed("gemma", 0, 0.0, 0.0)
        self.assertIsNone(self.health.median_speed("gemma", 0.0))

    def test_speeds_older_than_an_hour_do_not_count(self) -> None:
        for _ in range(20):
            self.health.record_speed("gemma", 1000, 10.0, 0.0)
        self.assertEqual(self.health.median_speed("gemma", 3600.0), 100.0)
        self.assertIsNone(self.health.median_speed("gemma", 3600.5))


if __name__ == "__main__":
    unittest.main()
