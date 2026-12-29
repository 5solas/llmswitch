"""Tests for the guided checks: one broken setting at a time, against a fake provider."""

from __future__ import annotations

import re
import socket
import tempfile
import threading
import time
import tomllib
import unittest
from collections.abc import Callable, Mapping, Sequence
from dataclasses import replace
from http.server import ThreadingHTTPServer
from pathlib import Path
from typing import Any
from unittest.mock import patch

from llmswitch import check, daemon, probe
from llmswitch.advice import meanwhile
from llmswitch.bypass import installed_routes
from llmswitch.check import compare_models, format_findings, run_checks
from llmswitch.config import ROLES, TOOLS, Config, load_config
from llmswitch.contracts import Finding
from llmswitch.daemon import RelayStatus
from llmswitch.errors import InstallError
from llmswitch.install.originals import UnreadableRecord, originals_dir
from llmswitch.modelnames import closest, resembling, short_name
from llmswitch.probe import Facts, TimeLimits
from tests.fakes.fake_provider import FakeModel, FakeProvider
from tests.helpers import example_config
from tests.server_helpers import ANY_ROLE

KEY = "sk-very-secret-value"
KEY_ENV = "LLMSWITCH_COMPANY_KEY"
NEMOTRON = "nvidia/NVIDIA-Nemotron-3.5-Super-VL"
GEMMA = "google/gemma-4-26B-A4B-it"
INKLING = "thinkingmachines/Inkling-2-Small"
IDS = {"nemotron": NEMOTRON, "gemma": GEMMA, "inkling": INKLING}
OK, WARN, FAIL, UNKNOWN = "정상", "주의", "실패", "확인 못 함"
SKIPPED = "설치 안 됨 (건너뜀)"
HERE, USER, MACHINE = "이 터미널", "사용자 환경 변수", "시스템 환경 변수"  # where a variable can be wrong

CONFIG = """\
provider = "company"

[providers.company]
base_url = "%(url)s"
api_key_env = "LLMSWITCH_COMPANY_KEY"
anthropic = "auto"

[models.nemotron]
model_id = "nvidia/NVIDIA-Nemotron-3.5-Super-VL"
thinking = "high"
context = 262144
translate = true

[models.gemma]
model_id = "google/gemma-4-26B-A4B-it"
thinking = "off"
context = 262144

[models.inkling]
model_id = "thinkingmachines/Inkling-2-Small"
thinking = "high"
context = 262144

[presets.nemotron]
lead = "nemotron"
build = "nemotron"
quick = "gemma"
review = "inkling"

[presets.no-inkling]
lead = "nemotron"
build = "nemotron"
quick = "gemma"
review = "nemotron"

[routing]
default_preset = "nemotron"
fallback = ["nemotron", "inkling", "gemma"]

[translation]
translator = "gemma"
"""


def english(text: str, direction: str) -> str:
    return "Modify only this file and do not touch any other file."


def healthy(**models: FakeModel) -> FakeProvider:
    """A provider where everything works, except for the models given here."""
    known = {IDS[name]: models.get(name, FakeModel()) for name in IDS}
    return FakeProvider(known, key=KEY, translate=english)


def follow(text: str, fix: str) -> str:
    """config.toml after doing literally what ``fix`` says: the shown lines replace their keys in the shown tables."""
    blocks = re.findall(r"\[([^\]]+)\] 묶음에서 이 줄[^\n]*\n((?:  \w+ = [^\n]+(?:\n|$))+)", fix)
    assert blocks, fix
    for table, block in blocks:
        lines = [line.strip() for line in block.splitlines()]
        keys = [line.partition(" = ")[0] for line in lines]
        head, _, rest = text.partition("[%s]\n" % table)
        body, gap, tail = rest.partition("\n\n")
        kept = [old for old in body.splitlines() if old.partition(" = ")[0] not in keys]
        text = head + "[%s]\n" % table + "\n".join([*kept, *lines]) + gap + tail
    return text


def number(finding: Finding) -> int:
    return int(finding.title.partition(".")[0])


def saved_as(**variables: tuple[str, str]) -> Callable[[str], tuple[str, str]]:
    """Variables saved in Windows as (the user's value, the machine's value)."""
    return lambda name: variables.get(name, ("", ""))


def all_relayed(cfg: Config, tool: str) -> list[tuple[str, bool]]:
    return [("%s.model" % tool, True), ("%s.url" % tool, True)]


class Started:
    """A call that runs in a thread from the start of the module, so that its wait overlaps with the other tests."""

    def __init__(self, call: Callable[[], list[Finding]]) -> None:
        self._call = call
        self._outcome: list[Finding] | BaseException = []
        self._thread = threading.Thread(target=self._run, daemon=True)
        self._thread.start()

    def _run(self) -> None:
        try:
            self._outcome = self._call()
        except BaseException as exc:
            self._outcome = exc

    def result(self) -> list[Finding]:
        self._thread.join()
        if isinstance(self._outcome, BaseException):
            raise self._outcome
        return self._outcome


class CheckCase(unittest.TestCase):
    def setUp(self) -> None:
        # The default of 5 overflows when a check opens many connections at once; Windows then resends after 0.25 s.
        self.enterContext(patch.object(ThreadingHTTPServer, "request_queue_size", 256))
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.path = Path(folder.name) / "config.toml"

    def serve(self, provider: FakeProvider) -> FakeProvider:
        provider.__enter__()
        self.addCleanup(provider.__exit__)
        self.write(CONFIG % {"url": provider.base_url})
        return provider

    def write(self, text: str) -> None:
        self.path.write_text(text, encoding="utf-8")

    def edit(self, old: str, new: str) -> None:
        text = self.path.read_text(encoding="utf-8")
        self.assertIn(old, text)
        self.write(text.replace(old, new))

    def follow(self, finding: Finding) -> None:
        self.write(follow(self.path.read_text(encoding="utf-8"), finding.fix))

    def run_checks(self, **changes: Any) -> list[Finding]:
        """The findings; every one of them must hold the key back and tell what to do or why it is unknown."""
        options: dict[str, Any] = {
            "env": {KEY_ENV: KEY},
            "relay": lambda: RelayStatus(True, "중계기가 실행 중입니다.", 1, "0.1.0", str(self.path)),
            "routes": all_relayed,
            "which": lambda name: name,  # every tool is on this PC
            "outdated": lambda cfg, tools: {tool: False for tool in tools},  # as after `llm install`
        }
        findings = run_checks(load_config(self.path), **(options | changes))
        self.assertNotIn(KEY, format_findings(findings))
        for finding in findings:
            if finding.status in (WARN, FAIL):
                self.assertTrue(finding.fix, finding)
            if finding.status == UNKNOWN:
                self.assertTrue(finding.detail, finding)
        return findings

    def only(self, findings: Sequence[Finding], item: int, status: str, unknown: Sequence[int] = ()) -> Finding:
        """The one finding that is wrong. The items ``unknown`` could not be checked; everything else is fine."""
        wrong = [finding for finding in findings if finding.status not in (OK, UNKNOWN)]
        self.assertEqual([(number(f), f.status) for f in wrong], [(item, status)], findings)
        self.assertEqual({number(f) for f in findings if f.status == UNKNOWN}, set(unknown), findings)
        return wrong[0]

    def assert_fine(self, findings: Sequence[Finding]) -> None:
        self.assertEqual([f for f in findings if f.status != OK], [])

    def assert_unknown(self, findings: Sequence[Finding], *items: int) -> None:
        """Nothing is wrong; exactly ``items`` could not be checked."""
        self.assertEqual({(number(f), f.status) for f in findings if f.status != OK}, {(n, UNKNOWN) for n in items})


class TestHealthySetup(CheckCase):
    def test_fourteen_items_in_order_and_all_fine(self) -> None:
        provider = self.serve(healthy(**{name: FakeModel(first_delay_s=0.05) for name in IDS}))
        findings = self.run_checks()
        self.assert_fine(findings)
        self.assertEqual(list(dict.fromkeys(number(f) for f in findings)), list(range(1, 15)))
        self.assertGreater(provider.most_at_once, 1)

    def test_calls_are_small_and_carry_the_configured_thinking(self) -> None:
        provider = self.serve(healthy())
        self.run_checks()
        chats = [body for body in provider.bodies("/v1/chat/completions") if "temperature" not in body]
        long = [body for body in chats if body["max_tokens"] > 1024]  # asks whether the server takes ``output``
        self.assertEqual(sorted(body["model"] for body in long), sorted(IDS.values()))
        self.assertTrue(all(body["max_tokens"] == 16384 and body["stream"] for body in long))  # to hang up early
        streamed = {body["model"]: body["reasoning_effort"] for body in chats if body.get("stream")}
        self.assertEqual(streamed, {NEMOTRON: "high", GEMMA: "none", INKLING: "high"})

    def test_default_limits_end_within_90_seconds(self) -> None:
        limits = TimeLimits()
        self.assertLessEqual(limits.models + limits.chat + limits.features, 86)  # and 3.5 s for the relay

    def test_server_without_key(self) -> None:
        provider = healthy()
        provider.key = ""
        self.serve(provider)
        self.edit('api_key_env = "%s"' % KEY_ENV, 'api_key_env = ""')
        self.assert_fine(self.run_checks(env={}))


class TestAddressKeyAndConnection(CheckCase):
    refused_port: Started

    @classmethod
    def setUpClass(cls) -> None:
        """A closed port takes Windows 2 s to report as refused, which is the time of many other tests."""
        folder = tempfile.TemporaryDirectory()
        case = CheckCase("run_checks")
        case.path = Path(folder.name) / "config.toml"
        case.write(CONFIG % {"url": "http://127.0.0.1:9/v1"})

        def run() -> list[Finding]:
            with folder:
                return case.run_checks()

        cls.refused_port = Started(run)
        cls.addClassCleanup(cls.refused_port.result)

    def test_placeholder_left_in_the_address(self) -> None:
        self.write(CONFIG % {"url": "http://CHANGE-ME:8000/v1"})
        finding = self.only(self.run_checks(), 1, FAIL, unknown=(3, 4, 5, 6, 7, 8, 9, 13))
        self.assertIn("[providers.company]", finding.fix)
        self.assertRegex(finding.fix, r'\n  base_url = "http://\S+:8000/v1"')

    def test_unused_provider_may_keep_its_placeholder(self) -> None:
        self.serve(healthy())
        self.edit("[models.nemotron]", '[providers.other]\nbase_url = "http://CHANGE-ME:8000/v1"\n\n[models.nemotron]')
        self.assert_fine(self.run_checks())

    def test_placeholder_in_the_claude_address(self) -> None:
        self.serve(healthy())
        self.edit('anthropic = "auto"', 'anthropic = "native"\nanthropic_url = "http://CHANGE-ME:8000/v1"')
        finding = self.only(self.run_checks(), 1, FAIL, unknown=(3, 4, 5, 6, 7, 8, 9, 13))
        self.assertIn("\n  anthropic_url = ", finding.fix)

    def test_placeholder_in_a_model_id(self) -> None:
        self.serve(healthy())
        self.edit(INKLING, "CHANGE-ME")
        finding = self.only(self.run_checks(), 1, FAIL, unknown=(4, 5, 6, 7, 8, 13))
        self.assertIn("[models.inkling]", finding.fix)
        self.assertIn("\n  model_id = ", finding.fix)

    def test_missing_key(self) -> None:
        provider = self.serve(healthy())
        finding = self.only(self.run_checks(env={}), 2, FAIL, unknown=(3, 4, 5, 6, 7, 8, 9, 13))
        self.assertIn('setx %s "' % KEY_ENV, finding.fix)
        self.assertIn("새 터미널", finding.fix)
        self.assertIn('api_key_env = ""', finding.fix)
        self.assertEqual(provider.requests, [])

    def test_key_saved_in_windows_after_this_terminal_was_opened(self) -> None:
        self.serve(healthy())
        self.assert_fine(self.run_checks(env={}, stored=lambda name: {KEY_ENV: KEY}.get(name, "")))

    def test_key_that_cannot_be_a_key(self) -> None:
        self.serve(healthy())
        for value in ("여기에-키", "sk with space"):
            with self.subTest(value=value):
                findings = self.run_checks(env={KEY_ENV: value})
                finding = self.only(findings, 2, FAIL, unknown=(3, 4, 5, 6, 7, 8, 9, 13))
                self.assertIn("setx", finding.fix)
                self.assertIn("\n  llm stop\n  llm start", finding.fix)
                self.assertNotIn(value, finding.detail)

    def test_wrong_key_and_no_connection_are_explained_differently(self) -> None:
        wrong = "sk-some-wrong-value"
        for public_list in (False, True):  # DeepInfra lists its models to anyone, so only a chat shows the bad key
            with self.subTest(public_list=public_list):
                provider = healthy()
                provider.public_list = public_list
                self.serve(provider)
                findings = self.run_checks(env={KEY_ENV: wrong})
                unknown = (6, 7, 8, 9, 13) if public_list else (4, 5, 6, 7, 8, 9, 13)
                rejected = self.only(findings, 3, FAIL, unknown=unknown)
                self.assertIn("401", rejected.detail)
                self.assertIn('setx %s "' % KEY_ENV, rejected.fix)
                self.assertIn("새 터미널", rejected.fix)
                # A running relay keeps the old key, so it has to be started again from the new terminal.
                self.assertIn("\n  llm stop\n  llm start", rejected.fix.partition("새 터미널")[2])
                self.assertNotIn("base_url", rejected.fix)
                self.assertNotIn(wrong, format_findings(findings))

        offline = self.only(self.refused_port.result(), 3, FAIL, unknown=(4, 5, 6, 7, 8, 9, 13))
        self.assertIn("http://127.0.0.1:9/v1", offline.detail)
        self.assertRegex(offline.fix, r'\n  base_url = "')
        self.assertNotIn("setx", offline.fix)

    def test_rejected_without_any_key_configured(self) -> None:
        self.serve(healthy())
        self.edit('api_key_env = "%s"' % KEY_ENV, 'api_key_env = ""')
        finding = self.only(self.run_checks(env={}), 3, FAIL, unknown=(4, 5, 6, 7, 8, 9, 13))
        self.assertIn('\n  api_key_env = "%s"' % KEY_ENV, finding.fix)
        self.assertIn('setx %s "' % KEY_ENV, finding.fix)

    def test_address_of_something_else(self) -> None:
        provider = healthy()
        provider.list_body = "<html>login</html>"
        self.serve(provider)
        finding = self.only(self.run_checks(), 3, FAIL, unknown=(4, 5, 6, 7, 8, 9, 13))
        self.assertIn("\n  base_url = ", finding.fix)

    def test_address_with_a_wrong_path(self) -> None:
        provider = self.serve(healthy())
        self.edit(provider.base_url, provider.base_url.replace("/v1", "/llm/v1"))
        finding = self.only(self.run_checks(), 3, FAIL, unknown=(4, 5, 6, 7, 8, 9, 13))
        self.assertIn("404", finding.detail)
        self.assertIn("\n  base_url = ", finding.fix)

    def test_server_in_trouble(self) -> None:
        provider = healthy()
        provider.list_status = 503
        self.serve(provider)
        finding = self.only(self.run_checks(), 3, FAIL, unknown=(4, 5, 6, 7, 8, 9, 13))
        self.assertIn("503", finding.detail)
        self.assertIn("llm check", finding.fix)

    def test_gateway_without_a_model_list_still_gets_the_other_checks(self) -> None:
        provider = healthy()
        provider.list_status = 404
        self.serve(provider)
        self.assert_unknown(self.run_checks(), 4, 5)

    def test_hanging_server_ends_in_time(self) -> None:
        for part, item, unknown in (("models", 3, (4, 5, 6, 7, 8, 9, 13)), ("chat", 13, (6, 7, 8, 9))):
            with self.subTest(part=part):
                provider = healthy()
                provider.hang = (part,)
                self.serve(provider)
                started = time.monotonic()
                findings = self.run_checks(limits=TimeLimits(models=0.5, chat=0.5, features=0.5))
                self.assertLess(time.monotonic() - started, 2.5)
                self.only(findings, item, FAIL, unknown=unknown)

    def test_slow_feature_is_not_called_broken(self) -> None:
        provider = healthy()
        provider.hang = ("tools", "messages")
        self.serve(provider)
        self.assert_unknown(self.run_checks(limits=TimeLimits(models=1, chat=1, features=1)), 6, 8)


class TestModels(CheckCase):
    def test_wrong_model_id_offers_the_closest_and_the_line_works(self) -> None:
        self.serve(healthy())
        self.edit(GEMMA, "google/gemma-4-26b-it")
        finding = self.only(self.run_checks(), 4, FAIL, unknown=(5, 6, 7, 8, 9, 13))
        self.assertIn("gemma", finding.title)
        self.assertIn("[models.gemma]", finding.fix)
        self.assertIn('\n  model_id = "%s"' % GEMMA, finding.fix)
        warning = finding.fix.partition("\n  model_id")[0]
        self.assertIn("다른 모델", warning)
        self.assertIn("공지", warning)
        self.follow(finding)
        self.assert_fine(self.run_checks())

    def test_the_same_name_in_other_letter_case_is_not_called_another_model(self) -> None:
        self.serve(healthy())
        self.edit(GEMMA, GEMMA.lower())
        finding = self.only(self.run_checks(), 4, FAIL, unknown=(5, 6, 7, 8, 9, 13))
        self.assertIn('\n  model_id = "%s"' % GEMMA, finding.fix)
        self.assertNotIn("다른 모델입니다", finding.fix)

    def test_model_unlike_anything_on_the_server_lists_what_there_is(self) -> None:
        self.serve(healthy())
        self.edit(INKLING, "zzz/qqq")
        finding = self.only(self.run_checks(), 4, FAIL, unknown=(5, 6, 7, 8, 13))
        self.assertIn(NEMOTRON, finding.fix)
        self.assertIn("\n  llm use no-inkling", finding.fix)

    def test_context_above_the_server_gives_the_servers_number(self) -> None:
        for key in ("max_model_len", "context_length", "metadata.context_length"):
            with self.subTest(key=key):
                self.serve(healthy(gemma=FakeModel(context=131072, context_key=key)))
                finding = self.only(self.run_checks(), 5, FAIL)
                self.assertIn("[models.gemma]", finding.fix)
                self.assertIn("\n  context = 131072", finding.fix)
                self.follow(finding)
                self.assert_fine(self.run_checks())

    def test_shorter_context_for_quick_alone_is_no_trouble_for_the_other_roles(self) -> None:
        self.serve(healthy(gemma=FakeModel(context=65536)))
        finding = self.only(self.run_checks(), 5, FAIL)
        self.assertIn("quick 46694", finding.detail)
        self.assertNotIn("lead", finding.detail)
        self.assertNotIn("Hermes", finding.detail + finding.fix)
        self.follow(finding)
        self.assert_fine(self.run_checks())

    def test_context_that_shortens_the_long_work_says_why_and_warns_hermes(self) -> None:
        self.serve(healthy(nemotron=FakeModel(context=65536)))
        finding = self.only(self.run_checks(), 5, FAIL)
        self.assertIn("lead 46694, build 46694, review 46694, compact 46694", finding.detail)  # (65536 - 16384) * 95 %
        self.assertNotIn("quick", finding.detail)
        self.assertIn("여유", finding.detail)  # why it differs from the number the user typed
        self.assertNotIn("(으)로", finding.detail)
        self.assertIn("Hermes", finding.detail)
        self.assertIn("64000", finding.detail)
        self.assertIn("쓸 수 없", finding.fix)  # 65536 is too short for any output
        self.assertIn("다른 도구", finding.fix)
        self.assertIn("83753", finding.fix)  # what the server's owner is asked for
        self.assertTrue(finding.fix.rstrip().endswith("llm install"), finding.fix)
        self.assertEqual(finding.fix.count("llm install"), 1)
        self.assertIn("65536에서", finding.detail)  # the number the reason is about

    def test_tiny_output_is_not_offered(self) -> None:
        self.serve(healthy(nemotron=FakeModel(context=67400)))
        finding = self.only(self.run_checks(), 5, FAIL)
        self.assertNotIn("output = 31", finding.fix)
        self.assertIn("쓸 수 없", finding.fix)

    def test_lowered_context_leaves_no_trap_when_hermes_is_not_here(self) -> None:
        self.serve(healthy(nemotron=FakeModel(context=65536)))
        findings = self.run_checks(which=lambda name: None if name == "hermes" else name)
        finding = self.only([f for f in findings if f.status != SKIPPED], 5, FAIL)
        self.assertNotIn("Hermes", finding.detail + finding.fix)

    def test_lowered_context_names_the_output_that_keeps_hermes_going(self) -> None:
        self.serve(healthy(nemotron=FakeModel(context=70000)))
        finding = self.only(self.run_checks(), 5, FAIL)
        self.assertIn("2631", finding.fix)  # 70000 - 67369: the longest answer that still gives 64000 to Hermes
        self.assertIn("output = 2631", finding.fix)
        self.assertNotIn("이 서버가 받는 길이", finding.fix)
        self.assertNotIn("[models.gemma]", finding.fix)  # which only has "quick"

    def test_hermes_that_would_not_start_gets_the_context_that_is_enough(self) -> None:
        self.serve(healthy())
        self.edit("context = 262144\ntranslate", "context = 65536\ntranslate")
        finding = self.only(self.run_checks(), 5, FAIL)
        self.assertIn("hermes", finding.title)
        self.assertIn("시작하지 않", finding.detail)
        self.assertIn("46694", finding.detail)
        self.assertIn("83753", finding.fix)  # 16384 + 64000 / 95 %
        self.assertIn("262144", finding.fix)  # what the server takes

    def test_hermes_that_would_not_start_on_a_server_that_cannot_do_more(self) -> None:
        self.serve(
            healthy(nemotron=FakeModel(context=70000), gemma=FakeModel(context=70000), inkling=FakeModel(context=70000))
        )
        self.edit("context = 262144", "context = 70000")
        finding = self.only(self.run_checks(), 5, FAIL)
        self.assertIn("2631", finding.fix)  # an output of 70000 - 67369 would do
        self.assertIn("다른 도구", finding.fix)

    def test_short_context_with_a_server_that_was_not_asked_still_gives_a_report(self) -> None:
        self.write(CONFIG % {"url": "http://CHANGE-ME:8000/v1"})
        self.edit("context = 262144", "context = 65536")
        self.assertIn((1, FAIL), [(number(f), f.status) for f in self.run_checks()])
        self.serve(healthy())
        self.edit("context = 262144", "context = 65536")
        self.assertIn((2, FAIL), [(number(f), f.status) for f in self.run_checks(env={})])

    def test_server_that_tells_no_limit_is_not_quoted_as_having_one(self) -> None:
        self.serve(
            healthy(nemotron=FakeModel(context=None), gemma=FakeModel(context=None), inkling=FakeModel(context=None))
        )
        self.edit("context = 262144", "context = 65536")
        text = " ".join(f.detail + f.fix for f in self.run_checks() if f.status in (WARN, FAIL))
        self.assertIn("83753", text)  # what the context must be, with the present output
        self.assertIn("서버 담당자", text)
        self.assertNotIn("서버는 65536", text)
        self.assertNotIn("받는 길이(65536)", text)
        self.assertNotIn("쓸 수 없", text)

    def test_one_silent_model_does_not_set_the_servers_limit(self) -> None:
        self.serve(healthy(gemma=FakeModel(context=None)))
        self.edit("context = 262144", "context = 65536")
        self.edit("context = 65536\n\n[models.inkling]", "context = 90000\n\n[models.inkling]")
        text = " ".join(f.detail + f.fix for f in self.run_checks() if f.status in (WARN, FAIL))
        self.assertNotIn("서버는 90000", text)

    def test_server_that_cannot_be_reached_is_not_quoted_as_having_a_limit(self) -> None:
        self.write(CONFIG % {"url": "http://127.0.0.1:9/v1"})
        self.edit("context = 262144", "context = 65536")
        text = " ".join(f.detail + f.fix for f in self.run_checks() if number(f) == 5)
        self.assertNotIn("서버는 65536", text)
        self.assertNotIn("받는 길이(65536)", text)

    def test_output_advice_says_where_to_type_it_and_ends_with_install(self) -> None:
        self.serve(healthy(nemotron=FakeModel(context=70000)))
        finding = self.only(self.run_checks(), 5, FAIL)
        self.assertIn("output = 2631", finding.fix)
        self.assertIn("없으면 추가", finding.fix)
        self.assertNotIn("올리고", finding.fix)
        self.assertTrue(finding.fix.rstrip().endswith("llm install"), finding.fix)

    def test_hermes_that_is_not_on_this_pc_is_not_warned_of(self) -> None:
        self.serve(healthy())
        self.edit("context = 262144\ntranslate", "context = 65536\ntranslate")
        findings = self.run_checks(which=lambda name: None if name == "hermes" else name)
        self.assertEqual([f for f in findings if number(f) == 5 and f.status != OK], [])

    @ANY_ROLE
    def test_compaction_by_a_model_that_takes_less_than_the_others_is_told(self) -> None:
        self.serve(healthy())
        self.edit('review = "inkling"\n', 'review = "inkling"\ncompact = "gemma"\n')
        self.edit('review = "nemotron"\n', 'review = "nemotron"\ncompact = "nemotron"\n')
        self.assert_fine(self.run_checks())  # as long as the others
        self.edit('thinking = "off"\ncontext = 262144', 'thinking = "off"\ncontext = 131072')
        finding = self.only(self.run_checks(), 5, WARN)
        self.assertIn("compact", finding.title)
        self.assertIn("108953", finding.detail)
        self.assertIn("233472", finding.detail)
        self.assertNotIn("[presets.no-inkling]", finding.fix)
        self.assertIn('\n  compact = "nemotron"', finding.fix)
        self.assertTrue(finding.fix.rstrip().endswith("llm install"), finding.fix)
        self.follow(finding)
        self.assert_fine(self.run_checks())

    def test_compaction_by_a_model_with_a_longer_answer_gets_a_line_that_helps(self) -> None:
        # As much context as the others, but a longer answer leaves less room for the question.
        self.serve(healthy())
        self.edit('review = "inkling"\n', 'review = "nemotron"\ncompact = "inkling"\n')
        self.edit('review = "nemotron"\n\n[routing]', 'review = "nemotron"\ncompact = "nemotron"\n\n[routing]')
        self.edit(
            'thinking = "high"\ncontext = 262144\n\n[presets',
            'thinking = "high"\ncontext = 262144\noutput = 32768\n\n[presets',
        )
        finding = self.only(self.run_checks(), 5, WARN)
        self.assertIn("compact", finding.title)
        self.follow(finding)
        self.assert_fine(self.run_checks())

    def test_answer_length_the_server_refuses(self) -> None:
        self.serve(healthy(nemotron=FakeModel(longest_answer=16384)))
        self.edit("context = 262144\ntranslate", "context = 262144\noutput = 65536\ntranslate")
        finding = self.only(self.run_checks(), 5, FAIL)
        self.assertIn("nemotron", finding.title)
        self.assertIn("65536", finding.detail)
        self.assertIn("\n  output = 16384", finding.fix)
        self.assertIn("서버 담당자", finding.fix)
        self.assertTrue(finding.fix.rstrip().endswith("llm install"), finding.fix)
        self.follow(finding)
        self.assert_fine(self.run_checks())

    def test_context_that_only_a_shorter_answer_fits_into(self) -> None:
        self.serve(healthy(nemotron=FakeModel(context=65536)))
        self.edit("context = 262144\ntranslate", "context = 262144\noutput = 65536\ntranslate")
        finding = self.only(self.run_checks(), 5, FAIL)
        self.assertIn("\n  context = 65536\n  output = 16384", finding.fix)
        self.assertNotIn("너무 짧은", finding.detail)
        self.assertIn("Hermes", finding.detail)  # not into the trap unwarned
        self.assertIn("lead 46694", finding.detail)

    def test_shorter_context_brings_the_answer_down_with_it(self) -> None:
        """With 131072 and answers of 65536 omo does not start, and Hermes does not either."""
        for limit, output, told in ((131072, 21845, 103765), (200000, 33333, 158333)):
            with self.subTest(limit=limit):
                self.serve(healthy(nemotron=FakeModel(context=limit), inkling=FakeModel(context=1048576)))
                self.edit('thinking = "high"\ncontext = 262144', 'thinking = "high"\ncontext = 262144\noutput = 65536')
                finding = self.only(self.run_checks(), 5, FAIL)
                self.assertIn("\n  context = %d\n  output = %d" % (limit, output), finding.fix)
                self.assertIn("[models.inkling]", finding.fix)  # its answers shorten what "review" may ask
                self.assertNotIn("[models.gemma]", finding.fix)
                self.assertIn("lead %d" % told, finding.detail)
                self.follow(finding)
                self.assert_fine(self.run_checks())

    def test_shorter_context_never_makes_an_answer_longer(self) -> None:
        self.serve(healthy(nemotron=FakeModel(context=131072)))
        self.edit("context = 262144\ntranslate", "context = 262144\noutput = 8192\ntranslate")
        finding = self.only(self.run_checks(), 5, FAIL)
        self.assertNotIn("output =", finding.fix)

    def test_answer_too_long_for_omo(self) -> None:
        self.serve(healthy(nemotron=FakeModel(context=150000), inkling=FakeModel(context=150000)))
        self.edit('thinking = "high"\ncontext = 262144', 'thinking = "high"\ncontext = 150000\noutput = 65536')
        finding = self.only(self.run_checks(), 5, WARN)
        self.assertIn("omo", finding.title)
        self.assertIn("output = 25000", finding.fix)
        self.assertTrue(finding.fix.rstrip().endswith("llm install"), finding.fix)
        findings = self.run_checks(which=lambda name: None if name == "omo" else name)
        self.assertEqual([f for f in findings if number(f) == 5 and f.status != OK], [])
        self.follow(finding)
        self.assert_fine(self.run_checks())

    def test_hermes_help_keeps_an_answer_that_omo_can_work_with(self) -> None:
        self.serve(healthy(nemotron=FakeModel(context=131072), inkling=FakeModel(context=131072)))
        self.edit('thinking = "high"\ncontext = 262144', 'thinking = "high"\ncontext = 131072\noutput = 65536')
        finding = self.only(self.run_checks(), 5, FAIL)  # one finding for both programs
        self.assertIn("hermes", finding.title)
        self.assertIn("output = 21845", finding.fix)

    def test_one_answer_length_at_a_time(self) -> None:
        """The length the server refuses is repaired first; what Hermes needs is counted with the new one."""
        self.serve(healthy(nemotron=FakeModel(context=131072, longest_answer=32768)))
        self.edit("context = 262144\ntranslate", "context = 131072\noutput = 65536\ntranslate")
        finding = self.only(self.run_checks(), 5, FAIL)
        self.assertIn("nemotron", finding.title)
        self.follow(finding)
        self.assert_fine(self.run_checks())

    def test_context_too_short_for_any_tool_gives_no_line(self) -> None:
        # config.toml with "context = 16384" would be refused, because the longest answer is as long.
        self.serve(healthy(inkling=FakeModel(context=16384)))
        finding = self.only(self.run_checks(), 5, FAIL)
        self.assertIn("16384", finding.detail)
        self.assertNotIn("context =", finding.fix)
        self.assertIn("%s 모델의 최대 입력 길이를 262144까지" % INKLING, finding.fix)
        self.assertIn("\n  llm use no-inkling", finding.fix)

    def test_context_the_server_does_not_tell(self) -> None:
        self.serve(healthy(gemma=FakeModel(context=None)))
        self.assert_unknown(self.run_checks(), 5)


class TestFeatures(CheckCase):
    def test_tool_calls(self) -> None:
        for mode in ("text", "none"):
            with self.subTest(mode=mode):
                self.serve(healthy(inkling=FakeModel(tools=mode)))
                finding = self.only(self.run_checks(), 6, FAIL)
                self.assertIn("inkling", finding.title)
                self.assertIn("\n  llm use no-inkling", finding.fix)
                self.assertIn("--enable-auto-tool-choice", finding.fix)

    def test_tool_failure_without_a_fitting_preset_names_roles(self) -> None:
        self.serve(healthy(gemma=FakeModel(tools="none")))
        finding = self.only(self.run_checks(), 6, FAIL)
        self.assertIn("\n  llm set quick nemotron", finding.fix)

    def test_answer_cut_while_thinking_is_not_a_tool_failure(self) -> None:
        self.serve(healthy(inkling=FakeModel(tools="cut")))
        self.assert_unknown(self.run_checks(), 6)

    def test_thinking_switch_of_the_other_style(self) -> None:
        self.serve(healthy(gemma=FakeModel(off_switch="template")))
        finding = self.only(self.run_checks(), 7, FAIL)
        self.assertIn("[models.gemma]", finding.fix)
        self.assertIn('\n  thinking_style = "template"', finding.fix)
        self.follow(finding)
        self.assert_fine(self.run_checks())

    def test_model_that_always_thinks_is_only_a_warning(self) -> None:
        self.serve(healthy(inkling=FakeModel(off_switch="")))
        finding = self.only(self.run_checks(), 7, WARN)
        self.assertIn("inkling", finding.title)

    def test_model_set_to_off_that_always_thinks_gets_a_line(self) -> None:
        self.serve(healthy(gemma=FakeModel(off_switch="")))
        finding = self.only(self.run_checks(), 7, WARN)
        self.assertIn('\n  thinking = "low"', finding.fix)

    def test_server_that_refuses_the_thinking_field(self) -> None:
        for off_switch, rejects, line in (
            ("template", ("reasoning_effort",), 'thinking_style = "template"'),
            ("", ("reasoning_effort", "chat_template_kwargs"), 'thinking = "default"'),
        ):
            with self.subTest(line=line):
                self.serve(healthy(inkling=FakeModel(off_switch=off_switch, rejects=rejects)))
                finding = self.only(self.run_checks(), 7, FAIL)
                self.assertIn("\n  " + line, finding.fix)
                self.follow(finding)
                self.assertNotIn(FAIL, {f.status for f in self.run_checks()})

    def test_server_that_refuses_to_switch_off_is_not_called_thinking_on(self) -> None:
        self.serve(healthy(inkling=FakeModel(rejects_off=True)))
        finding = self.only(self.run_checks(), 7, WARN)
        self.assertIn("inkling", finding.title)
        self.assertIn("받지 않습니다", finding.detail)
        self.assertIn("400", finding.detail)
        self.assertNotIn("생각을 계속", finding.detail)

    def test_translator_that_cannot_switch_off_still_translates(self) -> None:
        self.serve(healthy(gemma=FakeModel(rejects=("reasoning_effort", "chat_template_kwargs"))))
        finding = self.only(self.run_checks(), 7, FAIL)
        self.assertIn('\n  thinking = "default"', finding.fix)
        self.follow(finding)
        self.assert_fine(self.run_checks())

    def test_translation_that_fails_with_the_thinking_switch_points_to_it(self) -> None:
        provider = healthy(gemma=FakeModel(off_switch="template"))
        provider.translate = lambda text, direction: ""
        self.serve(provider)
        findings = [f for f in self.run_checks() if f.status == FAIL]
        self.assertEqual([number(f) for f in findings], [7, 9])
        self.assertTrue(findings[1].fix.startswith("먼저 7번(thinking 끄기)"), findings[1].fix)
        self.assertIn("\n  llm translation nemotron off", findings[1].fix)

    def test_thinking_left_to_the_model_cannot_fail(self) -> None:
        both = ("reasoning_effort", "chat_template_kwargs")
        for model in (
            FakeModel(off_switch="template"),
            FakeModel(off_switch=""),
            FakeModel(off_switch="template", rejects=("reasoning_effort",)),
            FakeModel(off_switch="", rejects=both),
        ):
            with self.subTest(model=model):
                self.serve(healthy(inkling=model))
                self.edit('Inkling-2-Small"\nthinking = "high"', 'Inkling-2-Small"\nthinking = "default"')
                findings = self.run_checks()
                self.assert_fine(findings)
                (inkling,) = (f for f in findings if number(f) == 7 and "inkling" in f.title)
                self.assertIn('"default"', inkling.detail)

    def test_busy_server_is_not_called_unable(self) -> None:
        self.serve(healthy(inkling=FakeModel(tools_status=429, messages_status=429)))
        self.assert_unknown(self.run_checks(), 6, 8)

    def test_openai_only_server(self) -> None:
        self.serve(healthy(**{name: FakeModel(messages_status=404) for name in IDS}))
        findings = self.run_checks()
        self.assert_fine(findings)
        self.assertIn("바꿔서", next(f.detail for f in findings if number(f) == 8))

        self.edit('anthropic = "auto"', 'anthropic = "native"')
        finding = self.only(self.run_checks(), 8, FAIL)
        self.assertIn("[providers.company]", finding.fix)
        self.assertIn('\n  anthropic = "convert"', finding.fix)
        self.follow(finding)
        self.assert_fine(self.run_checks())

    def test_broken_anthropic_support_is_not_hidden_by_auto(self) -> None:
        self.serve(healthy(nemotron=FakeModel(messages_status=500)))
        finding = self.only(self.run_checks(), 8, FAIL)
        self.assertIn('\n  anthropic = "convert"', finding.fix)

    def test_translation_that_lost_the_negation(self) -> None:
        provider = healthy()
        provider.translate = lambda text, direction: "Modify this file and touch the other files."
        self.serve(provider)
        finding = self.only(self.run_checks(), 9, FAIL)
        self.assertIn("\n  llm translation nemotron off", finding.fix)
        self.assertIn('\n  translator = "inkling"', finding.fix)

    def test_no_model_wants_english(self) -> None:
        provider = healthy()
        provider.translate = lambda text, direction: "broken"
        self.serve(provider)
        self.edit("translate = true", "translate = false")
        self.assert_fine(self.run_checks())

    def test_first_output_speed(self) -> None:
        for slow, advised in (("inkling", False), ("nemotron", True)):  # a review is worth the wait
            with self.subTest(slow=slow), patch.object(check, "SLOW_MS", 400):
                self.serve(healthy(**{slow: FakeModel(first_delay_s=0.8)}))
                finding = self.only(self.run_checks(), 13, WARN)
                self.assertIn(slow, finding.title)
                self.assertEqual("\n  llm set lead inkling" in finding.fix, advised)
                self.assertNotIn("llm use", finding.fix)
        self.serve(healthy(inkling=FakeModel(first_delay_s=2)))
        findings = self.run_checks(limits=TimeLimits(models=2, chat=1, features=2))
        self.assertNotIn("no-inkling", self.only(findings, 13, FAIL, unknown=(6, 7, 8)).fix)

    def test_model_that_answers_with_an_error(self) -> None:
        self.serve(healthy(inkling=FakeModel(chat_status=503)))
        finding = self.only(self.run_checks(), 13, FAIL, unknown=(6, 7, 8))
        self.assertIn("503", finding.detail)
        self.assertIn("\n  llm use no-inkling", finding.fix)

    def test_waiting_is_only_advised_when_it_helps(self) -> None:
        for status, expected in (
            (429, "llm check"),
            (502, "llm check"),
            (400, "오류 400번"),
            (402, "결제"),
            (401, "권한"),
            (403, "권한"),
        ):
            with self.subTest(status=status):
                self.serve(healthy(inkling=FakeModel(chat_status=status)))
                finding = self.only(self.run_checks(), 13, FAIL, unknown=(6, 7, 8))
                self.assertIn(expected, finding.fix)
                self.assertEqual("잠시 뒤" in finding.fix, status in (429, 502))
                if status not in (402, 429, 502):
                    self.assertIn(INKLING, finding.fix)
                self.assertIn("\n  llm use no-inkling", finding.fix)

    def test_refused_sampling_names_the_line(self) -> None:
        self.serve(healthy(inkling=FakeModel(rejects=("top_k",))))
        self.edit('model_id = "%s"' % INKLING, 'model_id = "%s"\nsampling = { top_k = 5 }' % INKLING)
        finding = self.only(self.run_checks(), 13, FAIL, unknown=(6, 7, 8))
        self.assertIn("[models.inkling] 묶음에서 sampling 줄", finding.fix)
        self.assertNotIn("잠시 뒤", finding.fix)

    def test_model_name_that_only_a_chat_shows_to_be_wrong(self) -> None:
        provider = healthy(inkling=FakeModel(chat_status=404))
        provider.list_status = 404  # a gateway without a model list
        self.serve(provider)
        finding = self.only(self.run_checks(), 13, FAIL, unknown=(4, 5, 6, 7, 8))
        self.assertIn("[models.inkling]", finding.fix)
        self.assertIn("\n  model_id = ", finding.fix)


class TestRelayToolsAndEnvironment(CheckCase):
    """These items never depend on what the server answers, so the server is asked once for all of them."""

    facts: Facts
    url: str

    @classmethod
    def setUpClass(cls) -> None:
        with patch.object(ThreadingHTTPServer, "request_queue_size", 256):
            provider = healthy()
            provider.__enter__()
        cls.addClassCleanup(provider.__exit__)
        cls.url = provider.base_url
        original = probe.probe

        async def ask(*args: Any) -> Facts:
            cls.facts = await original(*args)
            return cls.facts

        with tempfile.TemporaryDirectory() as folder, patch.object(probe, "probe", ask):
            case = CheckCase("run_checks")
            case.path = Path(folder) / "config.toml"
            case.write(CONFIG % {"url": cls.url})
            case.run_checks()

    def setUp(self) -> None:
        super().setUp()
        self.write(CONFIG % {"url": self.url})

        async def known(*args: Any) -> Facts:
            return self.facts

        self.enterContext(patch.object(probe, "probe", known))

    def test_relay_off(self) -> None:
        finding = self.only(self.run_checks(relay=lambda: RelayStatus(False, "꺼져 있습니다.")), 10, FAIL)
        self.assertIn("\n  llm start", finding.fix)

    def test_port_held_by_another_program(self) -> None:
        with socket.create_server(("127.0.0.1", 0)) as listener:
            port = listener.getsockname()[1]
            with patch.object(daemon, "ANSWER_TIMEOUT_S", 0.2):  # it listens and never answers
                status = daemon.status(port=port)
        finding = self.only(self.run_checks(relay=lambda: status), 10, FAIL)
        self.assertIn("8791", finding.detail)
        self.assertIn("\n  netstat -ano | findstr LISTENING | findstr :8791", finding.fix)
        self.assertIn('\n  tasklist /FI "PID eq ', finding.fix)
        self.assertIn("\n  taskkill /PID ", finding.fix)
        self.assertNotIn("llm start", finding.fix)

    def test_relay_with_another_config(self) -> None:
        other = str(self.path.with_name("old.toml"))
        finding = self.only(self.run_checks(relay=lambda: RelayStatus(True, "", 1, "", other)), 10, WARN)
        self.assertIn(other, finding.detail)
        self.assertIn("\n  llm stop", finding.fix)

    def test_tool_without_settings(self) -> None:
        def routes(cfg: Config, tool: str) -> list[tuple[str, bool]]:
            return [] if tool == "omp" else all_relayed(cfg, tool)

        finding = self.only(self.run_checks(routes=routes), 11, FAIL, unknown=(14,))
        self.assertIn("omp", finding.title)
        self.assertIn("\n  llm install", finding.fix)

    def test_settings_older_than_config_toml(self) -> None:
        finding = self.only(
            self.run_checks(outdated=lambda cfg, tools: {tool: tool == "omp" for tool in tools}), 11, WARN
        )
        self.assertIn("omp", finding.title)
        self.assertIn("config.toml과 다릅니다", finding.detail)
        self.assertIn("\n  llm install", finding.fix)

    def test_settings_that_cannot_be_compared(self) -> None:
        self.assert_unknown(self.run_checks(outdated=lambda cfg, tools: {tool: None for tool in tools}), 11)

    def test_damaged_install_record_gives_one_line_and_no_crash(self) -> None:
        def damaged(cfg: Config, tools: Any) -> dict[str, bool | None]:
            raise UnreadableRecord(originals_dir() / "index.json", damaged=False)

        findings = self.run_checks(outdated=damaged)
        self.assert_unknown(findings, 11)
        self.assertEqual(len([f for f in findings if number(f) == 11]), 1)
        self.assertNotIn("설치되어 있습니다", format_findings(findings))

    def test_damaged_install_record_does_not_advise_a_command_that_stops(self) -> None:
        def damaged(cfg: Config, tools: Any) -> dict[str, bool | None]:
            raise UnreadableRecord(originals_dir() / "index.json", damaged=False)

        def routes(cfg: Config, tool: str) -> list[tuple[str, bool]]:
            return [("model", False)] if tool == "omp" else all_relayed(cfg, tool)

        findings = [f for f in self.run_checks(outdated=damaged, routes=routes) if number(f) == 11]
        self.assertNotIn("\n  llm install", " ".join(f.fix for f in findings))
        findings = self.run_checks(outdated=damaged, routes=lambda cfg, tool: [("model", False)])
        text = " ".join(f.detail + f.fix for f in findings if number(f) == 11)
        self.assertIn("설치 기록", text)
        self.assertNotIn("\n  llm install", text)

    def test_tool_that_is_not_on_this_pc_is_skipped(self) -> None:
        def routes(cfg: Config, tool: str) -> list[tuple[str, bool]]:
            return [] if tool in ("hermes", "claude") else all_relayed(cfg, tool)

        def which(name: str) -> str | None:
            return None if name in ("hermes", "claude") else name

        findings = self.run_checks(routes=routes, which=which)
        skipped = [(number(f), f.status) for f in findings if f.status != OK]
        self.assertEqual(skipped, [(11, SKIPPED), (14, SKIPPED)])
        self.assertTrue(all("hermes, claude" in f.title for f in findings if f.status == SKIPPED))
        self.assertIn("실패 0, 확인 못 함 0, 설치 안 됨 (건너뜀) 2", format_findings(findings))
        self.assertNotIn("건너뜀", format_findings(self.run_checks()))

    def test_no_tool_at_all(self) -> None:
        finding = self.only(
            [f for f in self.run_checks(routes=lambda cfg, tool: [], which=lambda name: None) if f.status != SKIPPED],
            11,
            FAIL,
        )
        self.assertIn("하나도", finding.detail)
        self.assertIn("\n  llm install", finding.fix)

    def test_tool_set_up_for_something_else(self) -> None:
        def routes(cfg: Config, tool: str) -> list[tuple[str, bool]]:
            return [("model", False)] if tool == "omp" else all_relayed(cfg, tool)

        findings = self.run_checks(routes=routes)
        self.assertEqual([(number(f), f.status) for f in findings if f.status != OK], [(11, FAIL), (14, FAIL)])

    def test_tool_that_cannot_be_looked_at(self) -> None:
        self.assertIsNone(installed_routes(load_config(self.path), "no_such_tool"))

        def routes(cfg: Config, tool: str) -> list[tuple[str, bool]] | None:
            if tool == "hermes":
                raise RuntimeError("text with %s" % KEY)
            return None if tool == "omp" else all_relayed(cfg, tool)

        self.assert_unknown(self.run_checks(routes=routes), 11, 14)

    def test_tool_with_unreadable_settings(self) -> None:
        def routes(cfg: Config, tool: str) -> list[tuple[str, bool]]:
            if tool == "omo":
                raise InstallError("omo.jsonc를 읽을 수 없습니다.")
            return all_relayed(cfg, tool)

        finding = self.only(self.run_checks(routes=routes), 11, FAIL, unknown=(14,))
        self.assertIn("omo.jsonc", finding.detail)

    def test_address_changed_after_install(self) -> None:
        def routes(cfg: Config, tool: str) -> list[tuple[str, bool]]:
            return [("agents.build.model", tool != "omo"), ("agents.plan.model", True)]

        finding = self.only(self.run_checks(routes=routes), 14, FAIL)
        self.assertIn("omo", finding.title)
        self.assertIn("agents.build.model", finding.detail)
        self.assertNotIn("agents.plan.model", finding.detail)
        self.assertIn("\n  llm install", finding.fix)

    def test_every_tool_module_is_asked_with_the_home_folder(self) -> None:
        seen: list[tuple[str, Path]] = []

        class Module:
            def __init__(self, name: str) -> None:
                self.name = name

            def routes(self, cfg: Config, home: Path) -> list[tuple[str, bool]]:
                seen.append((self.name, home))
                return [("model", True)]

        with (
            patch.dict("os.environ", {"LLMSWITCH_HOME": str(self.path.parent)}),
            patch("llmswitch.bypass.importlib.import_module", Module),
        ):
            self.assert_fine(self.run_checks(routes=installed_routes))
        self.assertEqual(seen, [("llmswitch.tools.%s" % tool, self.path.parent) for tool in TOOLS])

    def test_proxy_without_an_exception_for_the_relay(self) -> None:
        env = {KEY_ENV: KEY, "HTTP_PROXY": "http://user:proxy-password@proxy:3128"}
        findings = self.run_checks(env=env)
        finding = self.only(findings, 12, WARN)
        self.assertIn('\n  setx NO_PROXY "127.0.0.1,localhost"', finding.fix)
        self.assertNotIn("proxy-password", format_findings(findings))

        finding = self.only(self.run_checks(env=env | {"NO_PROXY": ".corp.example, 10.0.0.1"}), 12, WARN)
        self.assertIn('\n  setx NO_PROXY ".corp.example,10.0.0.1,127.0.0.1,localhost"', finding.fix)

        for value in ("127.0.0.1,localhost", "*", "a, 127.0.0.1"):
            with self.subTest(no_proxy=value):
                self.assert_fine(self.run_checks(env=env | {"NO_PROXY": value}))

    def test_no_proxy_saved_but_this_terminal_is_older(self) -> None:
        env = {KEY_ENV: KEY, "https_proxy": "http://proxy:3128"}
        saved = {"NO_PROXY": "127.0.0.1,localhost"}
        finding = self.only(self.run_checks(env=env, stored=lambda name: saved.get(name, "")), 12, WARN)
        self.assertNotIn("setx", finding.fix)
        self.assertIn("새로", finding.fix)

    def test_no_proxy_names_the_variable_that_is_wrong(self) -> None:
        """Programs started from this terminal see its values; all others get the user's value before the machine's."""
        proxy, good, bad = "http://proxy:3128", "127.0.0.1,localhost", "corp.example"
        for name, here, saved, wrong, command in (
            ("only here", (proxy, bad), saved_as(NO_PROXY=("", good)), [HERE], False),
            ("the user's", (proxy, good), saved_as(HTTP_PROXY=(proxy, ""), NO_PROXY=(bad, "")), [USER], True),
            ("hides the machine's", ("", ""), saved_as(HTTP_PROXY=("", proxy), NO_PROXY=(bad, good)), [USER], True),
            ("the machine's", (proxy, good), saved_as(HTTP_PROXY=("", proxy), NO_PROXY=("", bad)), [MACHINE], True),
            ("both", (proxy, ""), saved_as(HTTP_PROXY=(proxy, ""), NO_PROXY=("", bad)), [HERE, MACHINE], True),
        ):
            with self.subTest(name=name):
                env = {KEY_ENV: KEY, "HTTP_PROXY": here[0], "NO_PROXY": here[1]}
                finding = self.only(self.run_checks(env=env, saved=saved), 12, WARN)
                self.assertEqual([place for place in (HERE, USER, MACHINE) if place in finding.detail], wrong)
                self.assertEqual("setx NO_PROXY" in finding.fix, command)
                if command:
                    (value,) = re.findall(r'\n  setx NO_PROXY "(.+)"', finding.fix)
                    self.assertEqual(set(value.split(",")), {bad, "127.0.0.1", "localhost"})

    def test_saved_proxy_with_a_saved_exception_is_fine(self) -> None:
        saved = saved_as(HTTP_PROXY=("http://proxy:3128", ""), NO_PROXY=("127.0.0.1", ""))
        self.assert_fine(self.run_checks(saved=saved))

    def test_no_proxy_too_long_for_setx(self) -> None:
        # setx cuts a value at 1024 characters and saves the rest, which would destroy the user's list.
        entries = ",".join("host%d.corp.example" % n for n in range(80))
        env = {KEY_ENV: KEY, "HTTP_PROXY": "http://proxy:3128", "NO_PROXY": entries}
        finding = self.only(self.run_checks(env=env), 12, WARN)
        self.assertNotIn("setx", finding.fix)
        self.assertIn('SetEnvironmentVariable("NO_PROXY", "%s,127.0.0.1,localhost"' % entries, finding.fix)

    def test_environment_variable_that_goes_around_the_relay(self) -> None:
        address = "https://user:url-password@api.example/v1"
        env = {KEY_ENV: KEY, "OPENAI_BASE_URL": address}
        finding = self.only(self.run_checks(env=env), 14, WARN)
        self.assertNotIn("SetEnvironmentVariable", finding.fix)  # it is set in this terminal only
        self.assertIn("새로 여세요", finding.fix)
        self.assertIn("로그아웃", finding.fix)

        findings = self.run_checks(saved=saved_as(OPENAI_BASE_URL=(address, address)))
        finding = self.only(findings, 14, WARN)
        self.assertIn("OPENAI_BASE_URL", finding.title)
        # reg.exe does not tell Windows about the change, so new terminals would keep the old value.
        self.assertNotIn("reg delete", finding.fix)
        command = """SetEnvironmentVariable('OPENAI_BASE_URL', [NullString]::Value, '%s')"""
        self.assertIn(command % "User", finding.fix)
        self.assertIn(command % "Machine", finding.fix.partition("PC 전체")[2])
        self.assertNotIn("url-password", format_findings(findings))

        self.assert_fine(self.run_checks(env={KEY_ENV: KEY, "ANTHROPIC_BASE_URL": "http://127.0.0.1:8791/claude"}))

    def test_address_variable_names_the_place_that_is_wrong(self) -> None:
        relay, other = "http://127.0.0.1:8791/claude", "https://api.example/v1"
        for name, here, saved, wrong, commands in (
            ("only this terminal", other, ("", ""), [HERE], []),
            ("saved, but this terminal is fine", relay, (other, ""), [USER], ["User"]),
            ("the machine's", "", ("", other), [MACHINE], ["Machine"]),
            ("the user's hides another wrong one", other, (other, other), [HERE, USER, MACHINE], ["User", "Machine"]),
        ):
            with self.subTest(name=name):
                env = {KEY_ENV: KEY, "ANTHROPIC_BASE_URL": here}
                finding = self.only(self.run_checks(env=env, saved=saved_as(ANTHROPIC_BASE_URL=saved)), 14, WARN)
                self.assertEqual([place for place in (HERE, USER, MACHINE) if place in finding.detail], wrong)
                self.assertEqual([place for place in ("User", "Machine") if "'%s')" % place in finding.fix], commands)
                self.assertEqual("관리자" in finding.fix, "Machine" in commands)
        self.assert_fine(self.run_checks(saved=saved_as(ANTHROPIC_BASE_URL=(relay, other))))  # the user's value wins


class TestMeanwhile(unittest.TestCase):
    """Which models `llm check` names for the time in which one does not work."""

    def commands(self, model: str, *bad: str, **changes: Any) -> list[str]:
        text = meanwhile(replace(example_config(), **changes), model, (), {model, *bad})
        return [line.strip() for line in text.splitlines()[1:]]

    def test_slow_model_keeps_the_review(self) -> None:
        cfg = example_config()
        cfg = replace(cfg, presets={"only": dict(cfg.presets["inkling"])}, default_preset="only")
        self.assertIn("llm set lead nemotron", meanwhile(cfg, "inkling", {"inkling"}, ()))
        self.assertNotIn("review", meanwhile(cfg, "inkling", {"inkling"}, ()))
        self.assertIn("llm set review nemotron", meanwhile(cfg, "inkling", (), {"inkling"}))

    def test_long_work_goes_only_to_models_that_are_long_enough(self) -> None:
        commands = self.commands("nemotron")
        self.assertIn("llm set lead inkling", commands)
        self.assertIn("llm set compact inkling", commands)
        self.assertNotIn("gemma", " ".join(commands))
        self.assertEqual(self.commands("nemotron", "inkling"), [])
        self.assertEqual(self.commands("nemotron", "inkling", fallback=[]), [])
        self.assertEqual(self.commands("gemma"), ["llm set quick nemotron"])

    def test_only_models_that_may_stand_in_are_named(self) -> None:
        """Gemma gets no long work, however long its context is."""
        cfg = example_config()
        models = {name: replace(spec, context=262144) for name, spec in cfg.models.items()}
        self.assertEqual(self.commands("nemotron", "inkling", models=models), [])
        self.assertEqual(self.commands("nemotron", "inkling", models=models, fallback=[]), [])
        models["other"] = replace(models["inkling"], name="other", model_id="a/other")
        self.assertIn("llm set lead other", self.commands("nemotron", "inkling", models=models, fallback=[]))


class TestCompareModels(CheckCase):
    def compare(self, env: Mapping[str, str] | None = None) -> list[Finding]:
        findings = compare_models(load_config(self.path), env={KEY_ENV: KEY} if env is None else env)
        self.assertNotIn(KEY, format_findings(findings))
        return findings

    def test_new_and_vanished_models(self) -> None:
        provider = healthy()
        del provider.models[INKLING]
        provider.models["google/gemma-5-27b-it"] = FakeModel(context=131072)
        provider.models["acme/lead"] = FakeModel(context=None)
        self.serve(provider)
        findings = self.compare()
        gone = [f for f in findings if "사라진 모델" in f.title]
        new = [f for f in findings if "새 모델" in f.title]
        self.assertEqual(len(findings), 1 + len(gone) + len(new))
        self.assertEqual([f.status for f in gone], [FAIL])
        self.assertIn("inkling", gone[0].title)
        self.assertIn("\n  llm use no-inkling", gone[0].fix)
        self.assertEqual([f.title.partition(": ")[2] for f in new], ["google/gemma-5-27b-it", "acme/lead"])
        self.assertIn("\n  context = 131072", new[0].fix)
        self.assertIn("llm install", new[0].fix)

        # Pasting both blocks exactly as shown gives a valid file with the new models in it.
        blocks = [line for f in new for line in f.fix.splitlines() if re.match(r"  (\[|\w+ = )", line)]
        self.write(self.path.read_text(encoding="utf-8") + "\n" + "\n".join(blocks) + "\n")
        cfg = load_config(self.path)
        added = {spec.model_id: spec for spec in cfg.models.values()}
        self.assertEqual(added["google/gemma-5-27b-it"].context, 131072)
        self.assertNotIn(added["acme/lead"].name, ROLES)

    def test_new_model_may_answer_as_long_as_the_tools_ask(self) -> None:
        """Otherwise it would cut the answers of a role whose tools were told a longer one."""
        provider = healthy()
        provider.models["a/long-model"] = FakeModel(context=1048576)
        self.serve(provider)
        (new,) = (f for f in self.compare() if "새 모델" in f.title)
        self.assertNotIn("output =", new.fix)  # what the tools ask for is the usual length
        self.edit('thinking = "high"\ncontext = 262144', 'thinking = "high"\ncontext = 262144\noutput = 65536')
        (new,) = (f for f in self.compare() if "새 모델" in f.title)
        self.assertIn("\n  context = 1048576\n  output = 65536\n", new.fix)
        self.assertRegex(new.fix, r"\n  llm set lead \S+$")

    def test_nothing_changed(self) -> None:
        self.serve(healthy())
        self.assertEqual([f.status for f in self.compare()], [OK])

    def test_large_provider_shows_only_relatives(self) -> None:
        provider = healthy()
        provider.public_list = True
        provider.models |= {"vendor%d/other-%d" % (n, n): FakeModel() for n in range(300)}
        provider.models["google/gemma-5-27b-it"] = FakeModel()
        provider.models["nvidia/Llama-Nemotron-9"] = FakeModel()
        self.serve(provider)
        findings = self.compare()
        text = format_findings(findings)
        self.assertIn("google/gemma-5-27b-it", text)
        self.assertIn("nvidia/Llama-Nemotron-9", text)
        self.assertNotIn("vendor7/", text)
        self.assertIn("300개", text)
        self.assertLess(len(findings), 8)

    def test_new_model_with_a_short_context(self) -> None:
        provider = healthy()
        provider.models["a/tiny-model"] = FakeModel(context=8192)
        provider.models["b/half-model"] = FakeModel(context=65536)
        self.serve(provider)
        tiny, half = (f for f in self.compare() if "새 모델" in f.title)
        self.assertNotIn("[models.", tiny.fix)
        self.assertIn("8192", tiny.detail)
        self.assertIn("[models.", half.fix)
        self.assertIn("46694", half.detail)  # (65536 - 16384) * 95 %: what a tool would be told for it
        self.assertNotIn("llm set", half.fix)  # shorter than what the tools are told for any role

    def test_new_model_is_offered_for_the_role_it_is_long_enough_for(self) -> None:
        provider = healthy()
        provider.models["b/half-model"] = FakeModel(context=131072)
        self.serve(provider)
        self.edit('thinking = "off"\ncontext = 262144', 'thinking = "off"\ncontext = 131072')
        (half,) = (f for f in self.compare() if "새 모델" in f.title)
        self.assertIn("quick", half.detail)
        self.assertRegex(half.fix, r"\n  llm set quick \S+$")
        self.assertNotIn("lead", half.fix)

    def test_new_gemma_is_not_offered_for_long_work(self) -> None:
        provider = healthy()
        provider.models["google/gemma-9-90B-it"] = FakeModel(context=1048576)
        self.serve(provider)
        (new,) = (f for f in self.compare() if "새 모델" in f.title)
        self.assertRegex(new.fix, r"\n  llm set quick \S+$")
        self.assertNotIn("lead", new.fix + new.detail)

    def test_new_model_gets_all_that_its_server_takes(self) -> None:
        provider = healthy()
        provider.models["a/long-model"] = FakeModel(context=1048576)
        self.serve(provider)
        (new,) = (f for f in self.compare() if "새 모델" in f.title)
        self.assertIn("\n  context = 1048576", new.fix)
        self.assertRegex(new.fix, r"\n  llm set lead \S+$")
        self.assertEqual(new.detail, "")

    def test_unreachable_server(self) -> None:
        # Nothing can connect to 0.0.0.0: Windows says so at once, while a closed port takes 2 s to be given up on.
        self.write(CONFIG % {"url": "http://0.0.0.0:9/v1"})
        findings = self.compare()
        self.assertEqual([f.status for f in findings], [FAIL])
        self.assertIn("base_url", findings[0].fix)

    def test_server_without_a_model_list(self) -> None:
        provider = healthy()
        provider.list_status = 404
        self.serve(provider)
        self.assertEqual([f.status for f in self.compare()], [FAIL])

    def test_missing_key(self) -> None:
        self.serve(healthy())
        findings = self.compare(env={})
        self.assertEqual([f.status for f in findings], [FAIL])
        self.assertIn("setx %s" % KEY_ENV, findings[0].fix)

    def test_second_provider_is_named_in_the_block(self) -> None:
        self.serve(healthy())
        with FakeProvider({"acme/rocket-1": FakeModel(), "acme/rocket-2": FakeModel()}) as other:
            self.edit(
                "[models.nemotron]",
                '[providers.lab]\nbase_url = "%s"\n\n[models.rocket]\nmodel_id = "acme/rocket-1"\nprovider = "lab"\n\n'
                "[models.nemotron]" % other.base_url,
            )
            new = [f for f in self.compare() if "새 모델" in f.title]
        self.assertEqual(len(new), 1)
        self.assertIn('\n  provider = "lab"', new[0].fix)


class TestModelNames(unittest.TestCase):
    def test_short_names_are_bare_toml_keys_and_free(self) -> None:
        taken = {"gemma", *ROLES}
        for model_id, expected in (
            ("google/gemma-5-27B-it", "gemma-5"),
            ("nvidia/NVIDIA-Nemotron-4.5-Nano", "nemotron"),
            ("deepseek-ai/DeepSeek-V4", "deepseek"),
            ("Qwen/Qwen4-Coder", "qwen4"),
            ("acme/lead", "lead-2"),
            ("모델", "model"),
            ("gemma", "gemma-2"),
        ):
            with self.subTest(model_id=model_id):
                name = short_name(model_id, taken)
                self.assertEqual(name, expected)
                self.assertEqual(tomllib.loads("[models.%s]\nx = 1" % name)["models"], {name: {"x": 1}})

    def test_closest(self) -> None:
        offered = [NEMOTRON, GEMMA, INKLING, "google/gemma-5-27b-it", "google/embeddinggemma"]
        self.assertEqual(closest("gemma-4-26b-a4b-it", offered)[0], GEMMA)
        self.assertEqual(closest("thinkingmachines/Inkling-2-Smal", offered), [INKLING])
        self.assertEqual(closest("zzz/qqq", offered), [])

    def test_the_organization_does_not_make_names_similar(self) -> None:
        organization = "a-very-long-organization-name/"
        self.assertEqual(closest(organization + "rocket-2", [organization + "tulip"]), [])
        self.assertEqual(closest("nvidia/NVIDIA-Nemotron-3", ["nvidia/NVIDIA-Parakeet", "nvidia/NVIDIA-Riva"]), [])
        # The same model at another organization comes before a different one at the same organization.
        moved = ["google/gemma-5-26B-it", "mirror/gemma-4-26B-A4B-it"]
        self.assertEqual(closest(GEMMA, moved)[0], moved[1])
        self.assertEqual(closest(GEMMA.upper(), [moved[1], GEMMA])[0], GEMMA)
        self.assertEqual(closest("모델", ["회사/다른것"]), [])

    def test_resembling(self) -> None:
        offered = ["google/gemma-5-27b-it", "vendor/other", "nvidia/Llama-Nemotron-9", "Qwen/Qwen4-Coder"]
        found = resembling([GEMMA, NEMOTRON], offered)
        self.assertEqual(set(found), {"google/gemma-5-27b-it", "nvidia/Llama-Nemotron-9"})


class TestFormat(unittest.TestCase):
    def test_layout_and_summary(self) -> None:
        text = format_findings(
            [
                Finding(OK, "1. 하나", "좋음"),
                Finding(FAIL, "2. 둘", "나쁨", "이 명령을 실행하세요:\n  llm start"),
                Finding(UNKNOWN, "3. 셋", "2번을 먼저 고치세요."),
            ]
        )
        lines = text.splitlines()
        self.assertEqual(lines[0], "[정상] 1. 하나")
        self.assertIn("    고치는 법: 이 명령을 실행하세요:", lines)
        self.assertIn("      llm start", lines)
        self.assertIn("정상 1, 주의 0, 실패 1, 확인 못 함 1", lines[-1])
        self.assertIn("다시 실행", lines[-1])

    def test_summary_without_failures(self) -> None:
        last = format_findings([Finding(OK, "x", "y")]).splitlines()[-1]
        self.assertIn("정상 1", last)
        self.assertNotIn("다시 실행", last)


if __name__ == "__main__":
    unittest.main()
