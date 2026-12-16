"""What the installed settings of the tools look like next to config.toml."""

from __future__ import annotations

import json
import os
import unittest
from dataclasses import replace
from pathlib import Path
from unittest import mock

from llmswitch import winenv
from llmswitch.config import Config
from llmswitch.install import apply as installer
from llmswitch.install import drift
from tests.fakes.fake_hermes import FakeCommands
from tests.helpers import example_config, temporary_home


class TestDrift(unittest.TestCase):
    def setUp(self) -> None:
        self.home = self.enterContext(temporary_home(PATH="", OPENAI_BASE_URL="", ANTHROPIC_BASE_URL=""))
        self.saved: dict[str, str] = {}
        self.enterContext(mock.patch.object(winenv, "stored_env", lambda name: self.saved.get(name, "")))
        self.run_command = FakeCommands(self.home / "AppData" / "Local" / "hermes")
        self.run_command.hermes_missing = True
        self.cfg = example_config()

    def install(self) -> None:
        changes = installer.plan(self.cfg, run=self.run_command)
        installer.apply(changes, run=self.run_command, say=lambda text: None)

    def look(self, cfg: Config | None = None) -> drift.Drift:
        self.run_command.calls.clear()
        # Asking Hermes where its settings are starts a program, which takes seconds.
        with mock.patch("llmswitch.tools.hermes.build", side_effect=AssertionError("no program may be started")):
            return drift.look(cfg or self.cfg)

    def changed(self) -> Config:
        """A config whose shorter context every tool has to know."""
        models = {name: replace(spec, context=200000) for name, spec in self.cfg.models.items()}
        return replace(self.cfg, models=models)

    def test_before_the_first_install(self) -> None:
        path = self.home / ".omo" / "agent" / "settings.json"
        path.parent.mkdir(parents=True)
        path.write_text('{"defaultProvider": "deepinfra", "defaultModel": "x"}', encoding="utf-8")
        found = self.look()
        self.assertEqual(len(found.warnings), 1)
        self.assertIn("llm install", found.warnings[0])
        self.assertIn(False, [route["ok"] for route in found.routes])

    def test_quiet_right_after_the_install(self) -> None:
        self.install()
        found = self.look()
        self.assertEqual(found.warnings, [])
        self.assertEqual({route["tool"] for route in found.routes}, {"omo", "opencode", "omp", "claude"})
        self.assertEqual([route for route in found.routes if not route["ok"]], [])

    def test_hermes_is_read_but_not_started(self) -> None:
        self.run_command.hermes_missing = False
        self.install()
        found = self.look(self.changed())
        self.assertIn("hermes", {route["tool"] for route in found.routes})
        self.assertNotIn("Hermes", found.warnings[-1])

    def test_changed_config_asks_for_an_install(self) -> None:
        self.install()
        (warning,) = self.look(self.changed()).warnings
        self.assertIn("llm install", warning)
        for title in ("omo", "opencode2", "omp", "Claude Code"):
            self.assertIn(title, warning)

    def test_other_layout_or_python_is_no_change(self) -> None:
        self.install()
        path = self.home / ".omo" / "agent" / "settings.json"
        data = json.loads(path.read_text(encoding="utf-8"))
        path.write_text(json.dumps(data | {"lastSeenVersion": "9"}, indent=7), encoding="utf-8")  # omo writes it too
        with mock.patch("sys.executable", str(Path("C:/other/pythonw.exe"))):  # what the hidden relay runs with
            self.assertEqual(self.look().warnings, [])

    def test_bypass_is_named(self) -> None:
        self.install()
        path = self.home / ".omo" / "agent" / "models.json"
        text = path.read_text(encoding="utf-8").replace("http://127.0.0.1:8791/omo/v1", "https://api.example.com/v1")
        path.write_text(text, encoding="utf-8")
        found = self.look()
        (warning,) = found.warnings
        self.assertIn("omo", warning)
        self.assertIn("중계기를 거치지 않", warning)
        self.assertIn("llm install", warning)
        self.assertTrue([route for route in found.routes if route["tool"] == "omo" and not route["ok"]])

    def test_unreadable_settings_do_not_stop_the_others(self) -> None:
        self.install()
        (self.home / ".omo" / "agent" / "models.json").write_text("{broken", encoding="utf-8")
        found = self.look()
        self.assertTrue([route for route in found.routes if route["tool"] == "omo" and not route["ok"]])
        self.assertTrue([route for route in found.routes if route["tool"] == "omp" and route["ok"]])

    def test_address_variables(self) -> None:
        self.install()
        for value, ok in (("https://api.example.com/v1", False), ("http://127.0.0.1:8791/claude", True)):
            with self.subTest(value=value):
                self.saved = {"ANTHROPIC_BASE_URL": value}
                found = self.look()
                self.assertEqual([r["ok"] for r in found.routes if r["item"] == "ANTHROPIC_BASE_URL"], [ok])
                self.assertEqual(len(found.warnings), 0 if ok else 1)
                self.assertNotIn("example.com", "".join(found.warnings))
        self.saved = {}
        with mock.patch.dict(os.environ, {"OPENAI_BASE_URL": "http://127.0.0.1:9"}):
            self.assertEqual(len(self.look().warnings), 1)

    def test_after_restore_it_is_as_before(self) -> None:
        self.install()
        installer.restore(run=self.run_command, say=lambda text: None)
        (warning,) = self.look().warnings
        self.assertIn("llm install", warning)


if __name__ == "__main__":
    unittest.main()
