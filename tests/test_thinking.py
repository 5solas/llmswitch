"""Tests for writing the configured thinking level into request bodies."""

from __future__ import annotations

import copy
import unittest
from pathlib import Path
from typing import Any

from llmswitch.config import load_config
from llmswitch.thinking import apply_anthropic, apply_openai
from tests.routing_helpers import make_spec

EXAMPLE = Path(__file__).resolve().parent.parent / "config.example.toml"
EFFORT = make_spec(thinking="high")
TEMPLATE = make_spec(thinking="high", thinking_style="template")


class TestOpenAI(unittest.TestCase):
    def test_thinking_off_per_style(self) -> None:
        self.assertEqual(apply_openai({"model": "m"}, EFFORT, "off"), {"model": "m", "reasoning_effort": "none"})
        self.assertEqual(
            apply_openai({"model": "m"}, TEMPLATE, "off"),
            {"model": "m", "chat_template_kwargs": {"enable_thinking": False}},
        )

    def test_levels_per_style(self) -> None:
        for level in ("low", "medium", "high"):
            with self.subTest(level=level):
                self.assertEqual(apply_openai({}, EFFORT, level), {"reasoning_effort": level})
                kwargs = {"enable_thinking": True} | ({"medium_effort": True} if level == "medium" else {})
                self.assertEqual(apply_openai({}, TEMPLATE, level), {"chat_template_kwargs": kwargs})

    def test_example_uses_the_form_each_model_obeys(self) -> None:
        """Measured on DeepInfra: docs/research/2026-12-22-thinking-levels.md."""
        models = load_config(EXAMPLE).models
        self.assertEqual(
            apply_openai({}, models["nemotron"], "medium"),
            {"chat_template_kwargs": {"enable_thinking": True, "medium_effort": True}},
        )
        self.assertEqual(apply_openai({}, models["inkling"], "low"), {"reasoning_effort": "low"})

    def test_level_defaults_to_the_model_setting(self) -> None:
        self.assertEqual(apply_openai({}, make_spec(thinking="low")), {"reasoning_effort": "low"})
        self.assertEqual(apply_openai({}, make_spec(thinking="off")), {"reasoning_effort": "none"})

    def test_default_leaves_the_body_alone(self) -> None:
        body = {"reasoning_effort": "low", "chat_template_kwargs": {"enable_thinking": True}}
        for spec in (make_spec(), make_spec(thinking_style="template")):
            out = apply_openai(body, spec)
            self.assertEqual(out, body)
            self.assertIsNot(out, body)

    def test_configured_level_replaces_what_the_tool_sent(self) -> None:
        kwargs = {"enable_thinking": True, "medium_effort": True, "x": 1}
        body = {"reasoning_effort": "low", "chat_template_kwargs": kwargs}
        self.assertEqual(
            apply_openai(body, TEMPLATE, "off"), {"chat_template_kwargs": {"enable_thinking": False, "x": 1}}
        )
        self.assertEqual(
            apply_openai(body, TEMPLATE, "high"), {"chat_template_kwargs": {"enable_thinking": True, "x": 1}}
        )
        self.assertEqual(
            apply_openai(body, EFFORT, "off"), {"reasoning_effort": "none", "chat_template_kwargs": {"x": 1}}
        )
        self.assertEqual(
            apply_openai({"chat_template_kwargs": {"enable_thinking": True}}, EFFORT, "off"),
            {"reasoning_effort": "none"},
        )


class TestAnthropic(unittest.TestCase):
    def test_off_disables_and_drops_effort(self) -> None:
        body = {"thinking": {"type": "adaptive"}, "output_config": {"effort": "high", "format": {"type": "text"}}}
        for spec in (EFFORT, TEMPLATE):
            self.assertEqual(
                apply_anthropic(body, spec, "off"),
                {"thinking": {"type": "disabled"}, "output_config": {"format": {"type": "text"}}},
            )
        self.assertEqual(
            apply_anthropic({"output_config": {"effort": "low"}}, EFFORT, "off"), {"thinking": {"type": "disabled"}}
        )

    def test_level_keeps_the_thinking_form_the_tool_sent(self) -> None:
        forms: list[dict[str, Any]] = [
            {"type": "adaptive"},
            {"type": "enabled", "budget_tokens": 2048},
            {"type": "disabled"},
        ]
        for form in forms:
            with self.subTest(form=form):
                body = {"thinking": form, "output_config": {"effort": "max", "format": {"type": "text"}}}
                self.assertEqual(
                    apply_anthropic(body, make_spec(thinking="medium")),
                    {"thinking": form, "output_config": {"effort": "medium", "format": {"type": "text"}}},
                )
        self.assertEqual(apply_anthropic({}, EFFORT), {"output_config": {"effort": "high"}})

    def test_default_leaves_the_body_alone(self) -> None:
        body = {"thinking": {"type": "adaptive"}, "output_config": {"effort": "max"}}
        out = apply_anthropic(body, make_spec())
        self.assertEqual(out, body)
        self.assertIsNot(out, body)


class TestInputsUntouched(unittest.TestCase):
    def test_no_call_changes_its_input(self) -> None:
        body = {
            "reasoning_effort": "low",
            "chat_template_kwargs": {"enable_thinking": True, "x": 1},
            "thinking": {"type": "enabled", "budget_tokens": 1},
            "output_config": {"effort": "low", "x": 1},
        }
        before = copy.deepcopy(body)
        for level in ("off", "low", "medium", "high", "default"):
            for spec in (EFFORT, TEMPLATE):
                apply_openai(body, spec, level)
                apply_anthropic(body, spec, level)
        self.assertEqual(body, before)


if __name__ == "__main__":
    unittest.main()
