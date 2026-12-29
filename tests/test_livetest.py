"""Tests for `llm test`: what is asked of each tool, and what is concluded from the relay's records.

No real tool is started: ``FakeTools`` stands in for the command runner and behaves like the tool it is asked for.
"""

from __future__ import annotations

import json
import os
import re
import tempfile
import threading
import time
import unittest
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Any
from unittest.mock import patch

from llmswitch import livetest
from llmswitch.check import format_findings
from llmswitch.config import TOOLS
from llmswitch.contracts import Finding, ProcResult
from llmswitch.daemon import RelayStatus
from llmswitch.install import proc
from llmswitch.livetest import run_parallel, run_tools
from llmswitch.tools import claude, opencode
from llmswitch.tools.modelrefs import role_model
from tests.fakes.fake_relay import CANARY_RE, FakeRelay
from tests.routing_helpers import make_config

OK, WARN, FAIL, UNKNOWN = "정상", "주의", "실패", "확인 못 함"
SKIPPED = "설치 안 됨 (건너뜀)"
SECRET = "sk-very-secret-value"
PROGRAMS = {"hermes": "hermes", "omo": "omo", "opencode": "opencode", "omp": "omp", "claude-local": "claude"}
WITH_TITLE = ("hermes", "opencode")  # these also ask quick for a title of the conversation, with the same canary
AGENTS = {"plan": "lead", "build": "build", "explore": "quick", "reviewer": "review"}
ROLES_OF = {tool: ["lead", "build", "quick", "review"] for tool in TOOLS} | {"claude": ["lead", "build", "quick"]}

# From docs/verified/*.md; the question comes through stdin.
COMMANDS = {
    ("hermes", "lead"): "hermes chat -Q --query-file -",
    ("hermes", "quick"): "hermes chat -Q --query-file - --provider custom --model quick",
    ("omo", "build"): "omo -p --model llmswitch/build",
    ("opencode", "lead"): "opencode run --agent plan --format json --auto",
    ("opencode", "review"): "opencode run --agent reviewer --format json --auto",
    ("omp", "review"): "omp -p --mode json --auto-approve --model llmswitch/review",
    ("claude", "quick"): "claude-local -p --model quick --output-format json --permission-mode acceptEdits",
}


def answer(tool: str, text: str) -> str:
    """What the tool prints for an answer, by its documented output format."""
    events: list[dict[str, Any]] = []
    if tool == "claude":
        events = [{"type": "result", "is_error": False, "result": text}]
    elif tool == "opencode":
        events = [{"type": "step_start"}, {"type": "text", "part": {"text": text}}, {"type": "step_finish"}]
    elif tool == "omp":
        message = {"role": "assistant", "stopReason": "stop", "content": [{"type": "text", "text": text}]}
        events = [{"type": "message_end", "message": message}, {"type": "agent_end"}]
    return "\n".join(json.dumps(event, ensure_ascii=False) for event in events) or text + "\n"


class Call:
    """One command a live test ran."""

    def __init__(self, argv: list[str], timeout: float | None, text: str | None) -> None:
        self.argv = argv
        self.timeout = timeout
        self.text = text or ""
        self.tool = PROGRAMS.get(argv[0], "")
        option = "--agent" if self.tool == "opencode" else "--model"
        named = argv[argv.index(option) + 1] if option in argv else "lead"
        self.role = AGENTS.get(named, named) if self.tool == "opencode" else named.removeprefix("llmswitch/")

    def result(self, stdout: str = "", returncode: int | None = 0, **fields: Any) -> ProcResult:
        return ProcResult(self.argv, returncode, stdout, "", 0.1, **fields)


Behave = Callable[[Call], ProcResult]


class FakeTools:
    """Stands in for ``proc.run``. Every tool asks the relay for its role and prints an answer, unless told otherwise."""

    def __init__(self, relay: FakeRelay) -> None:
        self.relay = relay
        self.calls: list[Call] = []
        self.folders: dict[Path, list[str]] = {}  # working folder -> commands run in it
        self.special: dict[tuple[str, str], Behave] = {}  # (tool, role or "*") -> behaviour

    def __call__(
        self,
        cmd: Sequence[str] | str,
        *,
        cwd: Path | None = None,
        timeout: float | None = None,
        env: dict[str, str] | None = None,
        shell: bool = False,
        input_text: str | None = None,
    ) -> ProcResult:
        assert not isinstance(cmd, str) and not shell and cwd is not None
        call = Call(list(cmd), timeout, input_text)
        self.folders.setdefault(cwd, []).append(call.argv[0])
        if call.argv[0] == "git":
            assert call.argv == ["git", "init", "-q"] and not list(cwd.iterdir())
            return call.result()
        self.calls.append(call)
        behave = self.special.get((call.tool, call.role)) or self.special.get((call.tool, "*")) or self.usual
        return behave(call)

    def usual(self, call: Call) -> ProcResult:
        if call.tool in WITH_TITLE:
            self.relay.record(call.tool, "quick", call.text)
        self.relay.record(call.tool, call.role, call.text)
        return call.result(answer(call.tool, "서울"))

    def roles(self, tool: str) -> list[str]:
        return [call.role for call in self.calls if call.tool == tool]


def relay_on() -> RelayStatus:
    return RelayStatus(True, "중계기가 실행 중입니다.", 1)


def relay_off() -> RelayStatus:
    return RelayStatus(False, "중계기가 꺼져 있습니다.")


class LiveCase(unittest.TestCase):
    late_s = 0.2  # the fake relay records after the end of its answer, so a look can be just before the record

    def setUp(self) -> None:
        self.relay = self.enterContext(FakeRelay())
        self.tools = FakeTools(self.relay)
        self.cfg = make_config()
        self.enterContext(patch.object(livetest, "LATE_S", self.late_s))
        self.enterContext(patch.object(livetest, "POLL_S", 0.005))
        self.temporary = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.object(tempfile, "tempdir", str(self.temporary)))
        self.installed = {"claude"}  # what the PATH lookup finds

    def assert_plain(self, findings: list[Finding]) -> None:
        self.assertNotIn(SECRET, format_findings(findings))
        for finding in findings:
            self.assertRegex(finding.detail, "[가-힣]")
            if finding.status in (WARN, FAIL):
                self.assertIn("\n  llm ", finding.fix, finding)

    def assert_fine(self, findings: list[Finding]) -> None:
        self.assertEqual([finding for finding in findings if finding.status != OK], [])

    def only(self, findings: list[Finding], status: str, title: str) -> Finding:
        """The one finding that is not fine."""
        found = [finding for finding in findings if finding.status != OK]
        self.assertEqual([(finding.status, finding.title) for finding in found], [(status, title)])
        return found[0]


class TestRunTools(LiveCase):
    late_s = 0.005  # the fake tools record before they return, so only a missing record waits

    def run_tools(self, **options: Any) -> list[Finding]:
        options = {
            "run": self.tools,
            "relay": relay_on,
            "address": self.relay.address,
            "which": lambda name: name if name in self.installed else None,
        } | options
        findings = run_tools(self.cfg, **options)
        self.assert_plain(findings)
        return findings

    def test_every_tool_in_every_role_it_uses(self) -> None:
        findings = self.run_tools()
        self.assert_fine(findings)
        wanted = ["%s: %s" % (tool, role) for tool in TOOLS for role in ROLES_OF[tool]]
        self.assertEqual([finding.title for finding in findings], wanted)
        details = {finding.title: finding.detail for finding in findings}
        self.assertIn("nemotron", details["omo: build"])
        self.assertIn("영어로 바꿔", details["omo: build"])
        self.assertIn("inkling", details["opencode: review"])
        self.assertIn("한국어 그대로", details["opencode: review"])

    def test_commands_are_the_verified_ones(self) -> None:
        self.run_tools()
        sent = {(call.tool, call.role): " ".join(call.argv) for call in self.tools.calls}
        self.assertEqual({key: sent[key] for key in COMMANDS}, COMMANDS)
        for agent, role in AGENTS.items():  # as `llm install` sets them up
            self.assertEqual(opencode.AGENTS[agent]["model"], role_model(role))

    def test_question_is_korean_with_its_own_canary(self) -> None:
        self.run_tools()
        canaries = [CANARY_RE.findall(call.text) for call in self.tools.calls]
        self.assertEqual({len(found) for found in canaries}, {1})
        self.assertEqual(len({found[0] for found in canaries}), len(self.tools.calls))
        self.assertTrue(all("한 단어로만" in call.text for call in self.tools.calls))

    def test_runs_in_a_fresh_git_folder_that_is_removed(self) -> None:
        self.run_tools()
        self.assertEqual(len(self.tools.folders), len(TOOLS))
        for folder, commands in self.tools.folders.items():
            self.assertEqual(commands[0], "git")
            self.assertFalse(folder.exists())

    def test_folders_left_by_an_earlier_run_are_removed(self) -> None:
        def folder(name: str, hours: float) -> Path:
            path = self.temporary / name
            (path / ".git").mkdir(parents=True)
            (path / ".git" / "object").write_text("x")
            (path / ".git" / "object").chmod(0o444)  # as git leaves them
            os.utime(path, (now := time.time() - hours * 3600, now))
            return path

        old, today = folder("llmswitch-test-old", 25), folder("llmswitch-test-today", 23)
        other = folder("someone-elses", 99)
        self.assert_fine(self.run_tools())
        self.assertEqual([path.exists() for path in (old, today, other)], [False, True, True])

    def test_relay_not_running(self) -> None:
        findings = self.run_tools(relay=relay_off)
        self.assertEqual([finding.status for finding in findings], [FAIL])
        self.assertIn("꺼져", findings[0].detail)
        self.assertIn("\n  llm start", findings[0].fix)
        self.assertEqual(self.tools.folders, {})

    def test_relay_without_a_usable_status(self) -> None:
        self.relay.status_code = 404
        findings = self.run_tools()
        self.assertEqual([finding.status for finding in findings], [FAIL])
        self.assertIn("\n  llm stop\n  llm start", findings[0].fix)
        self.assertEqual(self.tools.folders, {})

    def test_answer_without_a_record_went_around_the_relay(self) -> None:
        self.tools.special["omo", "build"] = lambda call: call.result(answer("omo", "서울"))
        finding = self.only(self.run_tools(), FAIL, "omo: build")
        self.assertIn("우회", finding.detail)
        self.assertIn("\n  llm install", finding.fix)

    def test_missing_tool_is_asked_once(self) -> None:
        self.tools.special["omp", "*"] = lambda call: call.result(returncode=None, error="command not found: omp")
        finding = self.only(self.run_tools(), SKIPPED, "omp")
        self.assertIn("찾을 수 없습니다", finding.detail)
        self.assertEqual(self.tools.roles("omp"), ["lead"])

    def test_no_tool_at_all_is_a_failure(self) -> None:
        self.installed.clear()
        for tool in TOOLS:
            self.tools.special[tool, "*"] = lambda call: call.result(returncode=None, error="command not found: it")
        findings = self.run_tools()
        self.assertEqual([(finding.status, finding.title) for finding in findings], [(FAIL, "도구")])
        self.assertIn("하나도", findings[0].detail)

    def test_missing_launcher_of_an_installed_claude_is_a_failure(self) -> None:
        self.tools.special["claude", "*"] = lambda call: call.result(returncode=None, error="command not found: it")
        finding = self.only(self.run_tools(), FAIL, "claude: lead, build, quick")
        self.assertIn("claude-local", finding.detail)
        self.assertIn("\n  llm install", finding.fix)

    def test_claude_missing_behind_its_launcher(self) -> None:
        self.installed.clear()
        self.tools.special["claude", "*"] = self.real_launcher()
        finding = self.only(self.run_tools(), SKIPPED, "claude")
        self.assertIn("claude 명령을 찾을 수 없습니다", finding.detail)
        self.assertEqual(self.tools.roles("claude"), ["lead"])

    def real_launcher(self) -> Behave:
        """Runs the installed `claude-local` with a PATH that holds nothing else, so no Claude Code can start."""
        home = Path(self.enterContext(tempfile.TemporaryDirectory()))
        for change in claude.build(self.cfg, home):
            assert change.content is not None
            change.path.parent.mkdir(parents=True, exist_ok=True)
            change.path.write_bytes(change.content)
            change.path.chmod(0o755)

        def behave(call: Call) -> ProcResult:
            env = {"PATH": str(home / ".local" / "bin")}
            result = proc.run(call.argv, cwd=home, env=env, timeout=60, input_text=call.text)
            self.assertEqual((result.error, result.returncode), ("", 1 if os.name == "nt" else 127))
            return result

        return behave

    def test_claude_error_with_claude_installed(self) -> None:
        self.tools.special["claude", "build"] = lambda call: call.result("", 1)
        self.assertIn("종료 코드 1", self.only(self.run_tools(), FAIL, "claude: build").detail)

    def test_tool_that_cannot_be_started(self) -> None:
        self.tools.special["omo", "quick"] = lambda call: call.result(returncode=None, error="cannot start omo: denied")
        self.assertIn("시작하지 못했습니다", self.only(self.run_tools(), FAIL, "omo: quick").detail)

    def test_error_shows_the_relays_reason_but_never_the_tools_output(self) -> None:
        def refused(call: Call) -> ProcResult:
            reason = "nemotron 모델의 서버가 오류 503번으로 답했습니다."
            self.relay.record("opencode", "build", call.text, status=503, error=reason)
            return call.result("Error: key %s was refused" % SECRET, 1)

        self.tools.special["opencode", "build"] = refused
        finding = self.only(self.run_tools(), FAIL, "opencode: build")
        self.assertIn("종료 코드 1", finding.detail)
        self.assertIn("오류 503번", finding.detail)
        self.assertIn("\n  llm check", finding.fix)

    def test_error_before_the_relay_was_reached(self) -> None:
        self.tools.special["omo", "lead"] = lambda call: call.result(SECRET, 1)
        finding = self.only(self.run_tools(), FAIL, "omo: lead")
        self.assertIn("중계기에 도착하지 않았습니다", finding.detail)
        self.assertIn("omo -p --model llmswitch/lead", finding.fix)  # shows the tool's own words

    def test_timeout(self) -> None:
        for status in (499, 200):  # ended before or in the answer
            with self.subTest(status=status):
                left = {"status": status, "error": "답이 끝나기 전에 도구가 연결을 끊었습니다."}

                def slow(call: Call, left: dict[str, Any] = left) -> ProcResult:
                    self.relay.record("omp", "lead", call.text, **left)
                    return call.result(returncode=None, timed_out=True)

                self.tools.special["omp", "lead"] = slow
                finding = self.only(self.run_tools(), FAIL, "omp: lead")
                self.assertIn("초 안에", finding.detail)
                self.assertIn("늦었습니다", finding.detail)
                self.assertNotIn("도구가 연결을 끊", finding.detail)  # it was this test that ended the tool

    def test_slow_review_is_not_called_broken(self) -> None:
        def slow(call: Call) -> ProcResult:
            self.relay.record("omp", "review", call.text, status=499, error="도구가 연결을 끊었습니다.")
            return call.result(returncode=None, timed_out=True)

        self.tools.special["omp", "review"] = slow
        finding = self.only(self.run_tools(), UNKNOWN, "omp: review")
        self.assertIn("14분", finding.detail)

    def test_exit_code_0_without_an_answer_is_a_failure(self) -> None:
        failed = {"type": "message_end", "message": {"role": "assistant", "stopReason": "error", "content": []}}
        outputs = {
            "hermes": " \n",
            "omo": "",
            "opencode": json.dumps({"type": "step_start"}),
            "omp": json.dumps(failed),
            "claude": json.dumps({"type": "result", "is_error": True, "result": "API Error"}),
        }
        for tool, output in outputs.items():
            with self.subTest(tool=tool):
                self.tools.special = {(tool, "build"): lambda call, output=output: call.result(output)}
                self.assertIn("답이 없습니다", self.only(self.run_tools(), FAIL, "%s: build" % tool).detail)

    def test_another_role_than_asked(self) -> None:
        def wrong(call: Call) -> ProcResult:
            self.relay.record("omo", "lead", call.text)
            return call.result("서울")

        self.tools.special["omo", "review"] = wrong
        finding = self.only(self.run_tools(), WARN, "omo: review")
        self.assertIn("lead", finding.detail)
        self.assertIn("\n  llm install", finding.fix)

    def test_model_named_directly_is_not_the_role(self) -> None:
        def direct(call: Call) -> ProcResult:
            self.relay.record("omo", None, call.text, requested="gemma", model="gemma")
            return call.result("서울")

        self.tools.special["omo", "quick"] = direct
        self.assertIn("gemma", self.only(self.run_tools(), WARN, "omo: quick").detail)

    def side_only(self, call: Call) -> ProcResult:
        """The title goes through the relay, the question itself does not."""
        self.relay.record(call.tool, "quick", call.text)
        return call.result(answer(call.tool, "서울"))

    def test_only_the_title_came_through_the_relay(self) -> None:
        for tool in WITH_TITLE:
            for role in ("lead", "build", "review"):
                with self.subTest(tool=tool, role=role):
                    self.tools.special = {(tool, role): self.side_only}
                    finding = self.only(self.run_tools(), FAIL, "%s: %s" % (tool, role))
                    self.assertIn("우회", finding.detail)
                    self.assertIn("quick", finding.detail)
                    self.assertIn("\n  llm install", finding.fix)

    def test_title_is_not_the_question_of_a_tool_that_failed(self) -> None:
        def hangs(call: Call) -> ProcResult:
            self.relay.record("opencode", "quick", call.text)
            return call.result(returncode=None, timed_out=True)

        self.tools.special["opencode", "lead"] = hangs
        self.assertIn("도착하지 않았습니다", self.only(self.run_tools(), FAIL, "opencode: lead").detail)

    def test_one_quick_request_can_be_the_title_alone(self) -> None:
        for tool in WITH_TITLE:
            with self.subTest(tool=tool):
                self.tools.special = {(tool, "quick"): self.side_only}
                finding = self.only(self.run_tools(), UNKNOWN, "%s: quick" % tool)
                self.assertIn("구분", finding.detail)
                self.assertIn("\n  llm check", finding.fix)

    def quick_status(self, tool: str) -> str:
        findings = {finding.title: finding for finding in self.run_tools()}
        return findings["%s: quick" % tool].status

    def asked_with_tools(self, call: Call, tools: bool | None = True) -> ProcResult:
        """The title (no tools) and the question itself, both to quick; ``tools`` None: an older relay."""
        self.relay.record(call.tool, "quick", call.text)
        extra = {} if tools is None else {"tools": tools}
        self.relay.record(call.tool, "quick", call.text, **extra)
        return call.result(answer(call.tool, "서울"))

    def test_quick_question_that_offered_tools_is_the_question(self) -> None:
        for tool in WITH_TITLE:
            with self.subTest(tool=tool):
                self.tools.special = {(tool, "quick"): lambda call: self.asked_with_tools(call)}
                self.assertEqual(self.quick_status(tool), OK)

    def test_single_quick_request_with_tools_is_the_question(self) -> None:
        def only_question(call: Call) -> ProcResult:
            self.relay.record(call.tool, "quick", call.text, tools=True)
            return call.result(answer(call.tool, "서울"))

        for tool in WITH_TITLE:
            with self.subTest(tool=tool):
                self.tools.special = {(tool, "quick"): only_question}
                self.assertEqual(self.quick_status(tool), OK)

    def test_title_without_tools_is_still_not_proof(self) -> None:
        def title(call: Call) -> ProcResult:
            self.relay.record(call.tool, "quick", call.text, tools=False)
            return call.result(answer(call.tool, "서울"))

        for tool in WITH_TITLE:
            with self.subTest(tool=tool):
                self.tools.special = {(tool, "quick"): title}
                finding = self.only(self.run_tools(), UNKNOWN, "%s: quick" % tool)
                self.assertIn("무해", finding.detail)
                self.assertIn("llm check의 14번", finding.detail)
                self.assertIn("llm check", finding.fix)
                self.assertNotIn("어느 설정", finding.fix)

    def test_failed_question_is_a_bypass_even_when_the_title_succeeded(self) -> None:
        def both(call: Call) -> ProcResult:
            self.relay.record(call.tool, "quick", call.text, tools=False)
            self.relay.record(call.tool, "quick", call.text, tools=True, status=503, error="서버 오류 503")
            return call.result(answer(call.tool, "서울"))

        for tool in WITH_TITLE:
            with self.subTest(tool=tool):
                self.tools.special = {(tool, "quick"): both}
                finding = self.only(self.run_tools(), FAIL, "%s: quick" % tool)
                self.assertIn("우회", finding.detail)
                self.assertIn("서버 오류 503", finding.detail)

    def test_title_with_tools_flag_false_does_not_hide_a_bypass(self) -> None:
        def title(call: Call) -> ProcResult:
            self.relay.record(call.tool, "quick", call.text, tools=False)
            return call.result(answer(call.tool, "서울"))

        for tool in WITH_TITLE:
            for role in ("lead", "build", "review"):
                with self.subTest(tool=tool, role=role):
                    self.tools.special = {(tool, role): title}
                    self.assertIn("우회", self.only(self.run_tools(), FAIL, "%s: %s" % (tool, role)).detail)

    def test_record_without_the_field_behaves_as_before(self) -> None:
        for tool in WITH_TITLE:
            with self.subTest(tool=tool):
                self.tools.special = {(tool, "quick"): lambda call: self.asked_with_tools(call, None)}
                self.assertEqual(self.quick_status(tool), OK)

    def test_failed_title_does_not_count(self) -> None:
        def behave(call: Call) -> ProcResult:
            self.relay.record(call.tool, "quick", call.text, status=503, error="제목 요청이 실패했습니다.")
            if call.role != "build":
                self.relay.record(call.tool, call.role, call.text)
            return call.result(answer(call.tool, "서울"))

        self.tools.special["opencode", "*"] = behave
        found = {finding.title: finding for finding in self.run_tools() if finding.title.startswith("opencode")}
        statuses = {title: finding.status for title, finding in found.items()}
        wanted = {"opencode: lead": OK, "opencode: build": FAIL, "opencode: quick": UNKNOWN, "opencode: review": OK}
        self.assertEqual(statuses, wanted)
        self.assertNotIn("제목 요청", found["opencode: build"].detail)

    def test_question_that_arrived_as_quick_itself(self) -> None:
        def misrouted(call: Call) -> ProcResult:  # the title and the question
            self.relay.record("opencode", "quick", call.text)
            self.relay.record("opencode", "quick", call.text)
            return call.result(answer("opencode", "서울"))

        self.tools.special["opencode", "lead"] = misrouted
        self.assertIn("quick", self.only(self.run_tools(), WARN, "opencode: lead").detail)

        def without_title(call: Call) -> ProcResult:
            self.relay.record("omo", "quick", call.text)
            return call.result("서울")

        self.tools.special = {("omo", "lead"): without_title}
        self.assertIn("quick", self.only(self.run_tools(), WARN, "omo: lead").detail)

    def test_wrong_role_that_arrives_after_the_title(self) -> None:
        def fell_back(call: Call) -> ProcResult:  # the agent was not used
            self.relay.record("opencode", "quick", call.text)
            threading.Timer(0.05, self.relay.record, ("opencode", "build", call.text)).start()
            return call.result(answer("opencode", "서울"))

        self.tools.special["opencode", "quick"] = fell_back
        with patch.object(livetest, "LATE_S", 0.4):
            self.assertIn("build", self.only(self.run_tools(), WARN, "opencode: quick").detail)

    def test_answer_from_elsewhere_after_the_relay_failed(self) -> None:
        reason = "nemotron 모델의 서버가 오류 503번으로 답했습니다."

        def failed_as(role: str, **fields: Any) -> Behave:
            def behave(call: Call) -> ProcResult:
                for _ in range(3):  # the tool's retries, before it asks its own replacement
                    self.relay.record(call.tool, role, call.text, **fields)
                return call.result(answer(call.tool, "서울"))

            return behave

        cases: list[tuple[str, str, str, dict[str, Any]]] = [
            ("hermes", "lead", "lead", {"status": 503, "error": reason}),
            ("hermes", "quick", "quick", {"status": 503, "error": reason}),
            ("omo", "quick", "quick", {"status": 503, "error": reason}),
            ("omo", "build", "build", {"status": 200, "error": reason}),  # cut in the middle
            ("omp", "lead", "build", {"status": 503, "error": reason}),
            ("omo", "lead", "quick", {"status": 503, "error": reason}),  # no title of its own
        ]
        for tool, role, recorded, fields in cases:
            with self.subTest(tool=tool, role=role, recorded=recorded, status=fields["status"]):
                self.tools.special = {(tool, role): failed_as(recorded, **fields)}
                finding = self.only(self.run_tools(), FAIL, "%s: %s" % (tool, role))
                self.assertIn("우회", finding.detail)
                self.assertIn(reason, finding.detail)
                self.assertIn("\n  llm check", finding.fix)
                self.assertIn("14번", finding.fix)
        self.tools.special = {("omo", "lead"): failed_as("lead", status=503)}  # no reason noted
        self.assertIn("우회", self.only(self.run_tools(), FAIL, "omo: lead").detail)

    def test_retry_that_succeeded_is_fine(self) -> None:
        def retried(call: Call) -> ProcResult:
            self.relay.record(call.tool, call.role, call.text, status=503, error="오류")
            return self.tools.usual(call)

        self.tools.special["omo", "build"] = retried
        self.assert_fine(self.run_tools())

    def test_record_of_another_tool(self) -> None:
        def misplaced(call: Call) -> ProcResult:
            self.relay.record("omo", "lead", call.text)
            return call.result(answer("omp", "서울"))

        self.tools.special["omp", "lead"] = misplaced
        self.assertIn("omo", self.only(self.run_tools(), WARN, "omp: lead").detail)

    def test_fallback_model_answered(self) -> None:
        def replaced(call: Call) -> ProcResult:
            self.relay.record("omo", "review", call.text, model="nemotron", fallback_from="inkling")
            return call.result("서울")

        self.tools.special["omo", "review"] = replaced
        finding = self.only(self.run_tools(), WARN, "omo: review")
        self.assertIn("inkling", finding.detail)
        self.assertIn("nemotron", finding.detail)
        self.assertIn("\n  llm set review nemotron", finding.fix)

    def test_question_must_arrive_as_the_model_wants_it(self) -> None:
        def sent(role: str, **fields: Any) -> Behave:
            def behave(call: Call) -> ProcResult:
                self.relay.record("omo", role, call.text, **fields)
                return call.result("서울")

            return behave

        cases: list[tuple[str, dict[str, Any], str]] = [
            ("build", {"input": "failed"}, "한국어"),
            ("build", {"input": "hangul-left"}, "한국어"),
            ("build", {"input": "translated", "hangul_left": True}, "한국어"),
            ("build", {"input": "not-applicable"}, "바꾸지 않"),
            ("quick", {"input": "translated"}, "원문"),
        ]
        for role, fields, word in cases:
            with self.subTest(role=role, **fields):
                self.tools.special = {("omo", role): sent(role, **fields)}
                self.assertIn(word, self.only(self.run_tools(), WARN, "omo: %s" % role).detail)
        self.tools.special = {("omo", "build"): sent("build", input="cached")}
        self.assert_fine(self.run_tools())

    def test_translation_switched_off_while_running_counts(self) -> None:
        self.relay.translate["nemotron"] = False  # config.toml still says true
        self.assert_fine(self.run_tools())

    def test_record_that_comes_a_little_late(self) -> None:
        def late(call: Call) -> ProcResult:
            threading.Timer(0.03, self.relay.record, ("omo", "lead", call.text)).start()
            return call.result("서울")

        self.tools.special["omo", "lead"] = late
        with patch.object(livetest, "LATE_S", 0.3):
            self.assert_fine(self.run_tools())

    def test_relay_that_stops_during_the_test(self) -> None:
        def stops(call: Call) -> ProcResult:
            self.relay.status_code = 500
            return call.result("서울")

        self.tools.special["omo", "build"] = stops
        findings = [finding for finding in self.run_tools() if finding.title == "omo: build, quick, review"]
        self.assertEqual([finding.status for finding in findings], [FAIL])
        self.assertIn("시험 도중", findings[0].detail)
        self.assertEqual(self.tools.roles("omo"), ["lead", "build"])

    def test_whole_test_ends_in_time(self) -> None:
        now = [0.0]
        lock = threading.Lock()

        def hangs(call: Call) -> ProcResult:
            assert call.timeout is not None
            with lock:
                now[0] += call.timeout
            return call.result(returncode=None, timed_out=True)

        self.tools.special = {(tool, "*"): hangs for tool in TOOLS}
        with patch.object(livetest, "LATE_S", -1):
            findings = self.run_tools(clock=lambda: now[0])
        self.assertLessEqual(max(call.timeout or 0 for call in self.tools.calls), livetest.RUN_S)
        self.assertLess(len(self.tools.calls), 19)
        self.assertFalse([finding for finding in findings if finding.status == OK])
        skipped = [finding for finding in findings if finding.status == UNKNOWN]
        self.assertTrue(skipped)
        self.assertIn("시간", skipped[0].detail)

    def test_question_cut_short_by_the_whole_test_is_not_a_failure(self) -> None:
        now = [0.0]

        def slow(call: Call) -> ProcResult:
            now[0] = livetest.TOTAL_S - 40
            return self.tools.usual(call)

        def cut(call: Call) -> ProcResult:
            now[0] += call.timeout or 0
            left = {"status": 499, "error": "답이 나오기 전에 도구가 연결을 끊었습니다."}
            self.relay.record("omo", "build", call.text, **left)
            return call.result(returncode=None, timed_out=True)

        self.tools.special = {("omo", "lead"): slow, ("omo", "build"): cut}
        with patch.object(livetest, "TOOLS", ("omo",)):
            findings = self.run_tools(clock=lambda: now[0])
        self.assertEqual([finding.status for finding in findings], [OK, UNKNOWN, UNKNOWN])
        self.assertIn("40초", findings[1].detail)
        self.assertIn("\n  llm test", findings[1].fix)
        # No earlier question had a problem, so the advice must not only point at "the problem above".
        self.assertLess(findings[1].fix.index("llm check"), findings[1].fix.index("llm test"))
        self.assertIn("없으면", findings[1].fix)
        self.assertNotIn("앞에 나온", findings[1].fix)

    def test_last_run_gets_only_what_is_left(self) -> None:
        now = [0.0]

        def slow(call: Call) -> ProcResult:
            now[0] = livetest.TOTAL_S - 40
            return self.tools.usual(call)

        self.tools.special["omo", "lead"] = slow
        self.run_tools(clock=lambda: now[0])
        timeouts = {call.role: call.timeout for call in self.tools.calls if call.tool == "omo"}
        self.assertEqual(timeouts["build"], 40)

    def test_tools_run_side_by_side_but_each_one_alone(self) -> None:
        all_started = threading.Barrier(len(TOOLS), timeout=10)
        busy: set[str] = set()

        def behave(call: Call) -> ProcResult:
            self.assertNotIn(call.tool, busy)
            busy.add(call.tool)
            if call.role == "lead":
                all_started.wait()
            time.sleep(0.01)
            busy.remove(call.tool)
            return self.tools.usual(call)

        self.tools.special = {(tool, "*"): behave for tool in TOOLS}
        self.assert_fine(self.run_tools())

    def test_interrupt_ends_the_tools(self) -> None:
        def interrupted(call: Call) -> ProcResult:
            raise KeyboardInterrupt

        self.tools.special["hermes", "lead"] = interrupted
        with patch("llmswitch.livetest.proc.kill_all") as kill_all, self.assertRaises(KeyboardInterrupt):
            self.run_tools()
        kill_all.assert_called_once_with()


class TestRunParallel(LiveCase):
    def run_parallel(self, n: int, **options: Any) -> list[Finding]:
        options = {"relay": relay_on, "address": self.relay.address} | options
        findings = run_parallel(self.cfg, n, **options)
        self.assert_plain(findings)
        return findings

    def test_all_at_once_with_one_lead(self) -> None:
        self.relay.delay_s = 0.25
        self.relay.hold_until = 24  # all of them are in the relay at once, however long the PC takes to send them
        findings = self.run_parallel(24)
        self.assert_fine(findings)
        self.assertEqual(self.relay.most_at_once, 24)
        roles = [body["model"] for body in self.relay.asked]
        self.assertEqual({r: roles.count(r) for r in roles}, {"lead": 1, "build": 8, "quick": 8, "review": 7})
        self.assertTrue(all(body["stream"] is True for body in self.relay.asked))
        self.assertEqual(len({body["messages"][-1]["content"] for body in self.relay.asked}), 24)
        self.assertIn("24개 중 24개", findings[0].detail)
        median, longest = (float(found) for found in re.findall(r"([\d.]+)초", findings[0].detail))
        self.assertLessEqual(self.relay.delay_s, median)
        self.assertLessEqual(median, longest)
        self.assertIn("최대 24개", findings[1].detail)
        self.assertIn("기다린 질문은 없습니다", findings[1].detail)

    def test_median_and_longest(self) -> None:
        self.relay.slow = {"gemma": 0.1, "nemotron": 0.5, "inkling": 1.0}  # quick, lead and build, review
        times = re.findall(r"([\d.]+)초", self.run_parallel(4)[0].detail)
        self.assertEqual([int(float(found) * 2) for found in times], [1, 2], times)

    def test_waiting_requests_are_counted(self) -> None:
        self.relay.delay_s = 0.25
        self.relay.hold_until = 6  # the first nemotron question keeps its slot until the others have arrived
        self.relay.slots["nemotron"] = 1  # for lead and two build
        findings = self.run_parallel(6)
        self.assert_fine(findings)
        self.assertIn("2개", findings[1].detail)

    def test_fallbacks_are_counted(self) -> None:
        self.relay.fallback = {"inkling": "nemotron"}
        finding = self.only(self.run_parallel(8), WARN, "대체 모델")
        self.assertIn("2개", finding.detail)
        self.assertIn("inkling", finding.detail)

    def test_a_replacement_without_an_answer_is_no_fallback(self) -> None:
        self.relay.fallback = {"inkling": "nemotron", "gemma": "inkling"}
        for trouble in ("503", "cut", "silent"):
            with self.subTest(trouble=trouble):
                self.relay.broken = {"inkling": trouble}
                findings = {finding.title: finding for finding in self.run_parallel(8)}
                self.assertEqual(findings["대체 모델"].status, WARN)
                self.assertIn("2개", findings["대체 모델"].detail)
                self.assertIn("inkling → nemotron", findings["대체 모델"].detail)
                self.assertNotIn("gemma", findings["대체 모델"].detail)

    def test_failures_are_counted_with_the_relays_reason(self) -> None:
        for trouble, reason in (("503", "오류 503번"), ("cut", "도중"), ("silent", "답이 없습니다")):
            with self.subTest(trouble=trouble):
                self.relay.broken = {"gemma": trouble}
                finding = self.only(self.run_parallel(4), FAIL, "동시 질문 4개")
                self.assertIn("4개 중 3개", finding.detail)
                self.assertIn(reason, finding.detail)

    def test_question_that_never_ends(self) -> None:
        self.relay.broken = {"gemma": "endless"}
        with patch.object(livetest, "ANSWER_S", 0.3 - self.cfg.total_wait_s):
            findings = [finding for finding in self.run_parallel(3) if finding.status != UNKNOWN]
        finding = self.only(findings, FAIL, "동시 질문 3개")
        self.assertIn("3개 중 2개", finding.detail)
        self.assertIn("0.3초 안에 답이 끝나지 않았습니다", finding.detail)

    def test_a_review_gets_the_time_that_the_relay_gives_it(self) -> None:
        self.relay.broken = {"inkling": "endless"}
        with patch.multiple(livetest, ANSWER_S=0.3 - self.cfg.total_wait_s, REVIEW_WAIT_S=self.cfg.total_wait_s + 0.4):
            findings = [finding for finding in self.run_parallel(4) if finding.status == FAIL]
        self.assertIn("0.7초 안에 답이 끝나지 않았습니다", findings[0].detail)

    def test_no_answer_at_all(self) -> None:
        self.relay.broken = dict.fromkeys(self.relay.slots, "503")
        finding = self.run_parallel(2)[0]
        self.assertEqual(finding.status, FAIL)
        self.assertIn("2개 중 0개", finding.detail)

    def test_records_that_are_no_longer_listed(self) -> None:
        with patch.object(self.relay, "record"):
            findings = self.run_parallel(2)
        self.assertIn("2개", self.only(findings, UNKNOWN, "중계기 기록").detail)

    def test_relay_not_running(self) -> None:
        findings = self.run_parallel(4, relay=relay_off)
        self.assertEqual([finding.status for finding in findings], [FAIL])
        self.assertIn("\n  llm start", findings[0].fix)
        self.assertEqual(self.relay.asked, [])

    def test_number_out_of_range(self) -> None:
        for n in (0, -1, 513):
            with self.subTest(n=n):
                self.assertEqual([finding.status for finding in self.run_parallel(n)], [FAIL])
        self.assertEqual(self.relay.asked, [])


if __name__ == "__main__":
    unittest.main()
