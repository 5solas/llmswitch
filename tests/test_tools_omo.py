"""Settings written for omo, and the search for settings that go around the relay."""

from __future__ import annotations

import json
from dataclasses import replace
from typing import Any

from llmswitch.install import jsonc
from llmswitch.tools.omo import MIGRATIONS, build, routes
from tests.routing_helpers import make_spec, without_inkling
from tests.tool_settings import LENGTHS, LONG, SAMPLES, SHORT, ToolSettingsCase

OMO = ".omo/omo.jsonc"
MODELS = ".omo/agent/models.json"
SETTINGS = ".omo/agent/settings.json"
URL = "http://127.0.0.1:8791/omo/v1"


class OmoCase(ToolSettingsCase):
    def put_user_files(self) -> None:
        self.put_fixture(OMO, "omo/omo.jsonc")
        self.put_fixture(MODELS, "omo/models.json")
        self.put_fixture(SETTINGS, "omo/settings.json")

    def installed(self, name: str) -> dict[str, Any]:
        return json.loads((self.home / name).read_text("utf-8"))


class BuildTests(OmoCase):
    def test_empty_home_gets_the_verified_sample(self) -> None:
        self.install(build)
        sample = jsonc.loads((SAMPLES / "omo.jsonc").read_text("utf-8"))
        del sample["memory"]  # shown there as an example of a user's own setting
        self.assertEqual(self.installed(OMO), sample)
        settings = self.installed(SETTINGS)
        for name in ("nemotron", "inkling"):  # called by their own names; the samples show the roles
            self.assertEqual(
                settings["compaction"]["modelOverrides"].pop("llmswitch/" + name), {"reserveTokens": 372733}
            )
        self.assertEqual(settings, jsonc.loads((SAMPLES / "agent/settings.json").read_text("utf-8")))
        provider = self.installed(MODELS)["providers"]["llmswitch"]
        wanted = jsonc.loads((SAMPLES / "agent/models.json").read_text("utf-8"))["providers"]["llmswitch"]
        models = {model["id"]: model for model in provider.pop("models")}
        sample_models = wanted.pop("models")
        self.assertEqual(provider, wanted)
        for model in sample_models:
            self.assertEqual(models[model["id"]], model)
        self.assertEqual({name: model["contextWindow"] for name, model in models.items()}, LENGTHS)

    def reserves(self) -> dict[str, Any]:
        """What is kept free for each name when omo shortens a conversation."""
        overrides = self.installed(SETTINGS)["compaction"]["modelOverrides"]
        return {name.removeprefix("llmswitch/"): value.get("reserveTokens") for name, value in overrides.items()}

    def test_shortening_starts_before_omo_would_drop_what_the_model_cannot_take(self) -> None:
        self.install(build)
        names = [name for name, length in LENGTHS.items() if length == LONG]  # the short ones start early enough
        # omo hands 60 % to the model that sums up and keeps the newest 20,000 tokens out of it: nothing is lost.
        self.assertEqual(self.reserves(), dict.fromkeys(names, LONG - LONG * 60 // 100 - 19_500))
        presets = {name: {**preset, "compact": "gemma"} for name, preset in self.cfg.presets.items()}
        self.cfg = replace(self.cfg, presets=presets)
        self.install(build)
        start = SHORT * 60 // 100 + 19_500
        self.assertEqual(self.reserves(), {name: LENGTHS[name] - start for name in names if name != "compact"})
        self.assert_idempotent(build)

    def test_short_models_keep_the_room_omo_needs_to_start(self) -> None:
        # Seen with omo 5.1.164: told 69,935 with 25,177 of them reserved, it refused to start.
        models = {name: replace(spec, context=90000) for name, spec in self.cfg.models.items()}
        self.cfg = replace(self.cfg, models=models)
        self.install(build)
        self.assertEqual(self.reserves(), {})
        models["nemotron"] = models["inkling"] = replace(models["nemotron"], context=1048576)
        presets = {name: {**preset, "compact": "gemma"} for name, preset in self.cfg.presets.items()}
        self.cfg = replace(self.cfg, models=models, presets=presets)
        self.install(build)
        self.assertEqual(self.reserves()["lead"], LONG - 16384 - 64_000)

    def test_long_answers_leave_room_before_the_shortening(self) -> None:
        """Seen with omo 5.1.164: 204800 with answers of 65536 was 16,227 tokens short, and it refused to start."""
        long = {name: replace(self.cfg.models[name], context=204800, output=65536) for name in ("nemotron", "inkling")}
        self.cfg = replace(self.cfg, models=self.cfg.models | long)
        self.install(build)
        self.assertEqual(self.reserves(), {})  # its usual start, 70 %, is early enough here
        long["inkling"] = replace(long["inkling"], context=1048576)  # called by its own name; "compact" is shorter
        self.cfg = replace(self.cfg, models=self.cfg.models | long)
        self.install(build)
        self.assertEqual(self.reserves(), {"inkling": 933888 - 65536 - 64_000})

    def test_own_settings_about_shortening_are_kept(self) -> None:
        own = {"keepRecentTokens": 9000, "model": "openai/x", "modelOverrides": {"a/b": {"reserveTokens": 7}}}
        own["modelOverrides"]["llmswitch/quick"] = {"reserveTokens": 5}  # from an earlier install
        self.put(SETTINGS, json.dumps({"compaction": own}))
        self.install(build)
        compaction = self.installed(SETTINGS)["compaction"]
        self.assertEqual((compaction["keepRecentTokens"], compaction["model"]), (9000, "llmswitch/compact"))
        self.assertEqual(compaction["modelOverrides"]["a/b"], {"reserveTokens": 7})
        self.assertNotIn("llmswitch/quick", compaction["modelOverrides"])
        self.assertEqual([name for name, ok in routes(self.cfg, self.home) if not ok], [])

    def test_every_name_of_the_relay_is_offered(self) -> None:
        presets = {**self.cfg.presets, "fast": {**self.cfg.presets["nemotron"], "lead": "small"}}
        models = {**self.cfg.models, "small": make_spec("small", output=4096)}
        self.cfg = replace(self.cfg, models=models, presets=presets)
        self.install(build)
        models = self.installed(MODELS)["providers"]["llmswitch"]["models"]
        answer = {model["id"]: model["maxTokens"] for model in models}
        self.assertEqual(list(answer), [*LENGTHS, "small"])
        # A preset can give "lead" to the model with the shortest answers.
        self.assertEqual((answer["lead"], answer["small"], answer["build"]), (4096, 4096, 16384))

    def test_old_models_are_replaced_whole_and_the_rest_is_kept(self) -> None:
        self.put_user_files()
        self.install(build)
        omo = self.installed(OMO)
        self.assertNotIn("models", omo)
        self.assertEqual(omo["agents"]["explore"], {"models": ["llmswitch/quick"]})
        self.assertEqual(omo["categories"]["writing"], {"models": ["llmswitch/quick"]})
        self.assertEqual(
            omo["task"],
            {"default_concurrency": 24, "global_concurrency": 24, "provider_concurrency": {"llmswitch": 24}},
        )
        self.assertEqual(
            omo["[opencode]"],
            {
                "background_task": {"defaultConcurrency": 24, "providerConcurrency": {"llmswitch": 24}},
                "experimental": {"aggressive_truncation": True, "task_system": True},
            },
        )
        self.assertEqual(omo["[native]"], {"telemetry": {"enabled": False}})
        self.assertEqual(omo["memory"], {"recall": {"category": "quick"}, "facts": {"debounce_settles": 4}})
        # omo would make the changes that are missing here to the file it finds, which already has them.
        self.assertEqual(omo["_migrations"], list(MIGRATIONS))
        settings = self.installed(SETTINGS)
        self.assertEqual(settings["defaultModel"], "build")
        self.assertEqual(settings["theme"], "dark")
        self.assertEqual(settings["shellPath"], "C:\\Tools\\bash.exe")
        self.assertEqual(settings["retry"], {"maxRetries": 5})
        self.assertNotIn("favoriteModels", settings)
        del omo["_migrations"]  # one is called "deepinfra-catalog-refresh"
        everything = json.dumps([omo, settings])
        self.assertNotIn("deepinfra", everything)
        self.assertNotIn("anthropic", everything)

    def test_other_providers_are_switched_off_without_their_keys(self) -> None:
        self.put_user_files()
        change = self.install(build)["models.json"]
        providers = self.installed(MODELS)["providers"]
        self.assertTrue(providers["deepinfra"]["disabled"])
        self.assertEqual(providers["deepinfra"]["apiKey"], "$DEEPINFRA_API_KEY")
        self.assertEqual(providers["deepinfra"]["models"][0]["id"], "zai-org/GLM-5.3")
        self.assertTrue(providers["other"]["disabled"])
        self.assertNotIn(b"FAKE-KEY", change.content or b"")
        self.assertIn("providers.other.apiKey", "".join(change.notes))
        self.assertNotIn("FAKE-KEY", "".join(change.notes + change.keys))

    def test_keys_name_what_changes_without_values(self) -> None:
        self.put_user_files()
        changes = {change.path.name: change for change in build(self.cfg, self.home)}
        self.assertIn("providers.llmswitch", changes["models.json"].keys)
        self.assertIn("providers.deepinfra.disabled", changes["models.json"].keys)
        self.assertIn("agents.explore.models", changes["omo.jsonc"].keys)
        self.assertIn("models", changes["omo.jsonc"].keys)
        self.assertNotIn("memory.recall.category", changes["omo.jsonc"].keys)
        self.assertNotIn("theme", changes["settings.json"].keys)

    def test_lost_comments_are_announced(self) -> None:
        self.put_user_files()
        notes = {change.path.name: " ".join(change.notes) for change in build(self.cfg, self.home)}
        self.assertIn("주석", notes["omo.jsonc"])
        self.assertNotIn("주석", notes["models.json"])  # "https://" is not a comment

    def test_removed_settings_are_announced(self) -> None:
        self.put_user_files()
        notes = {change.path.name: " ".join(change.notes) for change in build(self.cfg, self.home)}
        self.assertIn("[native].agents, memory.facts.model", notes["omo.jsonc"])
        self.assertIn("models, agents, categories, task", notes["omo.jsonc"])
        self.assertIn("favoriteModels, retry.fallbackChains", notes["settings.json"])

    def test_a_file_of_llmmanager_is_announced(self) -> None:
        self.put(OMO, "// llmmanager-fingerprint: 00ff\n{}")
        self.assertIn("llmmanager", " ".join(build(self.cfg, self.home)[2].notes))

    def test_building_again_changes_nothing(self) -> None:
        self.put_user_files()
        self.assert_idempotent(build)

    def test_building_writes_nothing(self) -> None:
        self.put_user_files()
        before = {path: path.read_bytes() for path in self.home.rglob("*") if path.is_file()}
        build(self.cfg, self.home)
        self.assertEqual({path: path.read_bytes() for path in self.home.rglob("*") if path.is_file()}, before)

    def test_broken_files_are_refused(self) -> None:
        for content in (
            b'{"agents": {"x": "FAKE-KEY"',
            b"",
            b"[]",
            b'{"a": NaN}',
            b'{"a": "\xff"}',
            b'{"a": "\\ud800"}',
        ):
            with self.subTest(content=content):
                self.assert_refuses(build, OMO, content)
        self.put(OMO, "{}")
        self.assert_refuses(build, MODELS, b'{"providers": ["FAKE-KEY"]}')

    def test_the_file_omo_prefers_is_the_one_edited(self) -> None:
        # omo.jsonc wins over omo.json, settings.jsonc over settings.json.
        self.put(".omo/omo.json", '{"memory": {"enabled": false}}')
        self.put(SETTINGS + "c", '{"theme": "light"}')
        changes = build(self.cfg, self.home)
        self.assertEqual([change.path.name for change in changes], ["models.json", "settings.jsonc", "omo.jsonc"])
        self.assertEqual(json.loads(changes[2].content or b"")["memory"], {"enabled": False})
        self.assertIn("omo.json", " ".join(changes[2].notes))


class RoutesTests(OmoCase):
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
            "providers.llmswitch.baseUrl",
            "providers.llmswitch.models.lead",
            "defaultProvider",
            "defaultModel",
            "model_profile",
            "model_profiles.llmswitch.models.0",
            "agents.omo-native-qa-executor.models.0",
            "categories.git.models.0",
        ):
            self.assertIn(name, found)

    def test_before_install_every_reference_is_listed(self) -> None:
        self.put_user_files()
        bypasses = self.bypasses()
        for name in (
            "providers.deepinfra.baseUrl",
            "defaultProvider",
            "defaultModel",
            "favoriteModels.0",
            "retry.fallbackChains.deepinfra/zai-org/GLM-5.3.0",
            "model_profile",
            "models.tier1-glm.model",
            "agents.explore.models.0",
            "agents.plan-consultant.models.1.model",
            "categories.writing.model",
            "memory.facts.model",
            "[native].agents.librarian.model",
        ):
            self.assertIn(name, bypasses)
        self.assertEqual(len(bypasses), len(routes(self.cfg, self.home)))

    def test_a_changed_address_takes_every_model_with_it(self) -> None:
        self.install(build)
        for address in ("https://api.example.com/v1", URL + "@example.com", "http://127.0.0.1:8790/omo/v1", 5, None):
            with self.subTest(address=address):
                providers = self.installed(MODELS)["providers"]
                providers["llmswitch"]["baseUrl"] = address
                self.edit(MODELS, {"providers": providers})
                self.assertIn("providers.llmswitch.baseUrl", self.bypasses())
                self.assertIn("agents.explore.models.0", self.bypasses())

    def test_unknown_and_unparseable_models(self) -> None:
        self.install(build)
        odd = ["llmswitch/nothing", "llmswitch", "build", "", 7, None, "llmswitch/build:high", "other/llmswitch/build"]
        self.edit(OMO, {"agents": {"explore": {"models": odd}}})
        self.assertEqual(self.bypasses(), ["agents.explore.models.%d" % index for index in (0, 1, 2, 3, 4, 5, 7)])

    def test_default_model_must_be_a_bare_known_name(self) -> None:
        self.install(build)
        for value in ("llmswitch/quick", "gpt", None, ["build"]):
            with self.subTest(value=value):
                self.edit(SETTINGS, {"defaultModel": value})
                self.assertEqual(self.bypasses(), ["defaultModel"])

    def test_profiles_that_replace_the_default_model(self) -> None:
        self.install(build)
        self.edit(OMO, {"model_profile": "daily-normal"})
        self.assertEqual(self.bypasses(), ["model_profile"])
        self.edit(OMO, {"model_profile": "llmswitch", "[native]": {"model_profile": "daily-normal"}})
        self.assertEqual(self.bypasses(), ["[native].model_profile"])
        own = {"model_profile": "x", "agents": {"a": {"model": "b/c"}}}
        self.edit(OMO, {"[native]": {}, "profiles": {"home": own}})
        self.assertCountEqual(self.bypasses(), ["profiles.home.model_profile", "profiles.home.agents.a.model"])
        self.install(build)
        self.assertEqual(self.bypasses(), [])

    def test_project_files_in_this_folder_and_above(self) -> None:
        self.install(build)
        near = self.put("work/project/.omo/omo.json", '{"agents": {"explore": {"model": "openai/gpt-6"}}}')
        above = self.put("work/.omo/omo.jsonc", '{"model_profile": "daily-normal", /* x */ "categories": {}}')
        self.put("work/.omo/omo.json", '{"agents": {"explore": {"model": "openai/gpt-6"}}}')  # not read by omo
        self.assertEqual(self.bypasses(), ["agents.explore.model (%s)" % near, "model_profile (%s)" % above])
        near.write_text("{", "utf-8")
        self.assertIn("%s (읽을 수 없음)" % near, self.bypasses())

    def test_project_settings_are_merged_over_the_users(self) -> None:
        self.install(build)
        text = (
            '{"defaultProvider": "anthropic", "defaultModel": "claude", "compaction": {"model": "openai/x"},'
            ' "retry": {"fallbackChains": {"*": ["openai/x"]}}}'
        )
        path = self.put("work/.omo/settings.json", text)
        names = ("defaultProvider", "defaultModel", "compaction.model", "retry.fallbackChains.*.0")
        self.assertCountEqual(self.bypasses(), ["%s (%s)" % (name, path) for name in names])
        # omo prefers the other format and then does not read this one.
        preferred = self.put("work/.omo/settings.jsonc", '{"defaultModel": "quick", /* x */ "theme": "dark"}')
        self.assertEqual(self.bypasses(), [])
        self.assertIn(("defaultModel (%s)" % preferred, True), routes(self.cfg, self.home))
        preferred.write_text("{", "utf-8")
        self.assertEqual(self.bypasses(), ["%s (읽을 수 없음)" % preferred])

    def test_only_the_nearest_omo_folder_holds_project_settings(self) -> None:
        self.install(build)
        self.put("work/.omo/settings.json", '{"defaultModel": "gpt"}')
        self.assertEqual(len(self.bypasses()), 1)
        (self.project / ".omo").mkdir()
        self.assertEqual(self.bypasses(), [])

    def test_unreadable_user_file(self) -> None:
        self.install(build)
        self.put(OMO, "{")
        self.assertEqual(self.bypasses(), ["omo.jsonc (읽을 수 없음)", "model_profile"])

    def test_a_model_removed_from_the_config_is_reported(self) -> None:
        self.install(build)
        self.cfg = without_inkling(self.cfg)
        self.assertEqual(self.bypasses(), ["providers.llmswitch.models.inkling"])
