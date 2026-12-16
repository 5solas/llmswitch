"""Tests for the check that a translation keeps the numbers and the code names of the question."""

from __future__ import annotations

import time
import unittest

from llmswitch.translate.facts import missing
from llmswitch.translate.mask import mask
from tests.test_quality import ANSWERS, masked_answer

LOST = (
    # source, translation, what is missing
    (
        "타임아웃을 30초에서 45초로 바꾸고 retry_count는 건드리지 마.",
        "Modify only this file and do not touch the other files.",
        ["retry_count", "30", "45"],
    ),
    ("30초로 바꿔", "Change it to 300 seconds", ["30"]),
    ("버전을 2.4.1에서 2.5.0으로 올려", "Upgrade from 2.4.1 to 2.5.1", ["2.5.0"]),
    ("3번만 다시 시도해", "Retry only a few more than five times", []),  # "a few" may be three
    ("5번만 다시 시도해", "Retry only a few times", ["5"]),
    ("값을 1로 바꿔", "Change a value", ["1"]),
    ("0.5를 곱해", "Multiply by 5", ["0.5"]),
    ("-1을 반환해", "Return 1", ["1"]),
    ("userId를 쓰지 마", "Do not use the user ID", ["userId"]),
    ("max_tokens=4096으로 해", "Set the maximum to 4096 tokens", ["max_tokens"]),
    ("max_tokens=4096으로 해", "Set max_tokens to 8192", ["4096"]),
    ("결과를 x*2로 바꿔", "Change the result to x", ["x*2", "2"]),
    ("a->b 순서로 봐", "Look at b, a", ["a->b"]),
    ("count != 0 이면 멈춰", "Stop if count is 0", ["count!=0"]),
    ("--force 옵션은 빼 줘", "Leave out the force option", ["--force"]),
    ("--max 옵션을 써", "Use the --max-old option", ["--max"]),
    ("git push -f 하지 마", "Do not run git push", ["-f"]),
    ("numpy.ndarray를 반환해", "Return an array", ["numpy.ndarray"]),
    ("std::vector를 써", "Use a vector", ["std::vector"]),
    ("__init__을 고쳐", "Fix the init method", ["__init__"]),
    ("UserService 클래스를 나눠", "Split the user service class", ["UserService"]),
    ("base64로 바꿔", "Encode it", ["base64"]),
    ("API 응답은 그대로 둬", "Leave the response as it is", ["API"]),
    ("MAX_RETRY를 늘려", "Increase max retry", ["MAX_RETRY"]),
    ("dev@example.com으로 보내", "Send it by mail", ["dev@example.com"]),
    ("C++로 짜 줘", "Write it in C", ["C++"]),
    ("5천 건만 처리해", "Process only 5 items", ["5"]),
)

KEPT = (
    ("1,024개를 지워", "Delete 1024 items"),
    ("1024개를 지워", "Delete 1,024 items"),
    ("3번 시도해", "Try three times"),
    ("3번 시도해", "Try 3 times"),
    ("3번 항목을 봐", "Look at item no. 3"),
    ("15초로 바꿔", "Change it to 15 seconds"),
    ("15초로 바꿔", "Change it to fifteen seconds"),
    ("15초 제한", "A 15-second limit"),
    ("3개를 골라", "Choose three"),
    ("42번째 줄을 고쳐", "Fix line 42"),
    ("42번째 줄을 고쳐", "Fix the 42nd line"),
    ("21번째 줄을 고쳐", "Fix the twenty-first line"),
    ("1번 파일", "The first file"),
    ("2번째 파일", "The second file"),
    ("2번 실행해", "Run it twice"),
    ("2배로 늘려", "Double it"),
    ("두 개 중 1개만 남겨", "Keep only one of the two"),
    ("1시간마다 실행해", "Run it every hour"),
    ("1줄로 요약해", "Summarize it in a single line"),
    ("10만 건을 처리해", "Process 100,000 records"),
    ("10만 건을 처리해", "Process 100K records"),
    ("10만 남기고 지워", "Delete all but 10"),
    ("3백만 원", "Three million won"),
    ("1만 5천 명", "Fifteen thousand people"),
    ("1만 5천 명", "15,000 people"),
    ("2억 원", "200 million won"),
    ("1.5배로 늘려", "Increase it to one and a half times the size"),
    ("0.5초 기다려", "Wait half a second"),
    ("50%만 써", "Use only half"),
    ("50%만 써", "Use only 50 percent"),
    ("0개면 멈춰", "Stop if there are none"),
    ("12월 25일에 배포해", "Deploy on December 25"),
    ("2024.12.17까지", "By December 17, 2024"),
    ("2024-12-17까지", "By December 17, 2024"),
    ("2024. 12. 17.까지", "By Dec 17, 2024"),
    ("오후 15시에 시작해", "Start at 3 PM"),
    ("15:30에 시작해", "Start at 3:30 p.m."),
    ("3~5개를 골라", "Choose three to five"),
    ("24시간 안에", "Within a day"),
    ("3분의 1만 남겨", "Keep only one third"),
    ("-1을 반환해", "Return -1"),
    ("-1을 반환해", "Return minus 1"),
    ("- 3개를 골라\n- 5개를 지워", "- Choose 3\n- Delete 5"),
    ("1. 로그인을 고쳐\n2. 배포해", "1. Fix the login\n2. Deploy it"),
    ("timeout이 나면 retry 해", "Retry if it times out"),
    ("github에서 issue를 closed로 바꿔", "Close the issue on GitHub"),
    ("python3으로 실행해", "Run it with Python 3"),
    ("python3.14로 실행해", "Run it with Python 3.14"),
    ("utf8로 저장해", "Save it as UTF-8"),
    ("v2로 올려", "Upgrade to version 2"),
    ("gpt-4o를 써", "Use GPT-4o"),
    ("5MB까지 받아", "Accept up to 5 MB"),
    ("API를 모두 정리해", "Clean up all APIs"),
    ("DB를 백업해", "Back up the database"),
    ("PR을 올려", "Open a pull request"),
    ("UserService들을 합쳐", "Merge the UserServices"),
    ("retry_count는 건드리지 마", "Do not touch `retry_count`"),
    ("max_tokens=4096으로 해", "Set max_tokens to 4096"),
    ("결과를 x*2로 바꿔", "Change the result to `x * 2`"),
    ("결과를 x * 2로 바꿔", "Change the result to x*2"),
    ("결과를 x*2로 바꿔", "Change the result to x times 2"),
    ("x > 10 이면 멈춰", "Stop if x is greater than 10"),
    ("count != 0 이면 멈춰", "Stop if count is not 0"),
    ("main -> dev로 바꿔", "Change from main to dev"),
    ("Ctrl+C로 꺼", "Quit with Ctrl-C"),
    ("REST **API** 서버를 고쳐", "Fix the REST API server"),
    ("e.g. 이런 것", "For example this"),
    ("--force 옵션은 빼 줘", "Leave out the `--force` option"),
    ("total = price * 2  # 두 배로 계산", "total = price * 2  # calculate double"),
    ("dev@example.com으로 보내", "Send it to dev@example.com."),
    ("numpy.ndarray를 반환해", "Return a numpy.ndarray."),
    ("AM 9시에 시작해", "Start at 9 a.m."),
)

# Recorded from the real models, see docs/research/2026-12-17-live-comparisons.md.
RECORDED = {
    "로그인 코드는 절대 고치지 마세요.": ["Never change the login code."],
    "재시도는 최대 3번, 대기 시간은 15초로 바꾸세요.": [
        "Change the maximum number of retries to 3 and the wait time to 15 seconds.",
        "Change the retry to a maximum of 3 times and the wait time to 15 seconds.",
    ],
    "1,024개 중에서 37개만 남기고 나머지는 삭제하세요.": [
        "Delete all except 37 out of 1,024.",
        "Out of 1,024 items, keep only 37 and delete the rest.",
    ],
    "src/app/main.py의 42번째 줄을 고치세요.": ["Please fix line 42 of src/app/main.py."],
    "MAX_RETRY 값은 그대로 두고 timeout_ms만 늘리세요.": [
        "Keep the MAX_RETRY value as it is and only increase timeout_ms.",
        "Keep the MAX_RETRY value as is and only increase timeout_ms.",
    ],
    "userId를 user_id로 통일하되 API 응답은 바꾸지 마세요.": [
        "Unify userId to user_id, but do not change the API response."
    ],
}


class TestMissing(unittest.TestCase):
    def test_what_is_lost(self) -> None:
        for source, english, lost in LOST:
            with self.subTest(source=source, english=english):
                self.assertEqual(sorted(missing(source, english)), sorted(lost))

    def test_correct_wordings(self) -> None:
        for source, english in KEPT:
            with self.subTest(source=source, english=english):
                self.assertEqual(missing(source, english), [])

    def test_the_twenty_sentences(self) -> None:
        for source, (good, _) in ANSWERS.items():
            for english in (good, *RECORDED.get(source, ())):
                with self.subTest(english=english):
                    self.assertEqual(missing(*masked_answer(source, english)), [])

    def test_masked_text_is_not_looked_at(self) -> None:
        source = mask("`a_b = 30`은 두고 src/app/v2/main.py를 고쳐", "ko-en").text
        self.assertEqual(missing(source, "Leave ⟦0⟧ and fix ⟦1⟧"), [])
        self.assertEqual(missing("⟦0⟧에서 30을 찾아", "Find it in ⟦0⟧"), ["30"])

    def test_long_texts_take_no_time(self) -> None:
        for text in ("a_b " * 5000, "1" * 50000, "a." * 20000, "3 " * 20000, "a * " * 5000, "-" * 50000):
            with self.subTest(text=text[:10]):
                started = time.monotonic()
                self.assertEqual(missing(text + "한국어", text + "English"), [])
                self.assertLess(time.monotonic() - started, 2)


if __name__ == "__main__":
    unittest.main()
