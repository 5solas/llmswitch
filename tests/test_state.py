"""Tests for the values switched while the relay runs."""

from __future__ import annotations

import json
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path
from unittest import mock

from llmswitch.config import ROLES, Config, TranslationConfig
from llmswitch.errors import ConfigError
from llmswitch.state import State
from tests.routing_helpers import make_config, make_spec, without_inkling


class StateCase(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / ".llmswitch" / "state.json"
        self.cfg = make_config()

    def load(self) -> State:
        return State.load(self.path, self.cfg)

    def write(self, text: str) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.path.write_text(text, encoding="utf-8")


class TestLoad(StateCase):
    def test_missing_file_gives_config_values_and_writes_nothing(self) -> None:
        state = self.load()
        self.assertEqual(state.preset, "nemotron")
        self.assertEqual(state.roles, self.cfg.presets["nemotron"])
        self.assertEqual(state.parallel, {"nemotron": 24, "gemma": 24, "inkling": 24})
        self.assertEqual(state.translate, {"nemotron": True, "gemma": False, "inkling": False})
        self.assertFalse(state.modified(self.cfg))
        self.assertFalse(self.path.exists())

    def test_damaged_files_fall_back_to_config(self) -> None:
        for text in (
            "",
            "{broken",
            "[1, 2]",
            '{"roles": [], "parallel": 3, "translate": "x", "preset": {}}',
            '{"roles": {"lead": ["gemma"], "boss": "gemma"}, "preset": "gone"}',
            '{"parallel": {"gemma": 0, "nemotron": 513, "inkling": true, "gone": 5}}',
            '{"translate": {"inkling": "yes", "gone": true}}',
        ):
            with self.subTest(text=text):
                self.write(text)
                state = self.load()
                self.assertEqual(state.preset, "nemotron")
                self.assertEqual(state.roles, self.cfg.presets["nemotron"])
                self.assertEqual(state.parallel, {"nemotron": 24, "gemma": 24, "inkling": 24})
                self.assertEqual(state.translate, {"nemotron": True, "gemma": False, "inkling": False})

    def test_unreadable_files_fall_back_to_config(self) -> None:
        self.path.parent.mkdir(parents=True)
        self.path.write_bytes(b"\xff\xfe\x00{")
        self.assertEqual(self.load().preset, "nemotron")
        self.path.unlink()
        self.path.mkdir()
        self.assertEqual(self.load().preset, "nemotron")

    def test_odd_characters_in_a_damaged_file_do_not_break_saving(self) -> None:
        self.write('{"preset": "\\ud800"}')
        state = self.load()
        state.set_role("lead", "inkling")
        self.assertEqual(self.load().roles["lead"], "inkling")

    def test_removed_model_in_state_falls_back_to_default_preset(self) -> None:
        self.write('{"preset": "inkling", "roles": {"lead": "retired", "build": "inkling"}}')
        state = self.load()
        self.assertEqual(state.roles["lead"], "nemotron")
        self.assertEqual(state.roles["build"], "inkling")
        self.assertEqual(tuple(state.roles), ROLES)

    def test_gemma_saved_for_other_work_than_quick_is_not_used(self) -> None:
        """Versions before this rule let the user choose it."""
        self.write('{"preset": "no-inkling", "roles": {"review": "gemma", "quick": "inkling"}}')
        roles = self.load().roles
        self.assertEqual((roles["review"], roles["quick"]), ("nemotron", "inkling"))

    def test_changes_survive_a_restart(self) -> None:
        state = self.load()
        state.use_preset("inkling")
        state.set_role("build", "inkling")
        state.set_parallel("gemma", 48)
        state.set_translate("nemotron", False)
        again = self.load()
        self.assertEqual(again.preset, "inkling")
        roles = {"lead": "inkling", "build": "inkling", "quick": "gemma", "review": "inkling", "compact": "nemotron"}
        self.assertEqual(again.roles, roles)
        self.assertEqual(again.parallel, {"nemotron": 24, "gemma": 48, "inkling": 24})
        self.assertEqual(again.translate, {"nemotron": False, "gemma": False, "inkling": False})


class TestSetters(StateCase):
    def test_modified_tells_whether_roles_left_the_preset(self) -> None:
        state = self.load()
        state.set_role("lead", "inkling")
        self.assertTrue(state.modified(self.cfg))
        state.use_preset("nemotron")
        self.assertFalse(state.modified(self.cfg))

    def test_mistakes_are_korean_errors_and_change_nothing(self) -> None:
        state = self.load()
        before = (dict(state.roles), dict(state.parallel), dict(state.translate), state.preset)
        for call in (
            lambda: state.set_role("boss", "gemma"),
            lambda: state.set_role("lead", "gone"),
            *(lambda role=role: state.set_role(role, "gemma") for role in ROLES if role != "quick"),
            lambda: state.use_preset("gone"),
            lambda: state.set_parallel("gone", 5),
            lambda: state.set_parallel("gemma", 0),
            lambda: state.set_parallel("gemma", 513),
            lambda: state.set_parallel("gemma", True),
            lambda: state.set_translate("gone", True),
            lambda: state.set_translate("gemma", True),  # gemma does the translating
        ):
            with self.assertRaises(ConfigError) as ctx:
                call()
            self.assertRegex(str(ctx.exception), "[가-힣]")
        self.assertEqual((state.roles, state.parallel, state.translate, state.preset), before)
        self.assertFalse(self.path.exists())

    def test_parallel_range_ends_are_allowed(self) -> None:
        state = self.load()
        state.set_parallel("gemma", 1)
        state.set_parallel("inkling", 512)
        self.assertEqual(self.load().parallel, {"nemotron": 24, "gemma": 1, "inkling": 512})

    def test_failed_write_keeps_old_file_and_old_value(self) -> None:
        state = self.load()
        state.set_role("lead", "inkling")
        saved = self.path.read_bytes()
        with mock.patch("llmswitch.state.os.replace", side_effect=PermissionError("locked")):
            with self.assertRaises(ConfigError):
                state.set_role("lead", "nemotron")
        self.assertEqual(state.roles["lead"], "inkling")
        self.assertEqual(self.path.read_bytes(), saved)
        self.assertEqual([p.name for p in self.path.parent.iterdir()], ["state.json"])

    def test_preset_table_is_not_shared_with_config(self) -> None:
        state = self.load()
        state.use_preset("inkling")
        state.set_role("lead", "nemotron")
        self.assertEqual(self.cfg.presets["inkling"]["lead"], "inkling")


class TestReconcile(StateCase):
    def test_removed_model_is_dropped_and_new_one_added(self) -> None:
        state = self.load()
        state.use_preset("inkling")
        state.set_parallel("gemma", 48)
        cfg = without_inkling(self.cfg)
        cfg = replace(cfg, models={**cfg.models, "fresh": make_spec("fresh", parallel=7, translate=True)})
        state.reconcile(cfg)
        self.assertEqual(state.preset, "nemotron")
        self.assertEqual(state.roles, cfg.presets["nemotron"])
        self.assertEqual(state.parallel, {"nemotron": 24, "gemma": 48, "fresh": 7})
        self.assertEqual(state.translate, {"nemotron": True, "gemma": False, "fresh": True})
        state.set_role("lead", "fresh")  # setters check against the new config
        with self.assertRaises(ConfigError):
            state.set_role("lead", "inkling")

    def test_config_edits_apply_unless_switched_while_running(self) -> None:
        state = self.load()
        state.set_role("lead", "inkling")
        state.set_parallel("gemma", 48)
        cfg = replace(
            self.cfg,
            models={name: replace(spec, parallel=8, translate=False) for name, spec in self.cfg.models.items()},
            presets={**self.cfg.presets, "nemotron": {**self.cfg.presets["nemotron"], "review": "nemotron"}},
        )
        state.reconcile(cfg)
        restarted = State.load(self.path, cfg)
        roles = {"lead": "inkling", "build": "nemotron", "quick": "gemma", "review": "nemotron", "compact": "nemotron"}
        for current in (state, restarted):
            self.assertEqual(current.roles, roles)
            self.assertEqual(current.parallel, {"nemotron": 8, "gemma": 48, "inkling": 8})
            self.assertEqual(current.translate, {"nemotron": False, "gemma": False, "inkling": False})

    def test_new_translator_is_never_translated(self) -> None:
        state = self.load()
        state.set_translate("inkling", True)
        state.reconcile(replace(self.cfg, translation=TranslationConfig(translator="inkling")))
        self.assertFalse(state.translate["inkling"])

    def test_file_holds_only_what_differs_from_config(self) -> None:
        state = self.load()
        state.set_role("lead", "inkling")
        state.set_translate("inkling", True)
        self.assertEqual(
            json.loads(self.path.read_text(encoding="utf-8")),
            {"roles": {"lead": "inkling"}, "translate": {"inkling": True}},
        )

    def test_new_default_preset_applies_unless_another_was_chosen(self) -> None:
        cfg = replace(self.cfg, default_preset="no-inkling")
        state = self.load()
        state.set_parallel("gemma", 48)
        state.reconcile(cfg)
        self.assertEqual((state.preset, State.load(self.path, cfg).preset), ("no-inkling", "no-inkling"))
        state.use_preset("inkling")
        state.reconcile(self.cfg)
        self.assertEqual((state.preset, self.load().preset), ("inkling", "inkling"))


class TestRestartAgrees(StateCase):
    """After any run of config edits, the running state is what a restart would load."""

    def reload(self, state: State, *cfgs: Config) -> None:
        for cfg in cfgs:
            state.reconcile(cfg)
            self.assertEqual(state, State.load(self.path, cfg))

    def with_parallel(self, n: int) -> Config:
        models = self.cfg.models
        return replace(self.cfg, models={**models, "nemotron": replace(models["nemotron"], parallel=n)})

    def test_switched_limit_survives_config_passing_through_it(self) -> None:
        state = self.load()
        state.set_parallel("nemotron", 48)
        self.reload(state, self.with_parallel(48), self.with_parallel(30))
        self.assertEqual(state.parallel["nemotron"], 48)

    def test_switched_translation_survives_config_passing_through_it(self) -> None:
        state = self.load()
        state.set_translate("inkling", True)
        models = self.cfg.models
        same = replace(self.cfg, models={**models, "inkling": replace(models["inkling"], translate=True)})
        as_translator = replace(self.cfg, translation=TranslationConfig(translator="inkling"))
        self.reload(state, same, as_translator, self.cfg)
        self.assertTrue(state.translate["inkling"])

    def test_chosen_preset_survives_config_passing_through_it(self) -> None:
        state = self.load()
        state.use_preset("inkling")
        self.reload(state, replace(self.cfg, default_preset="inkling"), self.cfg)
        self.assertEqual((state.preset, state.roles["lead"]), ("inkling", "inkling"))

    def test_switches_return_with_a_model_that_was_missing_for_a_while(self) -> None:
        state = self.load()
        state.set_role("build", "inkling")
        state.set_parallel("inkling", 5)
        self.reload(state, without_inkling(self.cfg))
        self.assertEqual(state.roles["build"], "nemotron")
        self.assertNotIn("inkling", state.parallel)
        self.reload(state, self.cfg)
        self.assertEqual((state.roles["build"], state.parallel["inkling"]), ("inkling", 5))

    def test_saving_another_switch_keeps_the_ones_not_in_use(self) -> None:
        state = self.load()
        state.use_preset("inkling")
        state.set_role("build", "inkling")
        state.set_parallel("nemotron", 48)
        self.reload(state, without_inkling(self.with_parallel(48)))
        state.set_parallel("gemma", 7)
        self.reload(state, self.cfg)
        self.assertEqual((state.preset, state.roles["build"]), ("inkling", "inkling"))
        self.assertEqual(state.parallel, {"nemotron": 48, "gemma": 7, "inkling": 24})

    def test_switching_back_to_the_config_value_follows_config_again(self) -> None:
        state = self.load()
        state.set_parallel("nemotron", 48)
        state.use_preset("inkling")
        state.set_parallel("nemotron", 24)
        state.use_preset("nemotron")
        self.assertEqual(json.loads(self.path.read_text(encoding="utf-8")), {})
        self.reload(state, replace(self.with_parallel(30), default_preset="no-inkling"))
        self.assertEqual((state.preset, state.parallel["nemotron"]), ("no-inkling", 30))


if __name__ == "__main__":
    unittest.main()
