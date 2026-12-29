"""Tests for turning a requested name into candidate models."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from llmswitch.health import Health
from llmswitch.router import NAMES, Route, UnknownModel, resolve
from llmswitch.state import State
from tests.routing_helpers import make_config


class TestResolve(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.cfg = make_config()
        self.state = State.load(Path(tmp.name) / "state.json", self.cfg)
        self.state.use_preset("inkling")
        self.health = Health()

    def resolve(self, name: str, now: float = 0.0) -> Route:
        return resolve(name, self.cfg, self.state, self.health, now)

    def break_model(self, model: str) -> None:
        for now in (-2.0, -1.0, 0.0):
            self.health.record(model, False, None, now)

    def test_role_has_fallbacks_direct_name_does_not(self) -> None:
        self.assertEqual(self.resolve("lead").candidates, ["inkling", "nemotron"])
        self.assertEqual(self.resolve("lead").role, "lead")
        self.assertEqual(self.resolve("inkling").candidates, ["inkling"])
        self.assertIsNone(self.resolve("inkling").role)

    def test_gemma_stands_in_for_nothing_but_quick(self) -> None:
        """It repeated a refused command without end when it had to edit files (README, known limits)."""
        self.assertIn("gemma", self.cfg.fallback)  # as in files from before this rule
        for preset in self.cfg.presets:
            self.state.use_preset(preset)
            for role in ("lead", "build", "review", "compact"):
                with self.subTest(preset=preset, role=role):
                    self.assertNotIn("gemma", self.resolve(role).candidates)
            self.assertEqual(self.resolve("quick").candidates, ["gemma", "nemotron", "inkling"])
        self.state.set_role("quick", "inkling")
        self.assertEqual(self.resolve("quick").candidates, ["inkling", "nemotron", "gemma"])

    def test_nobody_stands_in_for_the_reviewer(self) -> None:
        self.break_model("inkling")
        self.assertEqual(self.resolve("review").candidates, ["inkling"])
        self.state.use_preset("no-inkling")
        self.assertEqual(self.resolve("review").candidates, ["nemotron"])

    def test_empty_fallback_leaves_only_the_assigned_model(self) -> None:
        self.cfg = make_config(fallback=[])
        self.break_model("inkling")
        self.assertEqual(self.resolve("lead").candidates, ["inkling"])

    def test_direct_name_survives_preset_change(self) -> None:
        self.state.use_preset("nemotron")
        self.assertEqual(self.resolve("inkling").candidates, ["inkling"])
        self.assertEqual(self.resolve("lead").candidates, ["nemotron", "inkling"])

    def test_role_change_applies_to_the_next_call(self) -> None:
        self.state.set_role("quick", "inkling")
        self.assertEqual(self.resolve("quick").candidates, ["inkling", "nemotron", "gemma"])

    def test_cooling_models_go_last_but_stay(self) -> None:
        self.break_model("gemma")
        self.assertEqual(self.resolve("quick").candidates, ["nemotron", "inkling", "gemma"])
        self.assertEqual(self.resolve("gemma").candidates, ["gemma"])
        self.assertEqual(self.resolve("quick", now=60.0).candidates, ["gemma", "nemotron", "inkling"])
        self.break_model("nemotron")
        self.break_model("inkling")
        self.assertEqual(self.resolve("quick").candidates, ["gemma", "nemotron", "inkling"])

    def test_claude_names_map_to_roles(self) -> None:
        for name, role in (
            ("claude-haiku-4-5-20251001", "quick"),
            ("claude-opus-5-5", "lead"),
            ("claude-fable-5-2[1m]", "lead"),
            ("claude-sonnet-5", "build"),
            ("claude-3-5-haiku-latest", "quick"),
            ("claude-something-new", "build"),
        ):
            with self.subTest(name=name):
                route = self.resolve(name)
                self.assertEqual((route.requested, route.role), (name, role))
                self.assertEqual(route.candidates, self.resolve(role).candidates)

    def test_unknown_name_lists_the_usable_ones(self) -> None:
        with self.assertRaises(UnknownModel) as ctx:
            self.resolve("gpt-9")
        for name in ("gpt-9", "lead", "build", "quick", "review", "nemotron", "gemma", "inkling"):
            self.assertIn(name, str(ctx.exception))
        self.assertRegex(str(ctx.exception), "[가-힣]")

    def test_names(self) -> None:
        self.assertEqual(
            NAMES(self.cfg), ["lead", "build", "quick", "review", "compact", "nemotron", "gemma", "inkling"]
        )


if __name__ == "__main__":
    unittest.main()
