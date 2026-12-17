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
    ("-1 대신 0을 반환해", "Return 0 instead of 1", ["1"]),
    ("-1 또는 0이야", "It is 1 or 0", ["1"]),
    ("-1 이면 실패야", "1 means failure", ["1"]),
    ("-5 보다 크면 멈춰", "Stop if it is greater than 5", ["5"]),
    ("-1인 경우 건너뛰어", "Skip it if it is 1", ["1"]),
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
    # a list of numbers
    ("443,8080 포트를 열어 줘", "Open port 443.", ["8080"]),
    ("400,401,403 에러는 재시도하지 마", "Do not retry 400 and 401 errors.", ["400,401,403"]),
    ("1,024개를 지워", "Delete 1 and 24 items", ["1,024"]),
    ("1,024개를 지워", "Delete 1, 024 items", ["1,024"]),
    ("1,024개를 지워", "Delete 1 item and 24 items", ["1,024"]),
    ("1,500원으로 바꿔", "Change it to 1 or 500 won", ["1,500"]),
    ("100,200번 이슈를 닫아 줘", "Close issue #100.", ["100,200"]),
    # a grouped number must not be found in a larger one, nor in an amount with a scale
    ("1,500만 원을 입금해", "Deposit 1,500,000 won.", ["1,500"]),
    ("1,200만 명이 썼어", "1,200,000 people used it.", ["1,200"]),
    ("1,500원으로 바꿔", "Change it to 1,500,000 won.", ["1,500"]),
    ("200,300개를 지워", "Delete 1,200,300 items", ["200,300"]),
    ("좌표 (100,200)로 이동", "Move to the coordinates (100, 300).", ["100,200"]),
    # names of options
    ("--max_tokens 옵션을 써", "Use the --max option", ["--max_tokens"]),
    ("--batch_size 32로 실행해", "Run it with a batch size of 32", ["--batch_size"]),
    ("--max_tokens 옵션을 4096으로 바꿔", "Change the --max_tokens option to 40960.", ["4096"]),
    # C++ with a version
    ("C++17로 빌드해 줘", "Build it with C++.", ["17"]),
    ("C++20 문법을 써", "Use C syntax", ["C++", "20"]),
    ("-std=c++17 플래그", "the -std=c++ flag", ["17"]),
    ("-std=c++17 플래그", "the -std=c++20 flag", ["17"]),
    # months
    ("1월 15일에 배포해", "Deploy it on February 15.", ["1"]),
    ("2025-01-15까지 끝내 줘", "Finish it by February 15, 2025.", ["01"]),
    ("2025년 1월 자료만 남겨", "Keep only the data from February 2025.", ["1"]),
    # a dash that is a bullet
    ("-DB 연결 확인\n-API 응답 수정", "- Check the connection\n- Fix the API response", ["DB"]),
    ("-login 페이지 수정", "- Modify the page", ["login"]),
    ("-DB 연결 확인", "Check the connection", ["DB"]),
    ("-3번 항목 삭제", "Delete the item", ["3"]),
    ("-테스트 추가\n-README.md 수정", "- Add tests\n- Modify the readme", ["README.md"]),
    ("-rf 옵션은 쓰지 마", "- Do not use the option", ["-rf"]),
    ("-rf 옵션은 쓰지 마", "- Do not use the -r option", ["-rf"]),
    ("-it 옵션은 빼 줘\n-테스트 실행", "- Leave out the option\n- Run the tests", ["-it"]),
    ("실패하면\n-1을 반환해", "- If it fails, return 1", ["1"]),
    ("-3번 항목 삭제", "- Delete the item", ["3"]),
    ("-3번 항목 삭제", "- Delete item 4", ["3"]),
    ("-v 옵션을 빼", "- Remove the option", ["-v"]),
    ("-v 옵션을 빼", "Remove the option v", ["-v"]),
    ("-rf 옵션을 빼", "Remove the option", ["-rf"]),
    ("-1을 반환해", "- Return 1", ["1"]),  # a number with a particle is a negative number, not a bullet
    ("--name 을 써", "- Use the name", ["--name"]),
    # a bullet whose word is followed directly by Korean text, or by a sign
    ("-API를 수정해 줘", "- Fix it", ["API"]),
    ("-README.md를 수정", "- Modify it", ["README.md"]),
    ("-Redis에 세션을 저장해", "- Store the session", ["Redis"]),
    ("-DB연결 확인", "- Check the connection", ["DB"]),
    ("-API: 응답 수정", "- Fix the response", ["API"]),
    ("-API(v2) 수정", "- Fix it", ["API", "v2"]),
    ("-C++ 코드 수정", "- Modify the code", ["C++"]),
    ("-C# 코드 수정", "- Modify the code", ["C#"]),
    ("-rf를 쓰지 마", "- Do not use it", ["-rf"]),
    ("-db 연결 확인", "- Check the connection", ["db"]),
    ("-pr 생성", "- Create it", ["pr"]),
    # a bullet whose number is followed by Korean text
    ("-404 에러 처리", "- Handle errors", ["404"]),
    ("-30초 타임아웃 추가", "- Add a 20-second timeout", ["30"]),
    ("-2024년 자료 삭제", "- Delete the 2023 data", ["2024"]),
    ("-3월 자료 삭제", "- Delete the April data", ["3"]),
    ("-5분마다 실행", "- Run it every 6 minutes", ["5"]),
    ("-100만 건 처리", "- Process 2 million records", ["100"]),
    ("-1차 배포", "- Deployment", ["1"]),
    # number bases
    ("16진수로 바꿔", "Convert it to decimal", ["16"]),
    ("2진수로 바꿔", "Convert it to hexadecimal", ["2"]),
    ("16진수로 바꿔", "Convert it", ["16"]),
    # other ways to say a number
    ("2번째 서버를 추가해", "Add a server.", ["2"]),
    ("3분의 2로 줄여", "Reduce it to one third.", ["2"]),
    ("2개 이상 골라", "Select one.", ["2"]),
    ("2개 골라", "Select more than one.", ["2"]),
    # names of products and code
    ("MacOS에서 실행해", "Run it on Windows", ["MacOS"]),
    ("userId를 쓰지 마", "Do not use userid", ["userId"]),
    ("userId를 쓰지 마", "Do not use user Id", ["userId"]),
    ("retry_count를 늘려", "Increase Retry Count", ["retry_count"]),
    ("retry_count를 늘려", "Increase retry-count", ["retry_count"]),
    ("MAX_RETRY를 늘려", "Increase Max-Retry", ["MAX_RETRY"]),
    ("VSCode를 열어", "Open the editor", ["VSCode"]),
    ("QRCode를 만들어", "Make a qr code.", ["QRCode"]),
    ("getUser2를 고쳐", "Fix get User 2", ["getUser2"]),
    ("userID2를 써", "Use the user ID 2", ["userID2"]),
    ("WIFI를 켜", "Turn on the network", ["WIFI"]),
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
    # a list of numbers
    ("443,8080 포트를 열어 줘", "Open ports 443,8080."),
    ("3000,8080 포트를 열어 줘", "Open ports 3000 and 8080."),
    ("500,1000,1500 중에 골라", "Choose from 500, 1000 and 1500."),
    ("80,443,8080 포트를 열어 줘", "Open ports 80, 443, and 8080."),
    ("400,401,403 에러는 재시도하지 마", "Do not retry 400, 401, and 403 errors."),
    ("좌표 (100,200)로 이동", "Move to the coordinates (100, 200)."),
    ("1,024개를 지워", "Delete 1,024 items"),
    ("100,200번 이슈를 닫아 줘", "Close issues #100 and #200."),
    ("100,200번 줄을 고쳐", "Fix line 100 and line 200."),
    ("400,404 에러는 무시해", "Ignore `400` and `404` errors."),
    ("500,502,503 에러", "HTTP 500/502/503 errors"),
    # names of options
    ("--max_tokens 옵션을 4096으로 바꿔", "Change the --max_tokens option to 4096."),
    ("--batch_size 32로 실행해", "Run it with --batch_size 32."),
    # C++ with a version
    ("C++17로 빌드해 줘", "Build it with C++17."),
    ("C++20 문법을 써", "Use C++20 syntax."),
    ("-std=c++17 플래그", "the -std=c++17 flag"),
    # months
    ("1월 15일에 배포해", "Deploy it on January 15."),
    ("2025-01-15까지 끝내 줘", "Finish it by January 15, 2025."),
    ("2025년 1월 자료만 남겨", "Keep only the data from January 2025."),
    # a dash that is a bullet
    ("-DB 연결 확인\n-API 응답 수정", "- Check the DB connection\n- Fix the API response"),
    ("-login 페이지 수정", "- Modify the login page"),
    ("-3번 항목 삭제", "- Delete item 3"),
    ("-DB 연결 확인\n-API 응답 수정", "-Check the DB connection\n-Fix the API response"),
    ("-DB 연결 확인", "Check the DB connection"),
    ("-login 페이지 수정", "Modify the login page"),
    ("-3번 항목 삭제", "Delete item 3"),
    ("-테스트 추가\n-README.md 수정", "- Add tests\n- Modify README.md"),
    ("-git push 하지 마", "- Do not git push"),
    ("-API, DB 수정", "- Fix the API and DB"),
    ("-user-service 수정", "- Fix user-service"),
    ("-10,000건 처리", "- Process 10,000 records"),
    ("-1.5배로 늘려", "- Increase it 1.5 times"),
    ("-v 옵션을 빼", "Remove the -v option"),
    ("--name 옵션을 써", "- Use the --name option"),
    ("-1을 반환해", "Return -1"),
    ("-1 대신 0을 반환해", "Return 0 instead of -1"),
    ("문장 속에 -1이 있어", "There is -1 in the sentence"),
    ("-API를 수정해 줘", "- Fix the API"),
    ("-README를 업데이트해 줘", "- Update the README"),
    ("-README.md를 수정", "- Modify README.md"),
    ("-Redis에 세션을 저장해", "- Store the session in Redis"),
    ("-JWT로 인증", "- Authenticate with JWT"),
    ("-DB연결 확인", "- Check the DB connection"),
    ("-API: 응답 수정", "- Fix the API response"),
    ("-API(v2) 수정", "- Fix the API (v2)"),
    ("-C++ 코드 수정", "- Modify the C++ code"),
    ("-C# 코드 수정", "- Modify the C# code"),
    ("-db 연결 확인", "- Check the database connection"),
    ("-email 발송 기능 추가", "- Add an e-mail sending feature"),
    ("-query 수정", "- Fix the queries"),
    ("-frontend 수정", "- Fix the front end"),
    ("-pr 생성", "- Create a pull request"),
    ("-404 에러 처리", "- Handle 404 errors"),
    ("-30초 타임아웃 추가", "- Add a 30-second timeout"),
    ("-2024년 자료 삭제", "- Delete the 2024 data"),
    ("-3월 자료 삭제", "- Delete the March data"),
    ("-5분마다 실행", "- Run it every 5 minutes"),
    ("-2시간 안에 끝내", "- Finish within 2 hours"),
    ("-3일 안에 끝내", "- Finish within 3 days"),
    ("-100만 건 처리", "- Process 1 million records"),
    ("-1차 배포", "- First deployment"),
    ("-rf를 쓰지 마", "Do not use -rf"),
    # number bases
    ("16진수로 바꿔", "Convert it to hexadecimal"),
    ("16진수로 바꿔", "Convert it to hex"),
    ("2진수로 바꿔", "Convert it to binary"),
    ("10진수로 바꿔", "Convert it to decimal"),
    ("8진수로 바꿔", "Convert it to octal"),
    # other ways to say a number
    ("2번째 서버를 추가해", "Add a second server."),
    ("3분의 2로 줄여", "Reduce it to two thirds."),
    ("3분의 2로 줄여", "Reduce it to two-thirds."),
    ("2개 이상 골라", "Select more than one."),
    # names of products and code
    ("MacOS에서 실행해", "Run it on macOS"),
    ("VSCode를 열어", "Open VS Code"),
    ("iPhone15에서 실행해", "Run it on an iPhone 15"),
    ("WIFI를 켜", "Turn on Wi-Fi"),
    ("QRCode를 만들어", "Make a QR code."),
    ("MacOS14에서 실행해", "Run it on macOS 14"),
    ("IPhone15에서 실행해", "Run it on an iPhone 15"),
    ("VScode를 열어", "Open VS Code"),
    ("GitHub를 써", "Use Github"),
    ("userId를 쓰지 마", "Do not use `userId`"),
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

    def test_missing_numbers_in_long_texts_take_no_time(self) -> None:
        for source, english in (
            ("100,200 " * 12500, "200 100 " * 12500),
            ("123,456 " * 12500, "x " + "123 " * 25000),
            ("-ab " * 25000, "- ab " * 25000),
            ("\n-ab 한" * 20000, "- x" * 20000),
            ("-ab" * 30000, "x"),
        ):
            with self.subTest(source=source[:10]):
                started = time.monotonic()
                missing(source + "한국어", english)
                self.assertLess(time.monotonic() - started, 2)

    def test_long_texts_take_no_time(self) -> None:
        for text in (
            "a_b " * 5000,
            "1" * 50000,
            "a." * 20000,
            "3 " * 20000,
            "a * " * 5000,
            "-" * 50000,
            "1," * 25000,
            "111," * 25000,
            "1,000" * 20000,
            "\n-" * 25000,
            "\n-a" * 25000,
            "-a " * 25000,
            "aA " * 30000,
            "WIFI " * 20000,
            "--a_ " * 20000,
            "C++ " * 25000,
            "111," * 25000,
            "16진수" * 10000,
        ):
            with self.subTest(text=text[:10]):
                started = time.monotonic()
                self.assertEqual(missing(text + "한국어", text + "English"), [])
                self.assertLess(time.monotonic() - started, 2)


if __name__ == "__main__":
    unittest.main()
