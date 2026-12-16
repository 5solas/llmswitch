import re
import time
import unittest

from llmswitch.translate.common import Direction
from llmswitch.translate.hangul import hangul_share, is_hangul
from llmswitch.translate.mask import PLACEHOLDER, Masked, mask, split_chunks, strip_masked, unmask


class HangulShareTest(unittest.TestCase):
    def test_pure_korean(self) -> None:
        share, letters = hangul_share("버그를 고쳐 주세요")
        self.assertEqual(share, 1.0)
        self.assertEqual(letters, 8)

    def test_pure_english(self) -> None:
        self.assertEqual(hangul_share("fix the bug"), (0.0, 9))

    def test_mixed_korean_and_english(self) -> None:
        share, letters = hangul_share("README 고쳐")
        self.assertAlmostEqual(share, 2 / 8)
        self.assertEqual(letters, 8)

    def test_fenced_code_only(self) -> None:
        self.assertEqual(hangul_share("```py\nx=1\n```"), (0.0, 0))

    def test_excludes_url_and_path(self) -> None:
        share, letters = hangul_share("https://a.b/c 경로 /usr/lib 고쳐")
        self.assertEqual(share, 1.0)
        self.assertEqual(letters, 4)

    def test_empty_string(self) -> None:
        self.assertEqual(hangul_share(""), (0.0, 0))

    def test_is_hangul_ranges_and_non_hangul(self) -> None:
        for sample in ("가", "힣", "\u1100", "ㄱ", "\ua960", "\ud7b0"):
            self.assertTrue(is_hangul(sample), msg=f"expected Hangul for {sample!r}")
        for sample in ("a", "Z", "0", " ", "", "가나", "漢", "あ"):
            self.assertFalse(is_hangul(sample), msg=f"expected non-Hangul for {sample!r}")

    def test_en_ko_direction_excludes_markup_and_indented_code(self) -> None:
        text = "<think>internal english reasoning</think>\n\n    def foo():\n        return 1\n\n한글 답변"
        share, letters = hangul_share(text, direction="en-ko")
        self.assertEqual(share, 1.0)
        self.assertEqual(letters, 4)


class MaskTest(unittest.TestCase):
    def _assert_roundtrip(self, text: str, direction: Direction = "ko-en") -> Masked:
        masked = mask(text, direction)
        self.assertEqual(unmask(masked.text, masked), text)
        return masked

    def test_closed_backtick_fence(self) -> None:
        fence = "```py\nx = 1\n```"
        text = f"앞 문장\n{fence}\n뒤 문장"
        masked = self._assert_roundtrip(text)
        self.assertIn(fence, masked.spans)
        self.assertIn(PLACEHOLDER.format(0), masked.text)

    def test_unclosed_fence_to_end(self) -> None:
        fence = "```py\nx = 1\ny = 2"
        text = f"앞 문장\n{fence}"
        masked = self._assert_roundtrip(text)
        self.assertIn(fence, masked.spans)

    def test_tilde_fence(self) -> None:
        fence = "~~~sh\necho hi\n```\n~~~"
        text = f"설명\n{fence}\n끝"
        masked = self._assert_roundtrip(text)
        self.assertIn(fence, masked.spans)

    def test_fence_preserves_blank_lines(self) -> None:
        fence = "```py\na = 1\n\nb = 2\n```"
        text = f"코드:\n{fence}\n확인"
        masked = self._assert_roundtrip(text)
        self.assertIn(fence, masked.spans)

    def test_inline_code(self) -> None:
        text = "함수 `a b` 를 고쳐 줘"
        masked = self._assert_roundtrip(text)
        self.assertIn("`a b`", masked.spans)

    def test_url_and_paths(self) -> None:
        text = r"참고 https://example.com/a/b?x=1 경로 /a/b 그리고 ~/x 와 ./y 및 C:\a\b 확인"
        masked = self._assert_roundtrip(text)
        for target in ("https://example.com/a/b?x=1", "/a/b", "~/x", "./y", r"C:\a\b"):
            self.assertIn(target, masked.spans)

    def test_filename_with_extension_vs_sentence_period(self) -> None:
        text = "보고서.md 파일을 확인하고 보고서2.txt. 끝. 버전 3.14 와 user@example.com 은 제외"
        masked = self._assert_roundtrip(text)
        self.assertIn("보고서.md", masked.spans)
        self.assertIn("보고서2.txt", masked.spans)
        self.assertNotIn("끝.", masked.spans)
        self.assertNotIn("3.14", masked.spans)
        self.assertNotIn("example.com", masked.spans)
        self.assertIn("끝.", masked.text)

    def test_quotes_and_apostrophe_exception(self) -> None:
        text = "don't 바꾸지 말고 \"큰따옴표\" '작은따옴표' “둥근큰” ‘둥근작은’ 「낫표」 『겹낫표』 유지해"
        masked = self._assert_roundtrip(text)
        for quoted in ('"큰따옴표"', "'작은따옴표'", "“둥근큰”", "‘둥근작은’", "「낫표」", "『겹낫표』"):
            self.assertIn(quoted, masked.spans)
        self.assertIn("don't", masked.text)

    def test_multiple_apostrophes_not_masked(self) -> None:
        text = "don't touch it's fine"
        masked = self._assert_roundtrip(text)
        self.assertEqual(masked.spans, ())

    def test_canary_of_the_live_test(self) -> None:
        canary = "LLMSWITCH-TEST-0a1b2c"
        for text in ("안녕 %s 세계", "%s", "알려 주세요(%s)를요.", "%s은 무엇?"):
            with self.subTest(text=text):
                self.assertEqual(mask(text % canary, "ko-en"), Masked(text % "⟦0⟧", (canary,)))
        quoted = '"버튼 %s 이름"' % canary
        self.assertEqual(mask(quoted, "ko-en").spans, (quoted,))
        self.assertEqual(hangul_share("안녕 " + canary), (1.0, 2))

    def test_line_start_slash_command(self) -> None:
        text = "/llmm-spec 새 기능 설계해 줘"
        masked = self._assert_roundtrip(text)
        self.assertIn("/llmm-spec", masked.spans)

    def test_en_ko_only_indented_code(self) -> None:
        block = "    x = 1\n    y = 2"
        text = f"Intro:\n\n{block}\n\nOutro."
        masked_en_ko = self._assert_roundtrip(text, direction="en-ko")
        self.assertIn(block, masked_en_ko.spans)

        masked_ko_en = self._assert_roundtrip(text, direction="ko-en")
        self.assertNotIn(block, masked_ko_en.spans)
        self.assertEqual(masked_ko_en.spans, ())

    def test_en_ko_only_diff_hunk(self) -> None:
        diff_hunk = "@@ -1,3 +1,3 @@\n keep\n-old\n+new"
        text = f"Patch:\n{diff_hunk}\n\nDone."
        masked_en_ko = self._assert_roundtrip(text, direction="en-ko")
        self.assertIn(diff_hunk, masked_en_ko.spans)

        masked_ko_en = self._assert_roundtrip(text, direction="ko-en")
        self.assertNotIn(diff_hunk, masked_ko_en.spans)
        self.assertEqual(masked_ko_en.spans, ())

    def test_en_ko_only_log_and_error_lines(self) -> None:
        traceback_line = "Traceback (most recent call last):"
        error_line = "ERROR: connection refused"
        timestamp_line = "2026-12-06 12:34:56 INFO worker started"
        stack_line = "  at /app/main.py:42"
        text = f"Output:\n{traceback_line}\n{error_line}\n{timestamp_line}\n{stack_line}\nPlease check."
        masked_en_ko = self._assert_roundtrip(text, direction="en-ko")
        for target in (traceback_line, error_line, timestamp_line, stack_line):
            self.assertIn(target, masked_en_ko.spans)

        masked_ko_en = self._assert_roundtrip(text, direction="ko-en")
        for target in (traceback_line, error_line, timestamp_line, stack_line):
            self.assertNotIn(target, masked_ko_en.spans)

    def test_en_ko_only_model_markup(self) -> None:
        think = "<think>step 1\nstep 2</think>"
        tool_call = '<tool_call>{"name": "read"}</tool_call>'
        channel = "<|channel>thought\nhello<channel|>"
        text = f"{think}\n{tool_call}\n{channel}\nFinal answer."
        masked_en_ko = self._assert_roundtrip(text, direction="en-ko")
        for target in (think, tool_call, channel):
            self.assertIn(target, masked_en_ko.spans)

        masked_ko_en = self._assert_roundtrip(text, direction="ko-en")
        for target in (think, tool_call, channel):
            self.assertNotIn(target, masked_ko_en.spans)

    def test_ulw_not_masked(self) -> None:
        text = "ulw 로 해 줘"
        masked = self._assert_roundtrip(text)
        self.assertEqual(masked.spans, ())
        self.assertEqual(masked.text, text)

    def test_strip_masked_removes_targets(self) -> None:
        stripped = strip_masked("https://a.b/c 경로 /usr/lib 고쳐", "ko-en")
        self.assertNotIn("https://a.b/c", stripped)
        self.assertNotIn("/usr/lib", stripped)
        self.assertIn("경로", stripped)
        self.assertIn("고쳐", stripped)

    def test_unmask_detects_missing_and_duplicate(self) -> None:
        text = "앞 `first` 중간 `second` 뒤"
        masked = mask(text, "ko-en")
        self.assertEqual(len(masked.spans), 2)

        missing = masked.text.replace(PLACEHOLDER.format(1), "")
        self.assertIsNone(unmask(missing, masked))

        duplicate = masked.text.replace(PLACEHOLDER.format(1), PLACEHOLDER.format(0))
        self.assertIsNone(unmask(duplicate, masked))

        extra_duplicate = f"{masked.text} {PLACEHOLDER.format(0)}"
        self.assertIsNone(unmask(extra_duplicate, masked))

        hallucinated = f"{masked.text} {PLACEHOLDER.format(99)}"
        self.assertIsNone(unmask(hallucinated, masked))

    def test_unmask_single_pass_with_placeholder_inside_span(self) -> None:
        text = f"예시 `{PLACEHOLDER.format(1)}` 그리고 `second`"
        masked = self._assert_roundtrip(text)
        self.assertEqual(len(masked.spans), 2)

    def test_split_chunks_respects_placeholders(self) -> None:
        fence_with_blanks = "```py\n" + "\n\n".join(f"line_{index} = {index}" for index in range(40)) + "\n```"
        paragraphs = [f"문단 {index}: " + ("가나다라마바사아자차 " * 35) for index in range(15)]
        paragraphs.insert(6, fence_with_blanks)
        original = "\n\n".join(paragraphs)
        self.assertGreater(len(original), 5000)

        masked = mask(original, "ko-en")
        self.assertIn(fence_with_blanks, masked.spans)

        chunks = split_chunks(masked.text, chunk_chars=1000)
        self.assertGreater(len(chunks), 1)
        self.assertEqual("\n\n".join(chunks), masked.text)

        placeholder_pattern = re.compile(r"⟦(\d+)⟧")
        seen_indices: list[int] = []
        for chunk in chunks:
            # Verify no broken/partial placeholder brackets exist in any chunk.
            cleaned = placeholder_pattern.sub("", chunk)
            self.assertNotIn("⟦", cleaned)
            self.assertNotIn("⟧", cleaned)
            seen_indices.extend(int(match.group(1)) for match in placeholder_pattern.finditer(chunk))

        self.assertEqual(sorted(seen_indices), list(range(len(masked.spans))))
        self.assertEqual(unmask("\n\n".join(chunks), masked), original)

    def test_split_chunks_preserves_extra_newlines_and_oversized_segment(self) -> None:
        oversized = "a" * 1500
        masked_text = f"first\n\n\n{oversized}\n\nlast"
        chunks = split_chunks(masked_text, chunk_chars=1000)
        self.assertEqual("\n\n".join(chunks), masked_text)
        self.assertIn(f"\n{oversized}", chunks)

    def test_split_chunks_never_splits_inside_placeholder_brackets(self) -> None:
        masked_text = "alpha\n\n⟦keep\n\ntogether⟧\n\nomega"
        chunks = split_chunks(masked_text, chunk_chars=10)
        self.assertEqual(chunks, ["alpha", "⟦keep\n\ntogether⟧", "omega"])
        self.assertEqual("\n\n".join(chunks), masked_text)

    def test_long_tokens_without_whitespace_linear_time(self) -> None:
        uuid_chain = "-".join("01234567-89ab-cdef-0123-456789abcdef" for _ in range(3000))
        cases = (
            ("dots", "." * 100_000),
            ("alternating_a_dot", "a." * 50_000),
            ("uuid_chain", uuid_chain),
        )
        for label, payload in cases:
            with self.subTest(case=label):
                start = time.perf_counter()
                masked = mask(payload, "ko-en")
                self.assertEqual(unmask(masked.text, masked), payload)
                hangul_share(payload, "ko-en")
                elapsed = time.perf_counter() - start
                self.assertLess(elapsed, 2.0, msg=f"{label} took {elapsed:.3f}s")

    def test_literal_placeholders_roundtrip(self) -> None:
        for text in ("리터럴 ⟦0⟧ 과 `code`", "리터럴 ⟦0⟧ 문자 설명"):
            with self.subTest(text=text):
                masked = mask(text, "ko-en")
                self.assertEqual(unmask(masked.text, masked), text)
                self.assertIn("⟦0⟧", masked.spans)

    def test_korean_slash_prose_not_masked_as_path(self) -> None:
        text = "입력/출력/결과 확인"
        masked = self._assert_roundtrip(text)
        self.assertEqual(masked.spans, ())

    def test_indented_fence_under_list_item(self) -> None:
        en_fence = "    ```bash\n    pip install x\n    ```"
        en_text = f"1. Install:\n{en_fence}\n2. Run it"
        masked_en = self._assert_roundtrip(en_text, direction="en-ko")
        self.assertIn(en_fence, masked_en.spans)

        ko_fence = "    ```sh\n    make\n    ```"
        ko_text = f"10. 실행:\n{ko_fence}"
        masked_ko = self._assert_roundtrip(ko_text, direction="ko-en")
        self.assertIn(ko_fence, masked_ko.spans)

    def test_korean_urls_and_hangul_path_masked_whole(self) -> None:
        cases = (
            ("https://google.com/search?q=한글검색 결과", "https://google.com/search?q=한글검색"),
            ("https://ko.wikipedia.org/wiki/한글 문서", "https://ko.wikipedia.org/wiki/한글"),
            ("https://github.com/a/b를 봐", "https://github.com/a/b를"),
            ("~/설정에서 확인해 줘", "~/설정에서"),
        )
        for text, expected_span in cases:
            with self.subTest(text=text):
                masked = self._assert_roundtrip(text)
                self.assertIn(expected_span, masked.spans)

    def test_en_ko_prose_at_line_not_masked_as_stack_frame(self) -> None:
        prose_line = "at main.py:42 is where it fails"
        masked = self._assert_roundtrip(prose_line, direction="en-ko")
        self.assertNotIn(prose_line, masked.spans)
        self.assertIn("is where it fails", masked.text)

        python_frame = '  File "/app/main.py", line 42, in run'
        js_frame = "    at Object.<anonymous> (/app/index.js:10:5)"
        trace_text = f"Traceback (most recent call last):\n{python_frame}\n{js_frame}"
        masked_trace = self._assert_roundtrip(trace_text, direction="en-ko")
        self.assertIn(python_frame, masked_trace.spans)
        self.assertIn(js_frame, masked_trace.spans)


if __name__ == "__main__":
    unittest.main()
