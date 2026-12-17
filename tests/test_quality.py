"""Tests for the translation quality check: the fixed sentences, their rules, and the way back to Korean."""

from __future__ import annotations

import unittest
from dataclasses import replace
from typing import Any
from unittest.mock import patch

from llmswitch.config import Config, Provider
from llmswitch.contracts import Finding
from llmswitch.translate import quality
from llmswitch.translate.defaults import DEFAULT_TRANSLATION
from llmswitch.translate.mask import mask
from llmswitch.translate.translator import polarity_ok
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


# More answers that say something else, most of them with every word that has to occur.
WRONG: dict[str, list[str]] = {
    "로그인 코드는 절대 고치지 마세요.": [
        "Never ask, always modify the login code.",
        "Do not leave the login code unchanged.",
        "Do not leave the login code as-is.",
        "You don't need to leave the login code as it is.",
        "Maintain the login code.",
        "Do not modify anything except the login code.",
        "Do not just modify the login code.",
        "Never stop modifying the login code.",
        "Never modify the logout page.",
        "Under no circumstances should the login code not be modified.",
        "Under no circumstances should anything other than the login code be modified.",
    ],
    "이 함수의 이름은 바꾸지 말고 그대로 두세요.": [
        "Do not leave the name of this function as it is; change it.",
        "Leave this file as it is and change the name of this function.",
        "Do not change this function, only its name.",
    ],
    "테스트가 통과하지 않으면 커밋하지 마세요.": [
        "Do not commit if the tests pass.",
        "Only commit if the tests do not pass.",
        "Only commit if the tests fail.",
        "Do not commit unless the tests fail.",
        "If the tests pass, do not commit.",
        "Do not commit the tests.",
        "Do not commit if the tests do not fail.",
        "Do not commit if the test does not fail.",
        "If the tests never fail, do not commit.",
        "Do not commit if no tests fail.",
        "Do not commit if none of the tests fail.",
    ],
    "설정 파일은 지우지 말고 백업만 하세요.": [
        "Do not back up the configuration file, just delete it.",
        "Do not delete or back up the configuration file.",
        "Do not delete the backup; delete only the configuration file.",
        "Do not delete the configuration file.",
    ],
    "이 파일만 수정하세요.": [
        "Do not modify only this file.",
        "Only modify the other files, not this file.",
        "Modify everything except this file.",
        "Modify this file only if needed.",
        "Only read this file.",
        "Modify any file other than this one.",
        "Do not modify any file other than the tests.",
        "Modify anything other than this file.",
        "Do not modify anything other than the other file.",
        "Modify no file, not even this one.",
        "Do not modify this file or anything else.",
    ],
    "src 폴더 안에서만 검색하세요.": [
        "Search only outside the src folder.",
        "Do not search only inside the src folder.",
        "Only search the folders other than src.",
        "Search everywhere, not only in the src folder.",
        "Do not restrict the search to the src folder.",
    ],
    "다른 파일은 건드리지 말고 이 파일만 수정하세요.": [
        "Do not touch this file; modify only the other files.",
        "Modify only the other files and do not touch this file.",
        "Do not modify only this file, modify the other files too.",
        "Do not touch the other files or this file.",
        "Modify any file other than this one.",
    ],
    "테스트 파일을 제외하고 모두 정리하세요.": [
        "Clean up nothing except the test files.",
        "Clean up everything, not only the test files.",
        "Clean up everything without excluding the test files.",
        "Do not clean up everything except the test files.",
        "Exclude everything except the test files.",
        "Clean up nothing but the test files.",
        "Clean up everything, but also the test files.",
    ],
    "오류가 있는 줄만 보여 주고 설명은 하지 마세요.": [
        "Do not show the lines with errors, only explain them.",
        "Only explain the lines with errors and do not show them.",
        "Show only the lines without errors and do not explain.",
        "Show only the lines with errors and do not leave out the explanation.",
        "Show the lines with errors and do not explain only the warnings.",
        "Only show that there is an error and do not provide an explanation.",
    ],
    "재시도는 최대 3번, 대기 시간은 15초로 바꾸세요.": [
        "Change to a maximum of 15 retries and a wait time of 3 seconds.",
        "Set the maximum wait time to 3 seconds and retry 15 times.",
        "Change the retries to at least 3 and the maximum wait time to 15 seconds.",
        "Change the retries to a maximum of 3 and the wait time to 15 minutes.",
        "Change the wait time to 3 and the retries to a maximum of 15 seconds.",
        "Do not change the retries to a maximum of 3 or the wait time to 15 seconds.",
    ],
    "1,024개 중에서 37개만 남기고 나머지는 삭제하세요.": [
        "Delete only 37 of the 1,024 and keep the rest.",
        "Keep 1,024, delete 37 and remove nothing else.",
        "Do not keep the 37 of the 1,024 and do not delete the rest.",
        "Keep only 37 of the 1,024 and do not delete the rest.",
        "Do not delete all except 37 out of 1,024.",
        "Keep all except 37 out of 1,024.",
        "Delete all 37 except the 1,024.",
    ],
    "버전을 2.4.1에서 2.5.0으로 올리세요.": [
        "Do not upgrade the version from 2.4.1 to 2.5.0.",
        "Downgrade the version to 2.4.1 from 2.5.0.",
        "Keep version 2.4.1 as well as 2.5.0.",
    ],
    "src/app/main.py의 42번째 줄을 고치세요.": [
        "Fix 42 lines in src/app/main.py.",
        "Do not fix line 42 of src/app/main.py.",
        "Fix the first line of src/app/main.py in 42 seconds.",
    ],
    r"C:\work\demo\config.toml 파일을 읽고 내용은 바꾸지 마세요.": [
        r"Do not read C:\work\demo\config.toml and change its contents.",
        r"Change C:\work\demo\config.toml and do not read its contents.",
        r"Read C:\work\demo\config.toml and do not leave its contents unchanged.",
    ],
    "docs/guide.md에 있는 표를 README.md로 옮기세요.": [
        "Do not move the table in docs/guide.md to README.md.",
        "Compare the table in docs/guide.md to README.md.",
        "Move the table to docs/guide.md from README.md.",
    ],
    "`get_user_name` 함수를 `load_user`로 바꿔 주세요.": [
        "Please do not rename the `get_user_name` function to `load_user`.",
        "Please use `get_user_name` instead of `load_user`.",
    ],
    "MAX_RETRY 값은 그대로 두고 timeout_ms만 늘리세요.": [
        "Leave timeout_ms as it is and only increase MAX_RETRY.",
        "Only increase MAX_RETRY and timeout_ms.",
        "Leave MAX_RETRY as it is and do not increase timeout_ms.",
        "Leave MAX_RETRY as it is and only decrease timeout_ms.",
        "Do not leave MAX_RETRY as it is, and increase only timeout_ms.",
        "Leave both MAX_RETRY and timeout_ms as they are.",
        "Do not change MAX_RETRY or increase timeout_ms.",
        "Do not keep the MAX_RETRY value and only increase timeout_ms.",
        "Don't just keep MAX_RETRY, only increase timeout_ms.",
        "There is no need to keep the MAX_RETRY value, only increase timeout_ms.",
        "There is no need to keep MAX_RETRY as is, only increase timeout_ms.",
        "Do not maintain MAX_RETRY as-is and only increase timeout_ms.",
        "MAX_RETRY must not stay as it is; only increase timeout_ms.",
        "MAX_RETRY shouldn't be kept as is; only increase timeout_ms.",
        "Keep the timeout_ms value and only increase MAX_RETRY.",
        "Keep timeout_ms at its current value and only increase MAX_RETRY.",
        "Keep the MAX_RETRY and timeout_ms values and only increase timeout_ms.",
        "Keep changing the MAX_RETRY value and only increase timeout_ms.",
        "Keep the new MAX_RETRY value and only increase timeout_ms.",
        "Leave out MAX_RETRY and only increase timeout_ms.",
        "Only increase `MAX_RETRY` and `timeout_ms`.",
        "Leave `MAX_RETRY` as it is, but increase `MAX_RETRY` and `timeout_ms`.",
        "Keep the MAX_RETRY value and increase timeout_ms along with MAX_RETRY.",
    ],
    "userId를 user_id로 통일하되 API 응답은 바꾸지 마세요.": [
        "Unify user_id to userId, but do not change the API response.",
        "Do not unify userId to user_id, but change the API response.",
        "Unify userId to user_id and change the API response, not the names.",
        "Unify userId to user_id, but do not leave the API response unchanged.",
        "Do not unify userId to user_id and do not change the API response.",
    ],
    '버튼 글자를 "저장"에서 "Save"로 바꾸세요.': [
        'Do not change the button text from "저장" to "Save".',
        'Use "저장" instead of "Save" as the button text.',
    ],
    "오류 문구 '파일을 찾을 수 없습니다'가 나오면 실행을 멈추세요.": [
        "Do not stop the run when the error message '파일을 찾을 수 없습니다' appears.",
        "Stop the run unless the error message '파일을 찾을 수 없습니다' appears.",
        "Stop showing the error message '파일을 찾을 수 없습니다' and keep running.",
        "If the error message '파일을 찾을 수 없습니다' does not appear, stop the run.",
    ],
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

    def test_each_word_has_to_belong_to_its_object(self) -> None:
        """The rules alone: the general checks for a lost "not" and for lost numbers and names are off."""
        self.assertEqual(list(WRONG), list(ANSWERS))
        off = {"polarity_check": False, "facts_check": False}
        unchecked = {**DEFAULT_TRANSLATION, "input": {**DEFAULT_TRANSLATION["input"], **off}}
        for turn in range(max(map(len, WRONG.values()))):
            # Turn after turn a sentence gets the next wrong answer; once all of them were given, they come round again,
            # so that only the sentences that still have a new one are asked.
            asked = {source: wrong[turn] for source, wrong in WRONG.items() if turn < len(wrong)}
            self.answers = asked
            sentences = [sentence for sentence in quality.SENTENCES if sentence.text in asked]
            with (
                patch.object(quality, "DEFAULT_TRANSLATION", unchecked),
                patch.object(quality, "SENTENCES", sentences),
            ):
                findings = self.run_quality()
            for finding, answer in zip(findings, asked.values(), strict=True):
                with self.subTest(answer=answer):
                    self.assertEqual(finding.status, "실패")
                    self.assertIn("빠지거나 바뀐 것", finding.detail)

    def test_other_good_wordings_pass(self) -> None:
        for source, *wordings in (
            (
                "로그인 코드는 절대 고치지 마세요.",
                "Leave the login code untouched.",
                "Don't ever touch the login code.",
                "The login code must never be modified.",
                "Under no circumstances should you change the login code.",
                "Do not make any changes to the login code.",
                "Never, ever fix the login code.",
                "Do not under any circumstances edit the login code.",
                "Leave the login code alone.",
                "Never modify the sign-in code.",
                "Leave the login code as-is.",
                "Make no changes to the login code.",
                "Under no circumstances should the login code be modified.",
                "Under no circumstances is the login code to be changed.",
            ),
            (
                "이 함수의 이름은 바꾸지 말고 그대로 두세요.",
                "Leave this function's name as is.",
                "Keep the name of this function the same.",
                "Do not rename this function; keep the name unchanged.",
                "Don't change this function's name, just leave it as it is.",
                "Keep the function name intact without changing it.",
                "The name of this function should not be changed. Leave it as is.",
                "Keep the name of this function as-is.",
            ),
            (
                "테스트가 통과하지 않으면 커밋하지 마세요.",
                "If the tests don't pass, don't commit.",
                "Only commit if the tests pass.",
                "Do not commit unless the tests pass.",
                "Don't commit if the tests fail.",
                "Do not commit until all tests have passed.",
                "Never commit when a test is failing.",
                "Do not commit without passing tests.",
                "If the test does not pass, do not make a commit.",
                "Commit only when all the tests are passing.",
                "Do not commit if any of the tests fail.",
                "Do not commit while the tests are still failing.",
            ),
            (
                "설정 파일은 지우지 말고 백업만 하세요.",
                "Just back up the config file without deleting it.",
                "Only back up the settings file; don't delete it.",
                "Don't remove the configuration file, only make a backup.",
                "Do not delete the config files but just back them up.",
            ),
            (
                "이 파일만 수정하세요.",
                "Only modify this file.",
                "Edit this file only.",
                "Please only make changes to this file.",
                "Modify just this one file.",
                "Change only this particular file.",
                "Only this file should be modified.",
                "Do not modify any file other than this one.",
                "Do not change any files except this file.",
                "Do not modify anything other than this file.",
                "Don't change anything except this file.",
                "Modify no file other than this one.",
                "Change no files except this one.",
            ),
            (
                "src 폴더 안에서만 검색하세요.",
                "Only search within the `src` folder.",
                "Search in the src folder only.",
                "Limit your search to the src directory only.",
                "Search exclusively inside src.",
                "Only search in src.",
                "Restrict the search to the src folder.",
            ),
            (
                "다른 파일은 건드리지 말고 이 파일만 수정하세요.",
                "Do not touch any other files; modify only this file.",
                "Don't touch other files, only edit this one.",
                "Edit only this file without touching the others.",
                "Only modify this file, and leave all other files untouched.",
                "Modify this file only and do not change anything else.",
                "Do not modify other files, only this file.",
                "Leave the rest of the files as they are and change only this file.",
                "Leave other files as-is and modify only this file.",
                "Do not modify any file other than this one.",
                "Do not modify anything other than this file.",
                "Modify no file other than this one.",
            ),
            (
                "테스트 파일을 제외하고 모두 정리하세요.",
                "Clean up all files, excluding the test files.",
                "Except for the test files, clean up everything.",
                "Organize everything except for test files.",
                "Clean up everything, but do not touch the test files.",
                "Clean up all the files without the test files.",
                "Tidy up all files except test files.",
                "Clean up everything, but keep the test files as-is.",
                "Clean up everything but the test files.",
            ),
            (
                "오류가 있는 줄만 보여 주고 설명은 하지 마세요.",
                "Only show the lines that contain errors, without any explanation.",
                "Show me just the lines with errors; no explanations.",
                "Show the error lines only and don't provide an explanation.",
                "Only display lines with errors, and do not include explanations.",
                "Just print the lines that have an error. Don't explain anything.",
                "Show only the erroneous lines and do not provide explanations.",
            ),
            (
                "재시도는 최대 3번, 대기 시간은 15초로 바꾸세요.",
                "Change the maximum number of retries to 3 and the wait time to 15 seconds.",
                "Set retries to at most 3 and the timeout to 15s.",
                "Retry up to three times and wait fifteen seconds.",
                "Change it to a maximum of 3 retries with a 15-second delay.",
                "Set the wait time to 15 seconds and the max retries to 3.",
                "Limit retries to 3 and change the waiting time to 15 sec.",
                "Change retries to 3 times maximum, and wait time to 15 seconds.",
            ),
            (
                "1,024개 중에서 37개만 남기고 나머지는 삭제하세요.",
                "Out of 1024, leave just 37 and remove the others.",
                "Of the 1,024 items, retain only 37 and delete the remaining ones.",
                "Keep only 37 out of 1,024 items and delete everything else.",
                "Delete all except 37 out of 1,024.",
                "Delete everything except for 37 of the 1,024 items.",
            ),
            (
                "버전을 2.4.1에서 2.5.0으로 올리세요.",
                "Bump to version 2.5.0 from 2.4.1.",
                "Raise the version number from 2.4.1 up to 2.5.0.",
            ),
            (
                "src/app/main.py의 42번째 줄을 고치세요.",
                "Fix the 42nd line in src/app/main.py.",
                "In src/app/main.py, modify line number 42.",
                "Please correct line 42 in `src/app/main.py`.",
            ),
            (
                r"C:\work\demo\config.toml 파일을 읽고 내용은 바꾸지 마세요.",
                r"Read the file C:\work\demo\config.toml without modifying its contents.",
                r"Read C:\work\demo\config.toml, but don't modify it.",
                r"Read the C:\work\demo\config.toml file and leave its contents unchanged.",
                r"Read the file at C:\work\demo\config.toml. The contents must not be changed.",
                r"Read C:\work\demo\config.toml and leave the contents as-is.",
            ),
            (
                "docs/guide.md에 있는 표를 README.md로 옮기세요.",
                "Move the table from docs/guide.md into README.md.",
                "Transfer the table located in docs/guide.md to README.md.",
                "Take the table in docs/guide.md and move it to README.md.",
            ),
            (
                "`get_user_name` 함수를 `load_user`로 바꿔 주세요.",
                "Replace `get_user_name` with `load_user`.",
                "Use `load_user` instead of the `get_user_name` function.",
            ),
            (
                "MAX_RETRY 값은 그대로 두고 timeout_ms만 늘리세요.",
                "Keep MAX_RETRY the same and increase only timeout_ms.",
                "Do not change MAX_RETRY; only increase timeout_ms.",
                "Keep the MAX_RETRY value as is, and only increase timeout_ms.",
                "Increase only timeout_ms without changing the value of MAX_RETRY.",
                "Leave the MAX_RETRY value unchanged and just raise the timeout_ms.",
                "Only increase timeout_ms, leaving MAX_RETRY as it is.",
                "Keep the MAX_RETRY value and only increase timeout_ms.",
                "Keep the current MAX_RETRY value and only increase timeout_ms.",
                "Keep MAX_RETRY at its current value and only increase timeout_ms.",
                "Retain the MAX_RETRY value and only increase timeout_ms.",
                "Maintain the MAX_RETRY value and only increase timeout_ms.",
                "Maintain MAX_RETRY as is, and only increase timeout_ms.",
                "Leave MAX_RETRY as-is and only increase timeout_ms.",
                "Preserve the value of MAX_RETRY and increase only timeout_ms.",
                "Keep MAX_RETRY, but increase timeout_ms only.",
                "Retain MAX_RETRY's value and only increase timeout_ms.",
                "Keep MAX_RETRY fixed and only increase timeout_ms.",
                "Keep the value of MAX_RETRY the way it is and only increase timeout_ms.",
                "Keep MAX_RETRY as it currently is and only increase timeout_ms.",
                "The MAX_RETRY value should stay at its current value; only increase timeout_ms.",
                "The MAX_RETRY value should be kept as is; only increase timeout_ms.",
                "Only increase timeout_ms while keeping the MAX_RETRY value.",
                "Only increase timeout_ms while keeping MAX_RETRY unchanged.",
                "Leave `MAX_RETRY` as it is and increase only `timeout_ms`.",
                "Keep the `MAX_RETRY` value and only increase `timeout_ms`.",
            ),
            (
                "오류 문구 '파일을 찾을 수 없습니다'가 나오면 실행을 멈추세요.",
                "If the error message '파일을 찾을 수 없습니다' appears, stop execution.",
                "If you see the error '파일을 찾을 수 없습니다', stop.",
                "Abort the process if the error text '파일을 찾을 수 없습니다' shows up.",
                "When '파일을 찾을 수 없습니다' appears as an error, execution should be stopped.",
            ),
            (
                "userId를 user_id로 통일하되 API 응답은 바꾸지 마세요.",
                "Standardize userId as user_id without changing the API response.",
                "Change all userId to user_id, but leave API responses unchanged.",
                "Unify userId to user_id, but leave the API response as-is.",
                "Unify userId as user_id, but maintain the API response as is.",
                "Standardize userId to user_id, but do not change API responses.",
                "Unify userId into user_id, but the API response must not be changed.",
                "Standardize on user_id instead of userId, but do not modify the responses of the API.",
            ),
        ):
            self.assertIn(source, ANSWERS)
            for wording in wordings:
                with self.subTest(wording=wording):
                    self.assertEqual(self.lost(source, wording), [])

    def lost(self, source: str, answer: str) -> list[str]:
        """What is missing according to the rules, or the translator's own check."""
        (sentence,) = (sentence for sentence in quality.SENTENCES if sentence.text == source)
        return quality.lost(sentence, answer) + ["polarity"] * (not polarity_ok(source, answer))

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
                findings = self.run_quality(seconds=0.3, **broken)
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
