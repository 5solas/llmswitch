"""Tests for the list of routes: every tool's settings and the environment variables, in one place."""

from __future__ import annotations

import unittest
from unittest.mock import patch

from llmswitch.bypass import list_routes
from llmswitch.config import TOOLS, Config, home_dir
from llmswitch.errors import InstallError
from llmswitch.tools import omo, opencode, relay_url
from tests.helpers import temporary_home
from tests.routing_helpers import make_config
from tests.tool_settings import ToolSettingsCase

ENVIRONMENT = "환경 변수"
RELAYED_VARIABLES = [(ENVIRONMENT, "OPENAI_BASE_URL", True), (ENVIRONMENT, "ANTHROPIC_BASE_URL", True)]


def all_relayed(cfg: Config, tool: str) -> list[tuple[str, bool]]:
    return [("%s.model" % tool, True)]


class TestListRoutes(unittest.TestCase):
    def setUp(self) -> None:
        self.cfg = make_config()

    def test_every_tool_and_the_variables_in_order(self) -> None:
        wanted = [(tool, "%s.model" % tool, True) for tool in TOOLS] + RELAYED_VARIABLES
        self.assertEqual(list_routes(self.cfg, env={}, routes=all_relayed), wanted)

    def test_variables_count_whether_set_here_or_saved_in_windows(self) -> None:
        def variables(**options: object) -> dict[str, bool]:
            found = list_routes(self.cfg, routes=all_relayed, **options)  # ty: ignore[invalid-argument-type]
            return {item: ok for tool, item, ok in found if tool == ENVIRONMENT}

        away = "https://user:url-password@api.example/v1"
        self.assertEqual(variables(env={"OPENAI_BASE_URL": away})["OPENAI_BASE_URL"], False)
        saved = variables(env={}, stored=lambda name: away if name == "ANTHROPIC_BASE_URL" else "")
        self.assertEqual(saved, {"OPENAI_BASE_URL": True, "ANTHROPIC_BASE_URL": False})
        self.assertTrue(all(variables(env={"ANTHROPIC_BASE_URL": relay_url("claude")}).values()))
        relayed = {"ANTHROPIC_BASE_URL": relay_url("claude")}
        self.assertFalse(variables(env=relayed, stored=lambda name: away)["ANTHROPIC_BASE_URL"])
        self.assertNotIn("url-password", str(list_routes(self.cfg, env={"OPENAI_BASE_URL": away}, routes=all_relayed)))

    def test_settings_that_cannot_be_read_are_not_called_relayed(self) -> None:
        def routes(cfg: Config, tool: str) -> list[tuple[str, bool]]:
            if tool == "omo":
                raise InstallError("omo.jsonc를 읽을 수 없습니다.")
            if tool == "omp":
                raise ValueError("sk-very-secret-value")
            return all_relayed(cfg, tool)

        found = list_routes(self.cfg, env={}, routes=routes)
        self.assertEqual([tool for tool, _, ok in found if not ok], ["omo", "omp"])
        self.assertNotIn("sk-very-secret-value", str(found))
        self.assertIn(("claude", "claude.model", True), found)

    def test_every_tool_module_is_asked_with_the_home_folder(self) -> None:
        with temporary_home() as home, patch("llmswitch.tools.claude.routes", return_value=[("x", False)]) as routes:
            found = list_routes(self.cfg, env={})
            self.assertEqual(routes.call_args.args, (self.cfg, home))
        self.assertIn(("claude", "x", False), found)


class TestInstalledSettings(ToolSettingsCase):
    """With real files, as `llm install` writes them."""

    def test_address_changed_after_install_is_found(self) -> None:
        with patch.dict("os.environ", {"LLMSWITCH_HOME": str(self.home)}):
            self.assertEqual(home_dir(), self.home)
            self.install(omo.build)
            self.install(opencode.build)
            found = list_routes(self.cfg, env={})
            self.assertEqual([route for route in found if not route[2]], [])
            self.assertEqual({tool for tool, _, _ in found}, {"omo", "opencode", ENVIRONMENT})

            models = self.home / ".omo" / "agent" / "models.json"
            models.write_text(models.read_text("utf-8").replace(relay_url("omo"), "https://api.example/v1"), "utf-8")
            self.assertIn(("omo", "providers.llmswitch.baseUrl", False), list_routes(self.cfg, env={}))


if __name__ == "__main__":
    unittest.main()
