"""What the installed settings of the tools look like next to config.toml."""

from __future__ import annotations

import json
import os
import shutil
import unittest
from dataclasses import replace
from pathlib import Path
from unittest import mock

from llmswitch import winenv
from llmswitch.config import Config
from llmswitch.errors import InstallError
from llmswitch.install import apply as installer
from llmswitch.install import drift
from llmswitch.install.originals import INDEX, UnreadableRecord, originals_dir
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

    def test_outdated_is_the_comparison_of_look_for_the_tools_in_the_record(self) -> None:
        self.assertEqual(drift.outdated(self.cfg, ["omo"]), {})  # nothing installed yet
        self.install()
        self.assertEqual(drift.outdated(self.cfg, ["omo", "claude"]), {"omo": False, "claude": False})
        self.assertEqual(drift.outdated(self.changed(), ["omo", "claude"]), {"omo": True, "claude": True})
        (originals_dir() / INDEX).write_text("{broken", encoding="utf-8")
        with self.assertRaises(UnreadableRecord):
            drift.outdated(self.cfg, ["omo"])

    def test_hermes_is_read_but_not_started(self) -> None:
        self.run_command.hermes_missing = False
        self.install()
        found = self.look()
        self.assertIn("hermes", {route["tool"] for route in found.routes})
        self.assertEqual(found.warnings, [])

    def test_hermes_with_other_lengths_asks_for_an_install(self) -> None:
        self.run_command.hermes_missing = False
        self.install()
        models = self.cfg.models | {"gemma": replace(self.cfg.models["gemma"], context=100000)}
        (warning,) = self.look(replace(self.cfg, models=models)).warnings
        self.assertIn("Hermes", warning)
        # As left by a version of this program without the role "compact".
        del self.run_command.settings["auxiliary"]["compression"]["context_length"]
        self.run_command._write()
        (warning,) = self.look().warnings
        self.assertIn("Hermes", warning)
        self.assertNotIn("omo", warning)

    def test_hermes_that_would_give_up_before_the_relay_asks_for_an_install(self) -> None:
        self.run_command.hermes_missing = False
        self.install()
        (warning,) = self.look(replace(self.cfg, total_wait_s=600)).warnings
        self.assertIn("Hermes", warning)

    def test_hermes_that_was_removed_asks_for_nothing(self) -> None:
        self.run_command.hermes_missing = False
        self.install()
        (self.run_command.folder / "config.yaml").unlink()
        self.assertEqual(self.look().warnings, [])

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

    def test_a_failing_build_does_not_hide_the_others(self) -> None:
        self.install()
        for error in (ValueError("sk-very-secret-value"), InstallError("secret text"), OSError("secret text")):
            with self.subTest(error=error), mock.patch("llmswitch.tools.omp.build", side_effect=error):
                found = self.look(self.changed())
                unchecked, old = found.warnings
                self.assertIn("확인하지 못", unchecked)
                self.assertIn("omp", unchecked)
                self.assertIn("llm install --dry-run", unchecked)
                self.assertNotIn("secret", str(found))
                self.assertIn("omo", old)
                self.assertIn("Claude Code", old)
                self.assertNotIn("omp", old)
                self.assertTrue([route for route in found.routes if route["tool"] == "omp"])

    def test_bypass_is_named_without_the_install_record(self) -> None:
        self.install()
        self.change_omo_address()
        (originals_dir() / INDEX).write_text("{broken", encoding="utf-8")
        found = self.look()
        bypass, record = found.warnings
        self.assertIn("omo", bypass)
        self.assertIn("중계기를 거치지 않", bypass)
        self.assertNotIn("llm install", bypass)  # which stops as long as the record is damaged
        self.assertIn(str(originals_dir() / INDEX), record)
        self.assertIn(False, [route["ok"] for route in found.routes])

    def test_unreadable_install_record_alone_is_one_warning(self) -> None:
        self.install()
        (originals_dir() / INDEX).write_text("{broken", encoding="utf-8")
        (warning,) = self.look(self.changed()).warnings
        self.assertIn("설치 기록", warning)

    def test_the_step_for_a_damaged_record_works(self) -> None:
        self.install()
        (originals_dir() / INDEX).write_text("{broken", encoding="utf-8")
        (warning,) = self.look().warnings
        self.assertIn("손상", warning)
        self.assertNotIn("닫으세요", warning)  # no program holds it open
        self.assertIn("originals-old", warning)
        with self.assertRaises(InstallError) as caught:
            self.install()
        self.assertIn("originals-old", str(caught.exception))
        originals_dir().rename(originals_dir().with_name("originals-old"))
        self.install()
        self.assertEqual(self.look().warnings, [])

    def damaged_message(self) -> str:
        self.install()
        (originals_dir() / INDEX).write_text("{broken", encoding="utf-8")
        (warning,) = self.look().warnings
        return warning

    def test_the_oldest_install_folder_that_is_not_kept_is_named(self) -> None:
        backups = originals_dir().parent
        backups.mkdir(parents=True)
        for name in ("20240101-000000-install", "20250101-000000-edited-after-install"):
            (backups / name).mkdir()
        (backups / "20240101-000000-install" / "kept").touch()
        for name in ("20260101-000000-install-100", "20260101-000000-install-99"):
            (backups / name).mkdir()
        (backups / "20260101-000000-install" / "kept").parent.mkdir()
        (backups / "20260101-000000-install" / "kept").touch()
        warning = self.damaged_message()
        self.assertIn(str(backups / "20260101-000000-install-99"), warning)
        for other in ("20240101", "20250101", "install-100"):
            self.assertNotIn(other, warning)
        self.assertIn("복사", warning)

    def test_without_an_install_folder_the_message_names_none(self) -> None:
        self.install()
        for folder in originals_dir().parent.iterdir():
            if folder.name != originals_dir().name:
                shutil.rmtree(folder)
        (originals_dir() / INDEX).write_text("{broken", encoding="utf-8")
        (warning,) = self.look().warnings
        self.assertNotIn("복사", warning)
        self.assertIn("originals-old", warning)

    def test_a_record_that_cannot_be_opened_is_not_called_damaged(self) -> None:
        self.install()
        (originals_dir() / INDEX).unlink()
        (originals_dir() / INDEX).mkdir()
        (warning,) = self.look().warnings
        self.assertIn("닫고", warning)
        self.assertNotIn("손상", warning)
        self.assertNotIn("originals-old", warning)

    def change_omo_address(self) -> None:
        path = self.home / ".omo" / "agent" / "models.json"
        text = path.read_text(encoding="utf-8").replace("http://127.0.0.1:8791/omo/v1", "https://api.example.com/v1")
        path.write_text(text, encoding="utf-8")

    def test_bypass_is_named(self) -> None:
        self.install()
        self.change_omo_address()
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

    def address(self, name: str, platform: str = "win32") -> tuple[list[bool], list[str]]:
        """What is shown about one address variable: ``ok`` of its routes, and the warnings that name it."""
        with mock.patch("sys.platform", platform):
            found = self.look()
        return [r["ok"] for r in found.routes if r["item"] == name], [w for w in found.warnings if name in w]

    def test_saved_address_variable(self) -> None:
        self.saved = {"ANTHROPIC_BASE_URL": "http://127.0.0.1:8791/claude"}
        self.assertEqual(self.address("ANTHROPIC_BASE_URL"), ([True], []))
        self.saved = {"ANTHROPIC_BASE_URL": "https://api.example.com/v1"}
        ok, (warning,) = self.address("ANTHROPIC_BASE_URL")
        self.assertEqual(ok, [False])
        self.assertIn("새 터미널에서 llm check", warning)  # an old one may still hold another value
        self.assertNotIn("example.com", warning)

    def test_address_only_the_relay_still_holds(self) -> None:
        # The user has deleted the saved variable; a running relay keeps what it was started with.
        with mock.patch.dict(os.environ, {"OPENAI_BASE_URL": "https://api.example.com/v1"}):
            self.assertEqual(self.address("OPENAI_BASE_URL"), ([], []))

    def test_foreign_address_saved_after_the_relay_started(self) -> None:
        self.saved = {"OPENAI_BASE_URL": "https://api.example.com/v1"}
        with mock.patch.dict(os.environ, {"OPENAI_BASE_URL": "http://127.0.0.1:8791/omo/v1"}):
            ok, warnings = self.address("OPENAI_BASE_URL")
        self.assertEqual((ok, len(warnings)), ([False], 1))

    def test_address_variable_without_a_registry(self) -> None:
        with mock.patch.dict(os.environ, {"OPENAI_BASE_URL": "http://127.0.0.1:9"}):
            ok, warnings = self.address("OPENAI_BASE_URL", platform="linux")
        self.assertEqual((ok, len(warnings)), ([False], 1))

    def test_after_restore_it_is_as_before(self) -> None:
        self.install()
        installer.restore(run=self.run_command, say=lambda text: None)
        (warning,) = self.look().warnings
        self.assertIn("llm install", warning)


if __name__ == "__main__":
    unittest.main()
