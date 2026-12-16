"""Settings written for omp, the small YAML reader behind them, and the search for settings past the relay."""

from __future__ import annotations

import contextlib
import unittest
from typing import Any

from llmswitch.tools import miniyaml
from llmswitch.tools.omp import build, routes
from tests.tool_settings import SAMPLES, ToolSettingsCase

MODELS = ".omp/agent/models.yml"
CONFIG = ".omp/agent/config.yml"

YAML = """\ufeff---\r
a: 1 # one\r
url: http://x/y#z
'it''s': "q\\"#\\u00e9"
empty:
list:
- x
- k: v
  more: [1, 'b, c', {d: e, "f":true}, ]
-
  deep: ~
- - p
  - q
long: [
  one, # first
  two
]
none: {}
apostrophe: don't # cut
version: 019
"""

MODEL_SETTINGS = """
find: {verifyModel: openrouter/x/y}
mnemopi:
  embeddingModel: openrouter/x/y
  embeddingApiUrl: https://a.example.com
  llmModel: openrouter/x/y
  llmBaseUrl: https://b.example.com
spotlight: {url: https://c.example.com, model: openrouter/x/y}
live: {endpoint: https://d.example.com}
compaction: {remoteEndpoint: https://e.example.com}
edit: {magic: {model: openrouter/x/y}}
sharpshooter: {model: openrouter/x/y}
prewalk: {into: openrouter/x/y, from: openrouter/x/y, autoTarget: "@judge"}
task: {perCallModelAllow: [openrouter/x/y], agentPrewalk: {scout: openrouter/x/y}, agentAdvisor: {scout: openrouter/x/y}}
retry: {fallbackChains: {default: [openrouter/x/y]}}
"""
MODEL_SETTING_NAMES = (
    "find.verifyModel",
    "mnemopi.embeddingModel",
    "mnemopi.embeddingApiUrl",
    "mnemopi.llmModel",
    "mnemopi.llmBaseUrl",
    "spotlight.url",
    "spotlight.model",
    "live.endpoint",
    "compaction.remoteEndpoint",
    "edit.magic.model",
    "sharpshooter.model",
    "prewalk.into",
    "prewalk.from",
    "prewalk.autoTarget",
    "task.perCallModelAllow.0",
    "task.agentPrewalk.scout",
    "task.agentAdvisor.scout",
    "retry.fallbackChains.default.0",
)


class OmpCase(ToolSettingsCase):
    def put_user_files(self) -> None:
        self.put_fixture(MODELS, "omp/models.yml")
        self.put_fixture(CONFIG, "omp/config.yml")

    def installed(self, name: str) -> dict[str, Any]:
        return miniyaml.loads((self.home / name).read_text("utf-8"))


class YamlTests(unittest.TestCase):
    def test_reads_what_settings_files_use(self) -> None:
        self.assertEqual(
            miniyaml.loads(YAML),
            {
                "a": 1,
                "url": "http://x/y#z",
                "it's": 'q"#é',
                "empty": None,
                "list": ["x", {"k": "v", "more": [1, "b, c", {"d": "e", "f": True}]}, {"deep": None}, ["p", "q"]],
                "long": ["one", "two"],
                "none": {},
                "apostrophe": "don't",
                "version": "019",
            },
        )

    def test_both_samples_survive_writing_and_reading(self) -> None:
        for name in ("omp-models.yml", "omp-config.yml"):
            with self.subTest(name=name):
                data = miniyaml.loads((SAMPLES / name).read_text("utf-8"))
                self.assertEqual(miniyaml.loads(miniyaml.dumps(data)), data)

    def test_words_keep_the_type_they_were_written_with(self) -> None:
        text = 'a: off\nb: "off"\nc: 80.5\nd: "80.5"\ne: "true"\nf: true\ng: "12"\nh: ""\ni: "a: b"\n'
        self.assertEqual(miniyaml.dumps(miniyaml.loads(text)), text)

    def test_writes_nested_values(self) -> None:
        data = {"a": {"b": [{"c": "git push*", "d": [1, {"e": None}]}, [], ["x"]]}, "f": "off", "g": "llmswitch/*"}
        text = miniyaml.dumps(data)
        self.assertEqual(
            text,
            'a:\n  b:\n    - c: "git push*"\n      d:\n        - 1\n        - e: null\n    - []\n    - - x\n'
            'f: "off"\ng: "llmswitch/*"\n',
        )
        self.assertEqual(miniyaml.loads(text), data)
        self.assertEqual(miniyaml.dumps({}), "{}\n")

    def test_anything_else_is_refused_with_its_line(self) -> None:
        for text in (
            "a: &x 1",
            "a: *x",
            "a: !tag 1",
            "a: |\n  text",
            "a: one\n  two",
            "a: 'open",
            "a: [1, 2",
            "a: [1] 2",
            "a: {b: 1",
            "a: [b: 1]",
            "a: b: c",
            "a: 1\na: 2",
            "a:\n\tb: 1",
            "a:\n    b: 1\n  c: 2",
            "a: 1\n  b: 2",
            "a: 1\n---\nb: 2",
            "a: 1\n- b",
            "<<: {a: 1}",
            "? a",
            'a: "\\x41"',
            "a: [,]",
        ):
            with self.subTest(text=text), self.assertRaises(miniyaml.YamlError) as caught:
                miniyaml.loads(text)
            self.assertGreaterEqual(caught.exception.lineno, 1)


class BuildTests(OmpCase):
    def test_empty_home_gets_the_verified_samples(self) -> None:
        self.install(build)
        self.assertEqual(self.installed(CONFIG), miniyaml.loads((SAMPLES / "omp-config.yml").read_text("utf-8")))
        models = self.installed(MODELS)
        sample = miniyaml.loads((SAMPLES / "omp-models.yml").read_text("utf-8"))
        offered = {model["id"]: model for model in models["providers"]["llmswitch"].pop("models")}
        sample_models = sample["providers"]["llmswitch"].pop("models")
        self.assertEqual(models, sample)
        self.assertEqual(list(offered), ["lead", "build", "quick", "review", "nemotron", "gemma", "inkling"])
        for model in sample_models:
            self.assertEqual(offered[model["id"]], {**model, "contextWindow": 233472})

    def test_own_settings_are_kept_and_old_models_leave(self) -> None:
        self.put_user_files()
        changes = self.install(build)
        config, models = self.installed(CONFIG), self.installed(MODELS)
        self.assertEqual(list(models["providers"]), ["llmswitch"])
        self.assertEqual(models["providerIcons"], {"openrouter": "cpu"})
        self.assertEqual(config["theme"], {"dark": "titanium", "light": "it's light"})
        self.assertEqual(config["lastChangelogVersion"], "19.7.0")
        self.assertEqual(config["task"], {"maxConcurrency": 8, "agentModelOverrides": {"reviewer": "llmswitch/review"}})
        self.assertNotIn("web", config["modelRoles"])
        self.assertEqual(config["disabledProviders"].count("groq"), 1)
        self.assertEqual(config["disabledProviders"][-1], "my-old-server")
        self.assertEqual(config["compaction"], {"thresholdPercent": "80.5"})
        self.assertIn("thresholdPercent: 80.5\n", (self.home / CONFIG).read_text("utf-8"))
        self.assertEqual(config["sharpshooter"], {"minPromptLength": 20})
        # The first rule that matches wins, so ours come before the user's "allow".
        rules = [(rule["match"], rule["approval"]) for rule in config["bash"]["patterns"]]
        self.assertEqual(rules[0], ("git push*", "deny"))
        self.assertEqual(rules[-2:], [("git push*", "allow"), ("npm publish*", "prompt")])
        for change in changes.values():
            self.assertNotIn(b"FAKE-KEY", change.content or b"")
            self.assertIn("주석", " ".join(change.notes))
        self.assertIn("providers.openrouter", " ".join(changes["models.yml"].notes))
        self.assertIn("compaction.remoteEndpoint", " ".join(changes["config.yml"].notes))
        self.assertIn("modelRoles.default", changes["config.yml"].keys)
        self.assertNotIn("symbolPreset", changes["config.yml"].keys)

    def test_saved_presets_cannot_replace_the_roles(self) -> None:
        self.put(CONFIG, "modelPreset: work\nmodelPresets:\n  work: {default: a/b}\n")
        self.install(build)
        self.assertNotIn("modelPreset", self.installed(CONFIG))
        self.assertNotIn("modelPresets", self.installed(CONFIG))

    def test_building_again_changes_nothing(self) -> None:
        self.put_user_files()
        self.assert_idempotent(build)

    def test_an_empty_file_is_fine(self) -> None:
        self.put(CONFIG, "# nothing yet\n")
        self.install(build)
        self.assertEqual(self.installed(CONFIG)["modelRoles"]["default"], "llmswitch/build")

    def test_keys_in_clear_text_do_not_survive(self) -> None:
        self.put(CONFIG, "live: {apiKey: FAKE-KEY-5, voice: x}\nmnemopi: {llmApiKey: $MY_KEY}\n")
        change = self.install(build)["config.yml"]
        self.assertNotIn(b"FAKE-KEY", change.content or b"")
        self.assertEqual(self.installed(CONFIG)["live"], {"voice": "x"})
        self.assertEqual(self.installed(CONFIG)["mnemopi"], {"llmApiKey": "$MY_KEY"})
        self.assertIn("live.apiKey", " ".join(change.notes))
        self.assertNotIn("FAKE-KEY", " ".join(change.notes + change.keys))

    def test_settings_that_only_look_like_models_are_kept(self) -> None:
        text = (
            "searxng: {endpoint: http://search.local:8080}\n"
            "dev: {autoqaPush: {endpoint: https://qa.example.com/x}}\n"
            "model: {loopGuard: {enabled: false}, toolCallLoopGuard: {exemptTools: [a/b]}}\n"
            "statusLine: {segmentOptions: {model: {showThinkingLevel: true}}}\n"
            "task: {perCallModel: off, maxEffortByModel: {glm: high}, agentPrewalk: {task: on}}\n"
            'prewalk: {into: "@slow", from: "@default:high", autoTarget: "@initial"}\n'
        )
        self.put(CONFIG, text)
        wanted = miniyaml.loads(text)
        before = dict(routes(self.cfg, self.home))
        change = self.install(build)["config.yml"]
        config = self.installed(CONFIG)
        for key in ("searxng", "dev", "model", "statusLine", "prewalk"):
            self.assertEqual(config[key], wanted[key])
        self.assertEqual(config["task"], wanted["task"] | config["task"])
        self.assertFalse([note for note in change.notes if "지웁니다" in note])
        self.assertTrue(all(ok for _, ok in routes(self.cfg, self.home)))
        for found in (before, dict(routes(self.cfg, self.home))):
            self.assertFalse([name for name in found if name.startswith(("searxng", "dev", "model.", "statusLine"))])

    def test_every_registered_model_setting_is_removed_when_it_leads_elsewhere(self) -> None:
        self.put(CONFIG, MODEL_SETTINGS)
        names = list(MODEL_SETTING_NAMES)
        found = dict(routes(self.cfg, self.home))
        self.assertEqual({name: found.get(name) for name in names}, dict.fromkeys(names, False))
        change = self.install(build)["config.yml"]
        self.assertNotIn(b"openrouter", change.content or b"")
        self.assertNotIn(b"example.com", change.content or b"")
        self.assertTrue(all(ok for _, ok in routes(self.cfg, self.home)))
        for name in ("find.verifyModel", "mnemopi.embeddingModel", "spotlight.url", "task.agentPrewalk"):
            self.assertIn(name, " ".join(change.notes))

    def test_broken_files_are_refused(self) -> None:
        self.assert_refuses(build, MODELS, b"providers:\n  x: 'FAKE-KEY\n")
        self.put(MODELS, "")
        for content in (b"- a\n", b"task: 5\n", b"bash: []\n", b"text\n", b"a: \xff\n"):
            with self.subTest(content=content):
                self.assert_refuses(build, CONFIG, content)


class RoutesTests(OmpCase):
    def bypasses(self) -> list[str]:
        return [name for name, ok in routes(self.cfg, self.home) if not ok]

    def test_nothing_installed(self) -> None:
        self.assertEqual(routes(self.cfg, self.home), [])

    def test_after_install_everything_goes_through_the_relay(self) -> None:
        self.put_user_files()
        self.install(build)
        found = dict(routes(self.cfg, self.home))
        self.assertEqual([name for name, ok in found.items() if not ok], [])
        for name in (
            "providers.llmswitch.baseUrl",
            "providers.llmswitch.models.build",
            "providers.llmswitch.models.0.compactionModel",
            "modelRoles.default",
            "modelRoles.advisor",
            "task.agentModelOverrides.reviewer",
            "enabledModels.0",
        ):
            self.assertIn(name, found)

    def test_before_install_roles_and_overrides_are_listed(self) -> None:
        self.put_user_files()
        self.assertCountEqual(
            self.bypasses(),
            [
                "providers.openrouter.baseUrl",
                "modelRoles.default",
                "modelRoles.web",
                "task.agentModelOverrides.reviewer",
                "task.agentModelOverrides.scout",
                "compaction.remoteEndpoint",
                "sharpshooter.model",
            ],
        )

    def test_a_changed_address_takes_every_role_with_it(self) -> None:
        self.install(build)
        path = self.home / MODELS
        path.write_text(path.read_text("utf-8").replace(":8791/omp", ":8790/omp"), "utf-8")
        self.assertIn("providers.llmswitch.baseUrl", self.bypasses())
        self.assertIn("modelRoles.default", self.bypasses())

    def test_without_a_default_role_omp_chooses_by_itself(self) -> None:
        self.install(build)
        self.put(CONFIG, "modelRoles:\n  slow: llmswitch/lead:high\n")
        self.assertEqual(self.bypasses(), ["modelRoles.default"])

    def test_both_project_files_in_this_folder(self) -> None:
        self.install(build)
        for name, text in (
            ("config.yml", "modelRoles: {default: openai/gpt-6}\n"),
            ("settings.json", '{"modelRoles": {"default": "openai/gpt-6"}}'),
        ):
            with self.subTest(name=name):
                path = self.put("work/project/.omp/" + name, text)
                self.assertEqual(self.bypasses(), ["modelRoles.default (%s)" % path])
                path.write_text("{", "utf-8")
                self.assertEqual(self.bypasses(), ["%s (읽을 수 없음)" % path])
                path.unlink()

    def test_project_files_of_parent_folders_are_not_read_by_omp(self) -> None:
        self.install(build)
        self.put("work/.omp/config.yml", "modelRoles: {default: openai/gpt-6}\n")
        self.put(".omp/settings.json", '{"modelRoles": {"default": "openai/gpt-6"}}')
        self.assertEqual(self.bypasses(), [])
        with contextlib.chdir(self.home):  # the home folder is no project for omp
            self.assertEqual(self.bypasses(), [])

    def test_unknown_model_settings_count_as_not_through_the_relay(self) -> None:
        text = (
            "new: {fastModel: some-model, draftModels: [openai/x], helperModels: {a: openai/x, b: 5}, ownModel: "
            'llmswitch/quick, roleModel: "@smol", emptyModel: ""}\n'
        )
        self.put(CONFIG, text)
        change = self.install(build)["config.yml"]
        # A bare word may be anything, so it is kept and reported. "<provider>/<id>" is certainly a model.
        kept = {"fastModel": "some-model", "ownModel": "llmswitch/quick", "roleModel": "@smol", "emptyModel": ""}
        self.assertEqual(self.installed(CONFIG)["new"], kept)
        self.assertIn("new.draftModels, new.helperModels", " ".join(change.notes))
        self.assertEqual(self.bypasses(), ["new.fastModel"])
        self.put(CONFIG, text + "modelRoles: {default: llmswitch/build}\n")
        self.assertCountEqual(
            self.bypasses(), ["new.fastModel", "new.draftModels.0", "new.helperModels.a", "new.roleModel"]
        )

    def test_a_role_that_leads_elsewhere_takes_its_references_with_it(self) -> None:
        self.install(build)
        self.put(CONFIG, 'modelRoles: {default: llmswitch/build, slow: openai/x}\nprewalk: {into: "@slow"}\n')
        self.assertEqual(self.bypasses(), ["modelRoles.slow", "prewalk.into"])

    def test_own_address_for_shortening_conversations(self) -> None:
        self.install(build)
        path = self.home / MODELS
        remote = "    remoteCompaction: {v2Endpoint: 'https://api.example.com'}\n"
        path.write_text(path.read_text("utf-8").replace("    apiKey:", remote + "    apiKey:", 1), "utf-8")
        self.assertIn("providers.llmswitch.remoteCompaction.v2Endpoint", self.bypasses())

    def test_unreadable_user_file(self) -> None:
        self.install(build)
        self.put(MODELS, "providers: [\n")
        self.assertIn("models.yml (읽을 수 없음)", self.bypasses())
