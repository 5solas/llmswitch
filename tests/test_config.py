"""Tests for reading config.toml and for finding provider keys."""

from __future__ import annotations

import os
import sys
import tempfile
import unittest
from collections.abc import Callable
from pathlib import Path
from unittest import mock

from llmswitch import winenv
from llmswitch.config import (
    ROLES,
    Config,
    ModelSpec,
    TranslationConfig,
    context_for,
    load_config,
    model_context,
    role_context,
)
from llmswitch.errors import ConfigError
from tests.helpers import make_spec

EXAMPLE = Path(__file__).resolve().parent.parent / "config.example.toml"
EXAMPLE_TEXT = EXAMPLE.read_text(encoding="utf-8")

MINIMAL = """\
provider = "corp"
[providers.corp]
base_url = "http://127.0.0.1:9/v1"
[models.small]
model_id = "org/small"
[presets.only]
lead = "small"
build = "small"
quick = "small"
review = "small"
[routing]
default_preset = "only"
[translation]
translator = "small"
"""


class ConfigCase(unittest.TestCase):
    def setUp(self) -> None:
        holder = tempfile.TemporaryDirectory()
        self.addCleanup(holder.cleanup)
        self.path = Path(holder.name) / "config.toml"

    def load(self, text: str) -> Config:
        self.path.write_text(text, encoding="utf-8")
        return load_config(self.path)

    def edited(self, *changes: tuple[str, str], text: str = EXAMPLE_TEXT) -> str:
        """``text`` with the first occurrence of each old part replaced."""
        for old, new in changes:
            self.assertIn(old, text)
            text = text.replace(old, new, 1)
        return text

    def problems(self, text: str) -> list[str]:
        with self.assertRaises(ConfigError) as ctx:
            self.load(text)
        return ctx.exception.problems

    def problem(self, text: str) -> str:
        """The only problem of ``text``."""
        found = self.problems(text)
        self.assertEqual(len(found), 1, found)
        return found[0]


class LoadTest(ConfigCase):
    def test_example_loads(self) -> None:
        cfg = load_config(EXAMPLE)
        self.assertEqual(cfg.path, EXAMPLE)
        self.assertEqual(sorted(cfg.models), ["gemma", "inkling", "nemotron"])
        self.assertEqual(
            {role: role_context(cfg, role) for role in ROLES},
            {"lead": 933888, "build": 933888, "quick": 108953, "review": 933888, "compact": 933888},
        )
        inkling = cfg.models["inkling"]
        self.assertEqual(inkling.provider.name, "deepinfra")
        self.assertEqual(inkling.base_url, "https://api.deepinfra.com/v1/openai")
        self.assertEqual(inkling.provider.anthropic_url, "https://api.deepinfra.com/anthropic/v1")
        self.assertEqual(inkling.provider.anthropic, "native")
        self.assertEqual(inkling.provider.api_key_env, "DEEPINFRA_API_KEY")
        self.assertEqual(inkling.model_id, "thinkingmachines/Inkling-2-Small")
        self.assertEqual((inkling.context, inkling.output, inkling.parallel), (1048576, 65536, 24))
        self.assertEqual({name: spec.output for name, spec in cfg.models.items()}["nemotron"], 65536)
        self.assertEqual({name: spec.thinking for name, spec in cfg.models.items()}["gemma"], "off")
        self.assertEqual([name for name, spec in cfg.models.items() if spec.translate], ["nemotron"])
        self.assertEqual(list(cfg.presets), ["inkling", "nemotron", "no-inkling"])
        self.assertEqual(
            cfg.presets["nemotron"],
            {"lead": "nemotron", "build": "nemotron", "quick": "gemma", "review": "inkling", "compact": "nemotron"},
        )
        self.assertEqual(cfg.default_preset, "nemotron")
        self.assertEqual(cfg.fallback, ["nemotron", "inkling"])
        self.assertEqual((cfg.first_output_timeout_s, cfg.total_wait_s), (75, 240))
        self.assertEqual((cfg.parallel, cfg.lead_extra), (24, 2))
        self.assertEqual(cfg.translation, TranslationConfig("gemma", True))

    def test_switch_provider_only(self) -> None:
        cfg = self.load(self.edited(('provider = "deepinfra"', 'provider = "company"')))
        for name in ("gemma", "inkling", "nemotron"):
            self.assertEqual(cfg.models[name].base_url, "http://CHANGE-ME:8000/v1")
            self.assertEqual(cfg.models[name].provider.api_key_env, "LLMSWITCH_COMPANY_KEY")

    def test_optional_items_have_defaults(self) -> None:
        cfg = self.load(MINIMAL)
        self.assertEqual(cfg.models["small"], ModelSpec("small", cfg.models["small"].provider, "org/small"))
        self.assertEqual(cfg.fallback, [])
        self.assertEqual((cfg.first_output_timeout_s, cfg.total_wait_s, cfg.lead_extra), (75, 240, 2))
        self.assertTrue(cfg.translation.answer_korean)

    def test_model_overrides(self) -> None:
        text = self.edited(
            (
                'model_id = "thinkingmachines/Inkling-2-Small"',
                'model_id = "x"\nprovider = "company"\noutput = 8000\nparallel = 512\nthinking_style = "template"\n'
                "sampling = { temperature = 0.6, top_p = 0.95 }",
            ),
            ("context = 1048576                           # ④\noutput = 65536\n", "context = 1048576\n"),
            ("parallel = 24 ", "parallel = 30 "),
            ("answer_korean = true", "answer_korean = false"),
        )
        cfg = self.load(text)
        inkling = cfg.models["inkling"]
        self.assertEqual(inkling.provider.name, "company")
        self.assertEqual((inkling.output, inkling.parallel, inkling.thinking_style), (8000, 512, "template"))
        self.assertEqual(inkling.sampling, {"temperature": 0.6, "top_p": 0.95})
        self.assertEqual((cfg.parallel, cfg.models["gemma"].parallel), (30, 30))
        self.assertFalse(cfg.translation.answer_korean)

    def test_bom_and_windows_line_ends(self) -> None:
        self.path.write_bytes(b"\xef\xbb\xbf" + EXAMPLE_TEXT.replace("\n", "\r\n").encode("utf-8"))
        self.assertEqual(load_config(self.path).default_preset, "nemotron")

    def test_context_for_is_the_smallest_that_advertises_enough(self) -> None:
        for advertised, output in ((64000, 16384), (64000, 1), (1000, 4096)):
            with self.subTest(advertised=advertised, output=output):
                need = context_for(advertised, output)
                self.assertGreaterEqual((need - output) * 95 // 100, advertised)
                self.assertLess((need - 1 - output) * 95 // 100, advertised)

    def test_a_role_is_told_what_all_its_models_can_take(self) -> None:
        cfg = self.load(
            self.edited(
                ("context = 1048576                           # ④ ", "context = 200001  # "),  # nemotron
                ("output = 65536", "output = 16384"),  # nemotron
                ("output = 65536", "output = 32000"),  # inkling
            )
        )
        told = {role: role_context(cfg, role) for role in ROLES}
        # The shortest context and the longest answer of nemotron and inkling: 168001 * 0.95, rounded down.
        self.assertEqual((told["lead"], told["review"]), (159600, 159600))
        self.assertEqual((told["build"], told["compact"]), (174436, 174436))  # nemotron in every preset
        self.assertEqual(told["quick"], 108953)  # gemma, which shortens nobody else
        self.assertEqual({name: model_context(cfg, name) for name in cfg.models}["inkling"], 965747)

    def test_a_preset_without_compact_uses_its_lead(self) -> None:
        cfg = self.load(EXAMPLE_TEXT.replace('compact = "nemotron"\n', ""))
        self.assertEqual({name: preset["compact"] for name, preset in cfg.presets.items()}["inkling"], "inkling")
        self.assertEqual(cfg.presets["nemotron"]["compact"], "nemotron")

    def test_a_wrong_compact_is_reported(self) -> None:
        text = EXAMPLE_TEXT.replace('compact = "nemotron"', 'compact = "nemo"', 1)
        self.assertIn("presets.inkling.compact", self.problem(text))


class AddressTest(ConfigCase):
    def company(self, address: str, extra: str = "") -> str:
        return self.edited(('base_url = "http://CHANGE-ME:8000/v1"', 'base_url = "%s"%s' % (address, extra)))

    def test_trailing_slash_is_removed(self) -> None:
        text = self.company(" http://10.0.0.5:8000/v1/ ", '\nanthropic_url = "http://10.0.0.5:8000/anthropic//"')
        cfg = self.load(text.replace('provider = "deepinfra"', 'provider = "company"', 1))
        self.assertEqual(cfg.models["gemma"].base_url, "http://10.0.0.5:8000/v1")
        self.assertEqual(cfg.models["gemma"].provider.anthropic_url, "http://10.0.0.5:8000/anthropic")

    def test_missing_v1(self) -> None:
        for address in (
            "http://10.0.0.5:8000",
            "http://10.0.0.5:8000/v1/chat/completions",
            "http://10.0.0.5/v12",
            "http://v1",
        ):
            with self.subTest(address=address):
                problem = self.problem(self.company(address))
                self.assertTrue(problem.startswith("providers.company.base_url: "), problem)
                self.assertIn("/v1", problem)

    def test_v1_is_not_required_with_an_anthropic_address(self) -> None:
        self.load(self.company("http://10.0.0.5:8000/openai", '\nanthropic_url = "http://10.0.0.5:8000/a"'))

    def test_not_an_address(self) -> None:
        for address in (
            "",
            "10.0.0.5:8000/v1",
            "ftp://10.0.0.5/v1",
            "http:///v1",
            "http://host:port/v1",
            "http://my host/v1",
            "http://user:hunter2@host/v1",
            "http://host/v1?key=hunter2&x=/v1",
            "http://http://host/v1",
            "http://host:/v1",
            "http://:8000/v1",
            "http://host:0/v1",
            "http://host:99999/v1",
            "http://host//v1",
            "http://ho_st$/v1",
            "http://host..com/v1",
            "http://host../v1",
            "http://.host/v1",
            "http://./v1",
            "http://ho%41st/v1",
            "http://ho<st/v1",
            "http://999.1.1.1/v1",
            "http://xn--zzzzzz/v1",
            "http://회사☃.한국/v1",
            "http://[zz]/v1",
        ):
            with self.subTest(address=address):
                problem = self.problem(self.company(address))
                self.assertTrue(problem.startswith("providers.company.base_url: "), problem)
                self.assertIn("http://", problem)
                self.assertNotIn("hunter2", problem)

    def test_unusual_server_names_are_addresses(self) -> None:
        for address in (
            "http://llm_gateway:8000/v1",
            "http://_llm.corp_net/v1",
            "http://회사.한국/v1",
            "http://xn--vf4b131b.xn--3e0b707e/v1",
            "http://host./v1",
            "http://localhost:8000/v1",
            "http://[::1]:8000/v1",
        ):
            with self.subTest(address=address):
                text = self.company(address).replace('provider = "deepinfra"', 'provider = "company"', 1)
                self.assertEqual(self.load(text).models["gemma"].base_url, address)

    def test_bad_anthropic_address(self) -> None:
        problem = self.problem(self.company("http://h/v1", '\nanthropic_url = "h/anthropic"'))
        self.assertTrue(problem.startswith("providers.company.anthropic_url: "), problem)


class ProblemTest(ConfigCase):
    def test_all_problems_reported_together(self) -> None:
        text = self.edited(
            ('thinking = "high"', 'thinking = "hihg"'),
            ("context = 1048576", "context = 0"),
            ('review = "nemotron"', 'review = "nemotrom"'),
        )
        problems = self.problems(text)
        self.assertEqual(len(problems), 3, problems)
        self.assertTrue(problems[0].startswith("models.nemotron.thinking: "), problems)
        self.assertIn("off, low, medium, high, default", problems[0])
        self.assertTrue(problems[1].startswith("models.nemotron.context: "), problems)
        self.assertTrue(problems[2].startswith("presets.no-inkling.review: "), problems)
        self.assertIn("gemma, inkling, nemotron", problems[2])

    def test_unknown_keys_name_the_closest_valid_key(self) -> None:
        cases = [
            (('model_id = "google', 'thinkng = "off"\nmodel_id = "google'), "models.gemma.thinkng", '"thinking"'),
            (("context = 1048576", "Context = 262144"), "models.nemotron.Context", '"context"'),
            (("lead_extra = 2", "lead_xtra = 2"), "limits.lead_xtra", '"lead_extra"'),
            (("total_wait_s", "total_wait"), "routing.total_wait", '"total_wait_s"'),
            (("answer_korean", "answer_korea"), "translation.answer_korea", '"answer_korean"'),
            (('anthropic = "auto"', 'antropic = "auto"'), "providers.company.antropic", '"anthropic"'),
            (("[limits]", "[limit]"), "limit", '"limits"'),
            (('provider = "deepinfra"', 'provider = "deepinfra"\nzzz = 1'), "zzz", "providers"),
        ]
        for change, path, hint in cases:
            with self.subTest(path=path):
                problem = self.problem(self.edited(change))
                self.assertTrue(problem.startswith(path + ": "), problem)
                self.assertIn(hint, problem)

    def test_a_misspelled_role_is_both_unknown_and_missing(self) -> None:
        problems = self.problems(self.edited(('quick = "gemma"', 'quik = "gemma"')))
        self.assertEqual(
            [line.partition(":")[0] for line in problems], ["presets.inkling.quik", "presets.inkling.quick"]
        )
        self.assertIn('"quick"', problems[0])

    def test_one_problem_each(self) -> None:
        cases = [
            (("context = 1048576", 'context = "262144"'), "models.nemotron.context"),
            (("context = 1048576", "context = true"), "models.nemotron.context"),
            (("context = 1048576", "context = 16384"), "models.nemotron.context"),
            (("output = 65536", "output = -1"), "models.nemotron.output"),
            (("context = 1048576", "context = 262144\nparallel = 513"), "models.nemotron.parallel"),
            (("context = 1048576", "context = 262144\nsampling = 1"), "models.nemotron.sampling"),
            (('thinking_style = "template"', 'thinking_style = "x"'), "models.nemotron.thinking_style"),
            (("context = 1048576", 'context = 262144\nprovider = "x"'), "models.nemotron.provider"),
            (("translate = true", 'translate = "yes"'), "models.nemotron.translate"),
            (('model_id = "google/gemma-4-26B-A4B-it"', 'model_id = " "'), "models.gemma.model_id"),
            (('model_id = "google/gemma-4-26B-A4B-it"\n', ""), "models.gemma.model_id"),
            (('thinking = "off"', 'thinking = "off"\ntranslate = true'), "models.gemma.translate"),
            (('provider = "deepinfra"', 'provider = "depinfra"'), "provider"),
            (('provider = "deepinfra"', ""), "provider"),
            (('anthropic = "auto"', 'anthropic = "on"'), "providers.company.anthropic"),
            (('default_preset = "nemotron"', 'default_preset = "x"'), "routing.default_preset"),
            (('default_preset = "nemotron"', ""), "routing.default_preset"),
            (('fallback = ["nemotron", ', 'fallback = ["nemotrn", '), "routing.fallback"),
            (('fallback = ["nemotron", "inkling"]', 'fallback = "gemma"'), "routing.fallback"),
            (("first_output_timeout_s = 75", "first_output_timeout_s = 0"), "routing.first_output_timeout_s"),
            (("total_wait_s = 240", "total_wait_s = inf"), "routing.total_wait_s"),
            (("parallel = 24", "parallel = 0"), "limits.parallel"),
            (("lead_extra = 2", "lead_extra = -1"), "limits.lead_extra"),
            (('translator = "gemma"', 'translator = "gema"'), "translation.translator"),
        ]
        for change, path in cases:
            with self.subTest(path=path, new=change[1]):
                problem = self.problem(self.edited(change))
                self.assertTrue(problem.startswith(path + ": "), problem)

    def test_models_that_share_a_role_must_fit_each_other(self) -> None:
        """Tools are told one context length for a role: its smallest context must hold its largest answer."""
        long_answers = ("output = 65536", "output = 16384"), ("output = 65536", "output = 32000")  # nemotron, inkling
        problem = self.problem(self.edited(("context = 1048576", "context = 20000"), *long_answers))
        self.assertTrue(problem.startswith("models.nemotron.context: "), problem)
        self.assertIn("models.inkling.output", problem)
        apart = self.edited(('thinking = "off"\ncontext = 131072', 'thinking = "off"\ncontext = 20000'), *long_answers)
        self.assertEqual(role_context(self.load(apart), "quick"), 3435)  # gemma and inkling never share a role

    def test_a_role_name_cannot_be_a_model_name(self) -> None:
        for role in ROLES:
            with self.subTest(role=role):
                problem = self.problem(MINIMAL + '[models.%s]\nmodel_id = "x"\n' % role)
                self.assertTrue(problem.startswith("models.%s: " % role), problem)

    def test_gemma_only_has_quick(self) -> None:
        before, head, preset = EXAMPLE_TEXT.partition("[presets.no-inkling]")
        preset, routing, after = preset.partition("[routing]")
        text = before + head + preset.replace('"nemotron"', '"gemma"') + routing + after
        found = self.problems(text)
        self.assertEqual(
            [p.split(":")[0] for p in found],
            ["presets.no-inkling." + r for r in ("lead", "build", "review", "compact")],
        )
        for problem in found:
            self.assertIn("gemma", problem)
            self.assertRegex(problem, "[가-힣]")
        without_compact = text.replace('compact = "gemma"\n', "")
        self.assertEqual(len(self.problems(without_compact)), 3)  # it follows "lead" and is not told again

    def test_a_name_with_a_dot_needs_quotes(self) -> None:
        """TOML reads [models.qwen3.5] as a table "5" inside "qwen3"; the only thing to fix is the name."""
        block = '[%s]\nmodel_id = "a/b"\ncontext = 262144\n'
        preset = '[%s]\nlead = "inkling"\nbuild = "inkling"\nquick = "inkling"\nreview = "inkling"\n'
        cases = [
            (EXAMPLE_TEXT + "\n" + block % "models.qwen3.5", "models", "qwen3.5"),
            (EXAMPLE_TEXT + "\n" + block % "models.gemma.4", "models", "gemma.4"),  # next to a real "gemma"
            (EXAMPLE_TEXT + "\n" + block % "models.gpt.4.1", "models", "gpt.4.1"),
            (EXAMPLE_TEXT + "\n[models.qwen3.5]\n", "models", "qwen3.5"),
            (EXAMPLE_TEXT + "\n" + preset % "presets.fast.v2", "presets", "fast.v2"),
            (EXAMPLE_TEXT + '\n[providers.my.corp]\nbase_url = "http://h/v1"\n', "providers", "my.corp"),
            (
                self.edited(("[models.gemma]", "[models.gemma4.1]")).replace('"gemma"', '"gemma4.1"'),
                "models",
                "gemma4.1",
            ),
        ]
        for text, kind, name in cases:
            with self.subTest(name=name):
                found = self.problems(text)
                self.assertTrue(found[0].startswith("%s.%s: " % (kind, name)), found)
                self.assertIn('[%s."%s"]' % (kind, name), found[0])
                if text.endswith("[models.qwen3.5]\n"):  # an empty block also lacks its model_id
                    self.assertTrue(found.pop().startswith("models.qwen3.5.model_id: "), found)
                self.assertEqual(len(found), 1, found)

    def test_the_advice_for_a_name_with_a_dot_works(self) -> None:
        text = self.edited(("[models.gemma]", '[models."gemma4.1"]'), ("[presets.nemotron]", '[presets."my.set"]'))
        text = text.replace('"gemma"', '"gemma4.1"').replace('default_preset = "nemotron"', 'default_preset = "my.set"')
        cfg = self.load(text + '\n[models."gemma4.1".sampling]\ntop_p = 0.9\n')
        self.assertEqual(cfg.models["gemma4.1"].sampling, {"top_p": 0.9})
        self.assertEqual(cfg.presets["my.set"]["quick"], "gemma4.1")

    def test_mistakes_inside_a_dotted_block_are_reported_too(self) -> None:
        problems = self.problems(EXAMPLE_TEXT + '\n[models.qwen3.5]\nthinkng = "off"\ncontext = 262144\n')
        self.assertEqual(
            [line.partition(": ")[0] for line in problems],
            ["models.qwen3.5", "models.qwen3.5.thinkng", "models.qwen3.5.model_id"],
        )

    def test_a_forgotten_quote_on_a_sub_table_does_not_hide_the_model(self) -> None:
        text = EXAMPLE_TEXT + (
            '\n[models.qwen3.5.sampling]\ntop_p = 0.9\n[models."qwen3.5"]\nmodel_id = "a/b"\ncontext = 262144\n'
        )
        self.assertTrue(self.problem(text).startswith("models.qwen3.5: "))

    def test_a_misspelled_sub_table_is_not_taken_for_a_dotted_name(self) -> None:
        problem = self.problem(EXAMPLE_TEXT + "\n[models.gemma.samplng]\ntop_p = 0.9\n")
        self.assertTrue(problem.startswith("models.gemma.samplng: "), problem)
        self.assertIn('"sampling"', problem)

    def test_missing_or_misplaced_sections(self) -> None:
        self.assertEqual(
            [line.partition(":")[0] for line in self.problems("")],
            ["providers", "provider", "models", "presets", "routing.default_preset", "translation.translator"],
        )
        for old, new, path in (
            ("[providers.corp]", "[[providers.corp]]", "providers.corp"),
            ("[routing]\n", "[[routing]]\n", "routing"),
        ):
            with self.subTest(path=path):
                found = self.problems(self.edited((old, new), text=MINIMAL))
                self.assertTrue(found[0].startswith(path + ": "), found)

    def test_a_key_written_in_the_file_is_never_repeated(self) -> None:
        secret = "Sk0Secret0Value0123456789"
        for change, path in (
            (('"LLMSWITCH_COMPANY_KEY"', '"%s"' % secret), "providers.company.api_key_env"),
            (('anthropic = "auto"', 'anthropic = "%s"' % secret), "providers.company.anthropic"),
            (('anthropic = "auto"', 'api_key = "%s"' % secret), "providers.company.api_key"),
            (('provider = "deepinfra"', 'provider = "%s"' % secret), "provider"),
        ):
            with self.subTest(path=path):
                problem = self.problem(self.edited(change))
                self.assertTrue(problem.startswith(path + ": "), problem)
                self.assertNotIn(secret, problem)


class FileTest(ConfigCase):
    def test_missing_file(self) -> None:
        with self.assertRaises(ConfigError) as ctx:
            load_config(self.path)
        self.assertIn(str(self.path), str(ctx.exception))
        self.assertIn("config.example.toml", str(ctx.exception))

    def test_unreadable_file(self) -> None:
        self.path.mkdir()
        with self.assertRaises(ConfigError):
            load_config(self.path)

    def test_syntax_error_names_the_line_but_not_its_text(self) -> None:
        problem = self.problem('provider = "deepinfra"\nkey = hunter2\n')
        self.assertIn("2번째 줄", problem)
        self.assertNotIn("hunter2", problem)

    def test_repeated_key_is_explained(self) -> None:
        for text in ('provider = "a"\nprovider = "b"\n', "[limits]\n[limits]\n"):
            with self.subTest(text=text):
                problem = self.problem(text)
                self.assertIn("2번째 줄", problem)
                self.assertIn("두 번", problem)

    def test_singular_provider_table_names_the_right_table(self) -> None:
        for text in (
            MINIMAL.replace("[providers.corp]", "[provider.corp]"),
            MINIMAL.replace('provider = "corp"\n', "").replace("[providers.corp]", "[provider.corp]"),
        ):
            with self.subTest(text=text[:30]):
                found = "\n".join(self.problems(text))
                self.assertIn("[providers.", found)
                self.assertIn("providers", found)
                self.assertNotIn("두 번", found)

    def test_the_singular_advice_stands_alone(self) -> None:
        """Nothing else is wrong with these files, and other mistakes in them are still named."""
        singular = MINIMAL.replace("[providers.corp]", "[provider.corp]")
        without_choice = singular.replace('provider = "corp"\n', "")
        for text in (singular, without_choice, without_choice.replace('"org/small"', '"org/small"\nprovider = "corp"')):
            with self.subTest(text=text[:60]):
                self.assertIn("[providers.이름]", self.problem(text))
        found = self.problems(without_choice.replace("/v1", "/v2").replace("[routing]", "[routing]\nzzz = 1"))
        self.assertEqual(
            [line.partition(":")[0] for line in found], ["provider", "providers.corp.base_url", "routing.zzz"]
        )

    def test_the_singular_advice_does_not_hide_another_mistake(self) -> None:
        for text, line in (
            ("provider = hunter2\n[provider.corp]\n", 1),
            ("[provider.corp]\nkey = hunter2\n", 2),
            ("[provider.corp\n", 1),
            ("[provider.corp]\n[limits]\n[limits]\n", 3),
        ):
            with self.subTest(text=text[:40]):
                problem = self.problem(text)
                self.assertIn("%d번째 줄" % line, problem)
                self.assertNotIn("[provider", problem)
                self.assertNotIn("hunter2", problem)

    def test_sampling_must_be_json(self) -> None:
        for value in ("1979-05-27", "nan", "inf", "-inf", "[1, nan]", "{ a = 1979-05-27T07:32:00Z }"):
            with self.subTest(value=value):
                text = MINIMAL.replace(
                    'model_id = "org/small"', 'model_id = "org/small"\nsampling = { x = %s }' % value
                )
                problem = self.problem(text)
                self.assertTrue(problem.startswith("models.small.sampling: "), problem)

    def test_any_parse_failure_is_a_config_error(self) -> None:
        for text in ("x = " + "9" * 10000 + "\n", "x = " + "[" * 100000 + "\n", "x = " + "{a=" * 20000 + "\n"):
            with self.subTest(text=text[:12]):
                self.assertTrue(self.problems(text))

    def test_numbers_too_long_to_use_are_config_errors(self) -> None:
        digits, hexadecimal = "9" * 400, "0x" + "f" * 6000  # Python cannot turn the second one into text
        for change, path in (
            (("first_output_timeout_s = 75", "first_output_timeout_s = " + digits), "routing.first_output_timeout_s"),
            (("total_wait_s = 240", "total_wait_s = " + hexadecimal), "routing.total_wait_s"),
            (("output = 65536", "output = " + hexadecimal), "models.nemotron.output"),
            (("context = 1048576", "context = " + hexadecimal), "models.nemotron.context"),
            (("context = 1048576", "context = 262144\nparallel = " + hexadecimal), "models.nemotron.parallel"),
            (
                ("context = 1048576", "context = 262144\nsampling = { x = %s }" % hexadecimal),
                "models.nemotron.sampling",
            ),
        ):
            with self.subTest(path=path):
                problem = self.problem(self.edited(change))
                self.assertTrue(problem.startswith(path + ": "), problem[:200])
                self.assertLess(len(problem), 300)

    def test_tables_nested_without_end_are_a_config_error(self) -> None:
        for depth in (900, 5000):
            with self.subTest(depth=depth):
                self.assertTrue(self.problems(MINIMAL + "[models%s]\n" % (".a" * depth)))

    def test_other_encodings(self) -> None:
        for encoding in ("cp949", "utf-16"):
            with self.subTest(encoding=encoding):
                self.path.write_bytes("# 회사\n".encode(encoding))
                with self.assertRaises(ConfigError) as ctx:
                    load_config(self.path)
                self.assertIn("UTF-8", str(ctx.exception))


class ApiKeyTest(unittest.TestCase):
    NAME = "LLMSWITCH_TEST_KEY"

    def registry(self, values: dict[str, str]) -> Callable[[str], str]:
        return lambda name: values.get(name, "")

    def test_process_environment_comes_first(self) -> None:
        spec = make_spec(api_key_env=self.NAME)
        stored = self.registry({self.NAME: "from-registry"})
        self.assertEqual(spec.api_key({self.NAME: "from-env"}, stored), "from-env")
        self.assertEqual(spec.api_key({}, stored), "from-registry")
        self.assertEqual(spec.api_key({self.NAME: " "}, stored), "from-registry")
        self.assertEqual(spec.api_key({}, self.registry({})), "")

    def test_surrounding_blanks_are_removed(self) -> None:
        """A pasted line end would make the request header invalid."""
        spec = make_spec(api_key_env=self.NAME)
        self.assertEqual(spec.api_key({self.NAME: " k1\r\n"}), "k1")
        self.assertEqual(spec.api_key({}, self.registry({self.NAME: "k2 "})), "k2")

    def test_an_explicit_environment_is_complete(self) -> None:
        spec = make_spec(api_key_env=self.NAME)
        with mock.patch.object(winenv, "stored_env", side_effect=AssertionError("registry read")):
            self.assertEqual(spec.api_key({}), "")

    def test_default_lookup_is_process_then_registry(self) -> None:
        spec = make_spec(api_key_env=self.NAME)
        with (
            mock.patch.dict(os.environ, {self.NAME: "from-env"}),
            mock.patch.object(winenv, "stored_env", return_value="from-registry") as stored,
        ):
            self.assertEqual(spec.api_key(), "from-env")
            stored.assert_not_called()
            del os.environ[self.NAME]
            self.assertEqual(spec.api_key(), "from-registry")
            stored.assert_called_once_with(self.NAME)

    def test_no_key_configured(self) -> None:
        with mock.patch.object(winenv, "stored_env", side_effect=AssertionError("registry read")):
            self.assertEqual(make_spec().api_key(), "")


class StoredEnvTest(unittest.TestCase):
    def test_user_value_wins_over_machine_value(self) -> None:
        values = {("HKEY_CURRENT_USER", "A"): "user", ("HKEY_LOCAL_MACHINE", "A"): "machine"}
        asked: list[tuple[str, str]] = []

        def read(hive: str, path: str, name: str) -> str:
            asked.append((hive, path))
            return values.get((hive, name), "")

        self.assertEqual(winenv.stored_env("A", read), "user")
        del values[("HKEY_CURRENT_USER", "A")]
        asked.clear()
        self.assertEqual(winenv.stored_env("A", read), "machine")
        self.assertEqual(
            asked,
            [
                ("HKEY_CURRENT_USER", "Environment"),
                ("HKEY_LOCAL_MACHINE", r"SYSTEM\CurrentControlSet\Control\Session Manager\Environment"),
            ],
        )
        self.assertEqual(winenv.stored_env("B", read), "")

    def test_the_values_of_user_and_machine_can_be_told_apart(self) -> None:
        values = {("HKEY_CURRENT_USER", "A"): "user", ("HKEY_LOCAL_MACHINE", "A"): "machine"}

        def read(hive: str, path: str, name: str) -> str:
            return values.get((hive, name), "")

        self.assertEqual(winenv.saved_env("A", read), ("user", "machine"))
        self.assertEqual(winenv.saved_env("B", read), ("", ""))

    @unittest.skipUnless(sys.platform == "win32", "Windows only")
    def test_reads_the_real_machine_environment(self) -> None:
        """Read only: these two variables exist on every Windows installation."""
        self.assertEqual(winenv.stored_env("OS"), "Windows_NT")
        self.assertEqual(winenv.saved_env("OS")[1], "Windows_NT")
        self.assertNotIn("%", winenv.stored_env("windir"))
        self.assertEqual(winenv.stored_env("LLMSWITCH_NO_SUCH_VARIABLE"), "")


if __name__ == "__main__":
    unittest.main()
