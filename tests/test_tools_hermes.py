"""The Hermes settings: the verified calls, where they go, and the routes read back from config.yaml."""

from __future__ import annotations

import os
import unittest
from pathlib import Path
from unittest import mock

from llmswitch.config import HOME_ENV, advertised_context
from llmswitch.contracts import ProcResult
from llmswitch.errors import InstallError
from llmswitch.install import apply as installer
from llmswitch.install.apply import KIND_FILE, KIND_HERMES, Change
from llmswitch.install.hermesset import format_value
from llmswitch.install.originals import INDEX, originals_dir
from llmswitch.tools import hermes
from tests.fakes.fake_hermes import FakeCommands
from tests.helpers import example_config, temporary_home

SAMPLE = Path(__file__).resolve().parent.parent / "docs" / "verified" / "samples" / "hermes-config-calls.txt"
SAMPLE_CONTEXT = "232653"  # what the sample run used
EXTRA = "auxiliary.vision.timeout"  # not in the sample; docs/verified/hermes.md, section Timeouts


class HermesCase(unittest.TestCase):
    def setUp(self) -> None:
        context = temporary_home()
        self.home = context.__enter__()
        self.addCleanup(context.__exit__, None, None, None)
        self.cfg = example_config()
        self.run_command = FakeCommands(self.home / "AppData" / "Local" / "hermes")

    def build(self) -> list[Change]:
        return hermes.build(self.cfg, self.home, run=self.run_command)


class TestBuild(HermesCase):
    def settings_change(self) -> Change:
        (change,) = [change for change in self.build() if change.kind == KIND_HERMES]
        return change

    def test_calls_are_the_verified_ones_in_their_order(self) -> None:
        sample = [line.split()[2:] for line in SAMPLE.read_text(encoding="utf-8").splitlines() if line[:6] == "hermes"]
        context = str(advertised_context(self.cfg))
        sets = [(call[1], call[2].replace(SAMPLE_CONTEXT, context)) for call in sample if call[0] == "set"]
        change = self.settings_change()
        ours = [(setting.key, format_value(setting.value)) for setting in change.settings]
        self.assertEqual([pair for pair in ours if pair[0] != EXTRA], sets)
        self.assertEqual(change.unset, [call[1] for call in sample if call[0] == "unset"])
        self.assertEqual(change.keys, [key for key, _ in ours] + change.unset)

    def test_vision_waits_longer_than_the_relay(self) -> None:
        values = {setting.key: setting.value for setting in self.settings_change().settings}
        self.assertEqual(self.cfg.total_wait_s, 240)
        self.assertEqual(values[EXTRA], 260)

    def test_no_key_is_set(self) -> None:
        self.assertFalse([s.key for s in self.settings_change().settings if "key" in s.key or "token" in s.key])

    def test_writes_where_hermes_says_its_settings_are(self) -> None:
        self.run_command.folder = self.home / "elsewhere" / "profile"
        paths = {change.kind: change.path for change in self.build()}
        self.assertEqual(paths[KIND_HERMES], self.home / "elsewhere" / "profile" / "config.yaml")
        self.assertEqual(paths[KIND_FILE], self.home / "elsewhere" / "profile" / "skills" / "delegate-cli" / "SKILL.md")

    def test_a_replaced_home_never_reaches_the_real_hermes_folder(self) -> None:
        with mock.patch.dict(os.environ, {"HERMES_HOME": "C:/real/hermes"}):
            self.build()
        env = self.run_command.envs[0]
        assert env is not None
        self.assertTrue(Path(env["HERMES_HOME"]).is_relative_to(self.home))

    def test_the_users_own_environment_is_left_to_hermes(self) -> None:
        with mock.patch.dict(os.environ):
            del os.environ[HOME_ENV]
            self.build()
        self.assertIsNone(self.run_command.envs[0])

    def test_strange_answer_about_the_folder_is_an_error(self) -> None:
        for answer in (
            ProcResult([], 1, "", "boom", 0.0),
            ProcResult([], 0, "", "", 0.0),
            ProcResult([], 0, "not a path\n", "", 0.0),
            ProcResult([], None, "", "", 30.0, timed_out=True),
        ):
            with self.subTest(answer=answer), self.assertRaises(InstallError):
                hermes.build(self.cfg, self.home, run=lambda cmd, answer=answer, **_: answer)

    def test_tells_to_start_a_new_session(self) -> None:
        self.assertIn("새 대화", "\n".join(self.settings_change().notes))


class TestRoutes(HermesCase):
    def routes(self, text: str) -> dict[str, bool]:
        path = self.run_command.config
        if os.name != "nt":
            path = self.home / ".hermes" / "config.yaml"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
        return dict(hermes.routes(self.cfg, self.home))

    def test_nothing_installed_gives_no_routes(self) -> None:
        self.assertEqual(hermes.routes(self.cfg, self.home), [])

    def test_without_a_readable_install_record_the_usual_place_is_read(self) -> None:
        index = originals_dir() / INDEX
        index.parent.mkdir(parents=True)
        index.write_text("{broken", encoding="utf-8")
        self.assertEqual(hermes.routes(self.cfg, self.home), [])
        self.assertIn(False, self.routes("model:\n  provider: openrouter\n").values())

    def test_after_install_every_route_uses_the_relay(self) -> None:
        self.run_command.folder = self.home / "moved"  # found again through the record of the install
        installer.apply(self.build(), run=self.run_command, say=lambda line: None)
        routes = dict(hermes.routes(self.cfg, self.home))
        for item in ("model.base_url", "model.default", "delegation.model", "auxiliary.review.model"):
            self.assertIs(routes[item], True, item)
        self.assertEqual([item for item, ok in routes.items() if not ok], [])

    def test_direct_addresses_and_providers_are_found(self) -> None:
        routes = self.routes(
            "# comment: with colon\n"
            "model:\n"
            '  base_url: "http://127.0.0.1:8791/hermes/v1"  # relay\n'
            "  provider: custom\n"
            "  default: lead\n"
            "delegation:\n"
            "  model: build\n"
            "  base_url: https://api.deepinfra.com/v1/openai\n"
            "auxiliary:\n"
            "  vision:\n"
            "    provider: auto\n"
            "  compression:\n"
            "    provider: openrouter\n"
            "    model: some/model\n"
            "  approval: {provider: openrouter, model: x}\n"
            "fallback_providers:\n"
            "- provider: openrouter\n"
            "  model: a/b\n"
            "- provider: custom\n"
            "  base_url: 'http://127.0.0.1:8791/hermes/v1'\n"
            "custom_providers: []\n"
            "tts:\n"
            "  provider: edge\n"
            "notes: |\n"
            "  model:\n"
            "    base_url: https://example.com\n"
        )
        self.assertEqual(
            routes,
            {
                "model.base_url": True,
                "model.provider": True,
                "model.default": True,
                "delegation.model": False,
                "delegation.base_url": False,
                "auxiliary.vision.provider": True,
                "auxiliary.compression.provider": False,
                "auxiliary.compression.model": False,
                "auxiliary.approval": False,
                "fallback_providers.0.provider": False,
                "fallback_providers.0.model": False,
                "fallback_providers.1.provider": True,
                "fallback_providers.1.base_url": True,
            },
        )

    def test_auto_follows_the_main_model_and_a_missing_main_model_is_not_the_relay(self) -> None:
        self.assertEqual(
            self.routes("model:\n  provider: openrouter\nauxiliary:\n  vision:\n    provider: auto\n"),
            {"model.provider": False, "auxiliary.vision.provider": False},
        )
        self.assertEqual(self.routes("display:\n  skin: x\n"), {"model.base_url": False})

    def test_names_without_a_block_and_scheduled_jobs(self) -> None:
        relay = "model:\n  base_url: http://127.0.0.1:8791/hermes/v1\n"
        routes = self.routes(relay + "fallback_model: openrouter/x\ncron:\n  provider: chronos\n  model: quick\n")
        self.assertEqual(routes, {"model.base_url": True, "fallback_model": False, "cron.model": True})
        routes = self.routes(relay + "cron:\n  model: a/b\n  model_provider: openrouter\n")
        self.assertEqual(routes, {"model.base_url": True, "cron.model": False, "cron.model_provider": False})

    def test_other_ports_and_tools_are_not_our_route(self) -> None:
        for address in ("http://127.0.0.1:8000/hermes/v1", "http://127.0.0.1:8791/omo/v1", "http://127.0.0.1:8791x/"):
            with self.subTest(address=address):
                self.assertIs(self.routes("model:\n  base_url: %s\n" % address)["model.base_url"], False)


if __name__ == "__main__":
    unittest.main()
