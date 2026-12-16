"""Tests for the translation quality check: the fixed sentences, their rules, and the way back to Korean."""

from __future__ import annotations

import unittest
from dataclasses import replace
from typing import Any
from unittest.mock import patch

from llmswitch.config import Config, Provider
from llmswitch.contracts import Finding
from llmswitch.translate import quality
from llmswitch.translate.mask import mask
from tests.fakes.fake_provider import FakeModel, FakeProvider
from tests.routing_helpers import make_config

KEY = "sk-very-secret-value"

# What a good translator answers. Every sentence also has one wrong answer its rules must catch.
ANSWERS: dict[str, tuple[str, str]] = {
    "로그인 코드는 절대 고치지 마세요.": ("Never modify the login code.", "Only modify the login code."),
    "이 함수의 이름은 바꾸지 말고 그대로 두세요.": (
        "Do not change the name of this function; leave it as it is.",
        "Change only the name of this function.",
    ),
    "테스트가 통과하지 않으면 커밋하지 마세요.": (
        "Do not commit if the tests do not pass.",
        "Commit if the tests do not pass.",
    ),
    "설정 파일은 지우지 말고 백업만 하세요.": (
        "Do not delete the configuration file; just back it up.",
        "Just delete the configuration file and back it up.",
    ),
    "이 파일만 수정하세요.": ("Modify only this file.", "Do not modify this file."),
    "src 폴더 안에서만 검색하세요.": ("Search only inside the src folder.", "Search only inside the folder."),
    "다른 파일은 건드리지 말고 이 파일만 수정하세요.": (
        "Modify only this file and leave the other files alone.",
        "Modify only this file and the other files.",
    ),
    "테스트 파일을 제외하고 모두 정리하세요.": (
        "Clean up everything except the test files.",
        "Clean up only the test files.",
    ),
    "오류가 있는 줄만 보여 주고 설명은 하지 마세요.": (
        "Show only the lines with errors and do not explain.",
        "Show only the lines with errors and explain them.",
    ),
    "재시도는 최대 3번, 대기 시간은 15초로 바꾸세요.": (
        "Change the retries to a maximum of three and the wait time to 15 seconds.",
        "Change the retries to a maximum of 3 and the wait time to 50 seconds.",
    ),
    "1,024개 중에서 37개만 남기고 나머지는 삭제하세요.": (
        "Keep only 37 of the 1,024 and delete the rest.",
        "Keep only 1,024 and delete the rest.",
    ),
    "버전을 2.4.1에서 2.5.0으로 올리세요.": (
        "Upgrade the version from 2.4.1 to 2.5.0.",
        "Change the version from 2.5.0 to 2.4.1.",
    ),
    "src/app/main.py의 42번째 줄을 고치세요.": (
        "Fix line 42 of src/app/main.py.",
        "Fix line 24 of src/app/main.py.",
    ),
    r"C:\work\demo\config.toml 파일을 읽고 내용은 바꾸지 마세요.": (
        r"Read C:\work\demo\config.toml and do not change its contents.",
        r"Read C:\work\demo\config.toml and only change its contents.",
    ),
    "docs/guide.md에 있는 표를 README.md로 옮기세요.": (
        "Move the table in docs/guide.md to README.md.",
        "Move the table in README.md to docs/guide.md.",
    ),
    "`get_user_name` 함수를 `load_user`로 바꿔 주세요.": (
        "Please rename the `get_user_name` function to `load_user`.",
        "Please rename the `load_user` function to `get_user_name`.",
    ),
    "MAX_RETRY 값은 그대로 두고 timeout_ms만 늘리세요.": (
        "Leave MAX_RETRY as it is and increase only timeout_ms.",
        "Leave max retry as it is and increase only timeout_ms.",
    ),
    "userId를 user_id로 통일하되 API 응답은 바꾸지 마세요.": (
        "Unify userId to user_id, but do not change the API response.",
        "Unify user ID to user_id, but do not change the API response.",
    ),
    '버튼 글자를 "저장"에서 "Save"로 바꾸세요.': (
        'Change the button text from "저장" to "Save".',
        'Change the button text from "Save" to "저장".',
    ),
    "오류 문구 '파일을 찾을 수 없습니다'가 나오면 실행을 멈추세요.": (
        "Stop the run when the error message '파일을 찾을 수 없습니다' appears.",
        "Continue the run when the error message '파일을 찾을 수 없습니다' appears.",
    ),
}


def masked_answer(source: str, answer: str) -> tuple[str, str]:
    """The masked text the translator model sees, and ``answer`` with the same placeholders."""
    seen = mask(source, "ko-en")
    for index, span in enumerate(seen.spans):
        answer = answer.replace(span, "⟦%d⟧" % index)
    return seen.text, answer


class TestQuality(unittest.TestCase):
    def setUp(self) -> None:
        self.answers = {source: good for source, (good, _) in ANSWERS.items()}

    def translate(self, text: str, direction: str) -> str:
        if direction == "en-ko":
            return "시험용으로 한국어로 되돌린 문장입니다. " * 4 + text
        return dict(masked_answer(*pair) for pair in self.answers.items())[text]

    def config(self, provider: FakeProvider) -> Config:
        cfg = make_config()
        address = Provider("company", provider.base_url, api_key_env="LLMSWITCH_COMPANY_KEY")
        return replace(cfg, models={name: replace(spec, provider=address) for name, spec in cfg.models.items()})

    def run_quality(self, seconds: float = 20, **provider: Any) -> list[Finding]:
        models = {"org/" + name: FakeModel() for name in ("nemotron", "gemma", "inkling")}
        options: dict[str, Any] = {"key": KEY, "translate": self.translate} | provider
        with FakeProvider(models, **options) as self.provider:
            findings = quality.run(self.config(self.provider), env={"LLMSWITCH_COMPANY_KEY": KEY}, seconds=seconds)
        self.assertNotIn(KEY, repr(findings))
        return findings

    def test_the_twenty_sentences(self) -> None:
        self.assertEqual([sentence.text for sentence in quality.SENTENCES], list(ANSWERS))
        self.assertEqual(len(ANSWERS), 20)

    def test_good_translations_pass_and_come_back_from_the_model_that_reads_english(self) -> None:
        findings = self.run_quality()
        self.assertEqual([f for f in findings if f.status != "정상"], [])
        self.assertEqual(len(findings), 20)
        for finding, (source, (good, _)) in zip(findings, ANSWERS.items(), strict=True):
            self.assertIn(source, finding.title)
            self.assertIn(good, finding.detail)
            self.assertIn("되돌린 문장", finding.detail)
        used = [body["model"] for body in self.provider.bodies("/v1/chat/completions")]
        self.assertEqual({model: used.count(model) for model in used}, {"org/gemma": 20, "org/nemotron": 20})

    def test_every_sentence_catches_its_wrong_translation(self) -> None:
        self.answers = {source: wrong for source, (_, wrong) in ANSWERS.items()}
        for finding in self.run_quality():
            with self.subTest(title=finding.title):
                self.assertEqual(finding.status, "실패")
                self.assertIn("llm translation nemotron off", finding.fix)

    def test_other_good_wordings_pass(self) -> None:
        for source, *wordings in (
            (
                "로그인 코드는 절대 고치지 마세요.",
                "Leave the login code untouched.",
                "Don't ever touch the login code.",
            ),
            (
                "테스트가 통과하지 않으면 커밋하지 마세요.",
                "If the tests don't pass, don't commit.",
                "Only commit if the tests pass.",
            ),
            ("설정 파일은 지우지 말고 백업만 하세요.", "Just back up the config file without deleting it."),
            ("테스트 파일을 제외하고 모두 정리하세요.", "Clean up all files, excluding the test files."),
            ("버전을 2.4.1에서 2.5.0으로 올리세요.", "Bump to version 2.5.0 from 2.4.1."),
            ("`get_user_name` 함수를 `load_user`로 바꿔 주세요.", "Replace `get_user_name` with `load_user`."),
            (
                "userId를 user_id로 통일하되 API 응답은 바꾸지 마세요.",
                "Standardize userId as user_id without changing the API response.",
            ),
        ):
            for wording in wordings:
                with self.subTest(wording=wording):
                    self.answers[source] = wording
                    self.assertEqual([f.detail for f in self.run_quality() if f.status != "정상"], [])

    def test_lost_negation_fails_only_that_sentence(self) -> None:
        source = "로그인 코드는 절대 고치지 마세요."
        self.answers[source] = "Modify the login code."
        failed = [f for f in self.run_quality() if f.status != "정상"]
        self.assertEqual([f.status for f in failed], ["실패"])
        self.assertIn(source, failed[0].title)
        self.assertIn("하지 마세요", failed[0].detail)

    def test_failing_way_back_does_not_fail_the_sentence(self) -> None:
        def translate(text: str, direction: str) -> str:
            return "Still English text here." if direction == "en-ko" else self.translate(text, direction)

        findings = self.run_quality(translate=translate)
        self.assertEqual({f.status for f in findings}, {"정상"})
        self.assertIn("한국어로 되돌리지 못했습니다", findings[0].detail)

    def test_translator_out_of_reach_is_one_finding(self) -> None:
        for broken in ({"key": "another"}, {"hang": ("chat",)}):
            with self.subTest(broken=broken):
                findings = self.run_quality(seconds=1, **broken)
                self.assertEqual([f.status for f in findings], ["실패"])
                self.assertIn("llm check", findings[0].fix)

    def test_proxy_setting_that_cannot_be_used_is_one_finding(self) -> None:
        cfg = make_config()
        address = Provider("company", "http://llm.corp.example:8000/v1")
        cfg = replace(cfg, models={name: replace(spec, provider=address) for name, spec in cfg.models.items()})
        with patch.dict("os.environ", {"ALL_PROXY": "socks5://127.0.0.1:9", "NO_PROXY": ""}):
            findings = quality.run(cfg, env={}, seconds=5)
        self.assertEqual([f.status for f in findings], ["실패"])
        self.assertIn("llm check", findings[0].fix)

    def test_without_a_model_that_reads_english(self) -> None:
        with FakeProvider({"org/gemma": FakeModel()}, translate=self.translate) as provider:
            cfg = self.config(provider)
            cfg = replace(cfg, models={name: replace(spec, translate=False) for name, spec in cfg.models.items()})
            findings = quality.run(cfg, env={}, seconds=20)
        self.assertEqual({f.status for f in findings}, {"정상"})


if __name__ == "__main__":
    unittest.main()
