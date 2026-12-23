"""Settings written for opencode 2, and the search for settings that go around the relay."""

from __future__ import annotations

import json
from typing import Any

from llmswitch.install import jsonc
from llmswitch.tools.opencode import POLICIES, build, routes
from tests.tool_settings import LENGTHS, SAMPLES, ToolSettingsCase

MAIN = ".config/opencode/opencode.jsonc"
EXTRA = ".config/opencode/opencode.json"


class OpencodeCase(ToolSettingsCase):
    def put_user_files(self) -> None:
        self.put_fixture(MAIN, "opencode/opencode.jsonc")
        self.put_fixture(EXTRA, "opencode/opencode.json")

    def installed(self, name: str) -> dict[str, Any]:
        return json.loads((self.home / name).read_text("utf-8"))


class BuildTests(OpencodeCase):
    def test_empty_home_gets_the_verified_sample(self) -> None:
        self.install(build)
        sample = jsonc.loads((SAMPLES / "opencode.jsonc").read_text("utf-8"))
        main = self.installed(MAIN)
        sample_models = sample["providers"]["llmswitch"].pop("models")
        models = main["providers"]["llmswitch"].pop("models")
        self.assertEqual(main, sample)
        self.assertEqual(list(models), ["lead", "build", "quick", "review", "compact", "nemotron", "gemma", "inkling"])
        for name, model in sample_models.items():
            self.assertEqual(models[name], model)
        self.assertEqual({name: model["limit"]["context"] for name, model in models.items()}, LENGTHS)
        self.assertEqual(
            self.installed(EXTRA), {"$schema": "https://opencode.ai/config.json", "policies": sample["policies"]}
        )

    def test_the_file_that_only_shuts_others_out_is_written_first(self) -> None:
        names = [change.path.name for change in build(self.cfg, self.home)]
        self.assertEqual(names, ["opencode.json", "opencode.jsonc"])

    def test_old_settings_leave_both_files_and_the_rest_is_kept(self) -> None:
        self.put_user_files()
        self.install(build)
        main, extra = self.installed(MAIN), self.installed(EXTRA)
        self.assertEqual(extra["agent"], {"title": {"temperature": 0.1}})
        self.assertEqual(extra["instructions"], ["docs/rules.md"])
        self.assertEqual(sorted(extra), ["$schema", "agent", "instructions", "policies"])
        self.assertEqual(main["theme"], "tokyonight")
        self.assertEqual(main["plugins"], ["herdr-opencode", "./plugins/notify.js"])
        self.assertEqual(main["mcp"]["docs"]["headers"], {"Authorization": "{env:DOCS_TOKEN}"})
        self.assertEqual(main["instructions"], ["AGENTS.md"])
        self.assertEqual(list(main["providers"]), ["llmswitch"])
        self.assertEqual(main["agents"]["build"], {"model": "llmswitch/build", "system": "Be brief."})
        self.assertEqual(main["agents"]["docs"], {"mode": "subagent", "description": "Writes docs."})
        both = (self.home / MAIN).read_text("utf-8") + (self.home / EXTRA).read_text("utf-8")
        for gone in ("deepinfra", "FAKE-KEY", "openrouter"):
            self.assertNotIn(gone, both)

    def test_old_names_also_leave_the_main_file(self) -> None:
        self.put(MAIN, '{"provider": {"a": {}}, "small_model": "a/b", "model": "a/b", "enabled_providers": ["a"]}')
        main = self.install(build)["opencode.jsonc"]
        self.assertEqual(sorted(self.installed(MAIN)), ["$schema", "agents", "model", "policies", "providers"])
        self.assertIn(": provider, small_model, enabled_providers", main.notes[0])

    def test_own_policies_stay_before_ours(self) -> None:
        self.put_user_files()
        self.install(build)
        own = {"action": "tool.use", "resource": "shell:format *", "effect": "deny"}
        self.assertEqual(self.installed(MAIN)["policies"], [own, *POLICIES])

    def test_notes_and_keys(self) -> None:
        self.put_user_files()
        changes = {change.path.name: change for change in build(self.cfg, self.home)}
        main, extra = changes["opencode.jsonc"], changes["opencode.json"]
        self.assertIn("주석", " ".join(main.notes))
        self.assertNotIn("주석", " ".join(extra.notes))
        self.assertTrue(main.notes[-1].endswith(": opencode service restart"))
        self.assertIn("opencode service status", main.notes[-1])
        for name in ("provider", "small_model", "model", "agent.title.model"):
            self.assertIn(name, " ".join(extra.notes))
            self.assertIn(name, extra.keys)
        self.assertIn("providers.openrouter", main.keys)
        self.assertNotIn("theme", main.keys)
        self.assertNotIn("FAKE-KEY", "".join(extra.notes + extra.keys))

    def test_building_again_changes_nothing(self) -> None:
        self.put_user_files()
        self.assert_idempotent(build)

    def test_broken_files_are_refused(self) -> None:
        self.assert_refuses(build, EXTRA, b'{"provider": {"x": "FAKE-KEY')
        self.put(EXTRA, "{}")
        for content in (b'{"agents": []}', b'{"providers": 1}', b'{"policies": {}}', b"{/* open", b"null"):
            with self.subTest(content=content):
                self.assert_refuses(build, MAIN, content)


class RoutesTests(OpencodeCase):
    def bypasses(self) -> list[str]:
        return [name for name, ok in routes(self.cfg, self.home) if not ok]

    def edit(self, name: str, change: dict[str, Any]) -> None:
        self.put(name, json.dumps(self.installed(name) | change))

    def test_nothing_installed(self) -> None:
        self.assertEqual(routes(self.cfg, self.home), [])

    def test_after_install_everything_goes_through_the_relay(self) -> None:
        self.put_user_files()
        self.install(build)
        found = dict(routes(self.cfg, self.home))
        self.assertEqual([name for name, ok in found.items() if not ok], [])
        for name in (
            "model",
            "providers.llmswitch.settings.baseURL",
            "providers.llmswitch.models.quick",
            "agents.reviewer.model",
            "policies.provider.use",
            "policies.provider.use (opencode.json)",
        ):
            self.assertIn(name, found)

    def test_before_install_both_files_and_old_names_are_listed(self) -> None:
        self.put_user_files()
        self.assertCountEqual(
            self.bypasses(),
            [
                "providers.openrouter.settings.baseURL",
                "policies.provider.use",
                "agents.build.model",
                "agents.docs.model",
                "provider.deepinfra.options.baseURL (opencode.json)",
                "policies.provider.use (opencode.json)",
                "model (opencode.json)",
                "small_model (opencode.json)",
                "agent.title.model (opencode.json)",
            ],
        )

    def test_leftovers_of_the_old_version(self) -> None:
        self.install(build)
        self.edit(EXTRA, {"provider": {"deepinfra": {}}, "mode": {"plan": {"model": "deepinfra/a/b"}}})
        self.assertEqual(self.bypasses(), ["provider.deepinfra (opencode.json)", "mode.plan.model (opencode.json)"])

    def test_a_changed_address_in_either_file_takes_every_model_with_it(self) -> None:
        self.install(build)
        self.edit(EXTRA, {"providers": {"llmswitch": {"settings": {"baseURL": "{env:ELSEWHERE}"}}}})
        self.assertIn("providers.llmswitch.settings.baseURL (opencode.json)", self.bypasses())
        self.assertIn("agents.build.model", self.bypasses())

    def test_policies_that_let_others_in(self) -> None:
        deny, allow = POLICIES[:2]
        other = {"action": "provider.use", "resource": "opencode", "effect": "allow"}
        self.install(build)
        for policies, ok in (
            ([deny, allow], True),
            ([other, deny, allow], True),
            ([deny, allow, other], False),
            ([allow, deny], False),
            ([allow], False),
            ([], False),
            ("deny", False),
        ):
            with self.subTest(policies=policies):
                self.edit(MAIN, {"policies": policies})
                self.assertEqual(self.bypasses(), [] if ok else ["policies.provider.use"])

    def test_project_files_in_this_folder_and_above(self) -> None:
        self.install(build)
        near = self.put("work/project/.opencode/opencode.json", '{"agents": {"build": {"model": "opencode/free"}}}')
        above = self.put("work/opencode.jsonc", '{"model": "llmswitch/quick", "small_model": "a/b"}')
        top = self.put(".opencode/opencode.json", '{"model": "c/d"}')
        self.assertCountEqual(
            self.bypasses(), ["agents.build.model (%s)" % near, "small_model (%s)" % above, "model (%s)" % top]
        )

    def test_unreadable_file(self) -> None:
        self.install(build)
        self.put(MAIN, "{")
        self.assertIn("opencode.jsonc (읽을 수 없음)", self.bypasses())
