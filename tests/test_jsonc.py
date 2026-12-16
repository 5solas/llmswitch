"""Tests for llmswitch.install.jsonc."""

from __future__ import annotations

import unittest

from llmswitch.install import jsonc


class TestJsoncLoads(unittest.TestCase):
    def test_plain_json(self) -> None:
        data = jsonc.loads('{"a": 1, "b": [true, false, null, "hi"]}')
        self.assertEqual(data, {"a": 1, "b": [True, False, None, "hi"]})

    def test_line_and_block_comments(self) -> None:
        text = """\
// top comment
/***/
/**/
{
  // inline key comment
  "a": 1, // end of line comment
  /* block comment
     spanning lines */
  "b": /* mid-value */ 2
}
// trailing comment without newline"""
        self.assertEqual(jsonc.loads(text), {"a": 1, "b": 2})

    def test_comment_markers_inside_strings_are_data(self) -> None:
        text = """\
{
  "url": "https://example.com:8000/v1",
  "block": "/* not a comment */",
  "escaped": "quote \\" // still string \\\\ \\" /* nope */",
  "comma": "[1, 2,]"
}
"""
        self.assertEqual(
            jsonc.loads(text),
            {
                "url": "https://example.com:8000/v1",
                "block": "/* not a comment */",
                "escaped": 'quote " // still string \\ " /* nope */',
                "comma": "[1, 2,]",
            },
        )

    def test_nested_trailing_commas(self) -> None:
        text = """\
{
  "list": [
    1,
    2, // comment after trailing comma
  ],
  "nested": {
    "x": [true,],
    "y": {"z": 3,},
  },
}
"""
        self.assertEqual(
            jsonc.loads(text),
            {"list": [1, 2], "nested": {"x": [True], "y": {"z": 3}}},
        )

    def test_utf8_bom(self) -> None:
        text = '\ufeff// bom comment\n{"k": "한글",}\n'
        self.assertEqual(jsonc.loads(text), {"k": "한글"})

    def test_quotes_inside_comments_ignored(self) -> None:
        text = """\
// don't break on "unclosed quote
{
  /* also "unclosed" or "unclosed */
  "ok": true
}
"""
        self.assertEqual(jsonc.loads(text), {"ok": True})

    def test_invalid_inputs_raise_value_error(self) -> None:
        bad_cases = [
            "",
            "{",
            '{"a": 1,,}',
            "[,]",
            "{,}",
            "/*/",
            '{"a": /* unterminated',
            '{"a": "unterminated}',
            "not json",
        ]
        for case in bad_cases:
            with self.subTest(case=case):
                with self.assertRaises(ValueError):
                    jsonc.loads(case)


class TestJsoncDumps(unittest.TestCase):
    def test_dumps_with_header_lines_and_unicode(self) -> None:
        rendered = jsonc.dumps(
            {"greeting": "안녕", "n": 2},
            header_lines=["llmswitch-fingerprint: deadbeef", "managed by llmswitch"],
        )
        self.assertTrue(rendered.endswith("\n"))
        self.assertNotIn("\r", rendered)
        lines = rendered.splitlines()
        self.assertEqual(lines[0], "// llmswitch-fingerprint: deadbeef")
        self.assertEqual(lines[1], "// managed by llmswitch")
        self.assertIn('"greeting": "안녕"', rendered)
        self.assertEqual(jsonc.loads(rendered), {"greeting": "안녕", "n": 2})

    def test_dumps_without_header(self) -> None:
        rendered = jsonc.dumps({"a": 1})
        self.assertEqual(rendered, '{\n  "a": 1\n}\n')

    def test_extract_header_lines_round_trip(self) -> None:
        headers = ["llmswitch-fingerprint: 1234567890abcdef", "", "line two"]
        rendered = jsonc.dumps({"x": 1}, header_lines=headers)
        self.assertEqual(jsonc.extract_header_lines(rendered), headers)


if __name__ == "__main__":
    unittest.main()
