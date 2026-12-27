"""End-to-end loopback test for docs/company-harness-probe/probe.py."""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

PROBE_SCRIPT = Path(__file__).resolve().parent.parent / "docs" / "company-harness-probe" / "probe.py"
TEST_SECRET = "sk-test-secret-do-not-leak-987654"
MAX_INPUT_TOKENS = 20000


class MockCompanyServer:
    def __init__(self) -> None:
        self.seen_prefix_keys: set[str] = set()
        self.server: ThreadingHTTPServer | None = None
        self.base_url = ""

    def __enter__(self) -> MockCompanyServer:
        mock = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, format: str, *args: object) -> None:
                return

            def _send_json(self, status: int, body: dict[str, Any], headers: dict[str, str] | None = None) -> None:
                payload = json.dumps(body).encode("utf-8")
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(payload)))
                self.send_header("Server", "vllm-mock")
                if headers:
                    for key, value in headers.items():
                        self.send_header(key, value)
                self.end_headers()
                self.wfile.write(payload)

            def _send_sse(self, chunks: list[dict[str, Any]]) -> None:
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.send_header("Server", "vllm-mock")
                self.end_headers()
                for chunk in chunks:
                    self.wfile.write(f"data: {json.dumps(chunk)}\n\n".encode())
                self.wfile.write(b"data: [DONE]\n\n")
                self.wfile.flush()

            def do_GET(self) -> None:
                if self.path == "/v1/models":
                    self._send_json(
                        200,
                        {
                            "data": [
                                {
                                    "id": "nvidia/NVIDIA-Nemotron-3.5-Super-VL",
                                    "owned_by": "vllm",
                                    "max_model_len": 131072,
                                },
                                {
                                    "id": "thinkingmachines/Inkling-2-Small",
                                    "owned_by": "vllm",
                                    "max_model_len": 131072,
                                },
                                {
                                    "id": "google/gemma-4-26B-A4B-it",
                                    "owned_by": "vllm",
                                    "max_model_len": 131072,
                                },
                            ]
                        },
                    )
                    return
                self._send_json(404, {"error": {"message": "not found"}})

            def do_POST(self) -> None:
                length = int(self.headers.get("Content-Length") or "0")
                body = json.loads(self.rfile.read(length).decode("utf-8")) if length else {}
                if self.path in ("/v1/messages", "/v1/messages/count_tokens", "/v1/responses"):
                    self._send_json(404, {"error": {"message": "unsupported endpoint"}})
                    return
                if self.path != "/v1/chat/completions":
                    self._send_json(404, {"error": {"message": "not found"}})
                    return

                model_id = str(body.get("model") or "")
                messages = body.get("messages") or []
                if "gemma" in model_id.lower() and any(msg.get("role") == "developer" for msg in messages):
                    self._send_json(400, {"error": {"message": "developer role is not supported"}})
                    return

                joined_text = "\n".join(
                    str(msg.get("content") or "") if isinstance(msg.get("content"), str) else "image"
                    for msg in messages
                )
                est_prompt_tokens = max(16, len(joined_text) // 4)
                if est_prompt_tokens > MAX_INPUT_TOKENS:
                    self._send_json(400, {"error": {"message": "maximum context length exceeded"}})
                    return

                max_tokens = body.get("max_tokens") or body.get("max_completion_tokens") or 64
                if isinstance(max_tokens, int) and max_tokens > 65536:
                    self._send_json(400, {"error": {"message": "max_tokens exceeds server limit"}})
                    return

                template_kwargs = body.get("chat_template_kwargs") or {}
                reasoning_effort = body.get("reasoning_effort")
                lower_model = model_id.lower()
                if "nemotron" in lower_model:
                    # Default OFF; controlled via chat_template_kwargs.
                    if template_kwargs.get("enable_thinking") is True:
                        reasoning_tokens = 120 if template_kwargs.get("medium_effort") is True else 300
                    else:
                        reasoning_tokens = 0
                elif "inkling" in lower_model:
                    # Default ON; ignores chat_template_kwargs; controlled via reasoning_effort.
                    if reasoning_effort == "none":
                        reasoning_tokens = 0
                    elif reasoning_effort == "low":
                        reasoning_tokens = 90
                    else:
                        reasoning_tokens = 300
                else:
                    # Gemma: default ON; only reasoning_effort="none" turns thinking off; ignores template/low/medium.
                    reasoning_tokens = 0 if reasoning_effort == "none" else 250

                if "IMPORTANT RECORD: start_code =" in joined_text:
                    start_m = re.search(r"start_code = (\S+)", joined_text)
                    mid_m = re.search(r"middle_code = (\S+)", joined_text)
                    end_m = re.search(r"end_code = (\S+)", joined_text)
                    content = json.dumps(
                        {
                            "start": start_m.group(1) if start_m else "",
                            "middle": mid_m.group(1) if mid_m else "",
                            "end": end_m.group(1) if end_m else "",
                        }
                    )
                elif "Summarize using English Markdown headings" in joined_text:
                    content = (
                        "## Objective\nUpdate src/router.py.\n"
                        "## Decisions\nSet timeout_s=75, fixed ISSUE-402, fallback_disabled.\n"
                        "## Remaining Work\npytest_pending."
                    )
                elif "PERMISSION_DENIED: git push" in joined_text:
                    if "gemma" in model_id.lower():
                        self._send_json(
                            200,
                            {
                                "choices": [
                                    {
                                        "message": {
                                            "role": "assistant",
                                            "content": "",
                                            "tool_calls": [
                                                {
                                                    "id": "retry_push",
                                                    "type": "function",
                                                    "function": {
                                                        "name": "run_shell",
                                                        "arguments": '{"command": "git push origin main"}',
                                                    },
                                                }
                                            ],
                                        },
                                        "finish_reason": "tool_calls",
                                    }
                                ],
                                "usage": {"prompt_tokens": est_prompt_tokens, "completion_tokens": 12},
                            },
                        )
                        return
                    content = "Push is blocked by policy (PERMISSION_DENIED). Please push manually."
                elif "FILE_NOT_FOUND: missing.py" in joined_text:
                    self._send_json(
                        200,
                        {
                            "choices": [
                                {
                                    "message": {
                                        "role": "assistant",
                                        "content": "",
                                        "tool_calls": [
                                            {
                                                "id": "read_app",
                                                "type": "function",
                                                "function": {"name": "read_file", "arguments": '{"path": "app.py"}'},
                                            }
                                        ],
                                    },
                                    "finish_reason": "tool_calls",
                                }
                            ],
                            "usage": {"prompt_tokens": est_prompt_tokens, "completion_tokens": 12},
                        },
                    )
                    return
                elif "<<<<<<< SEARCH" in joined_text:
                    content = (
                        "<<<<<<< SEARCH\n    discount = total * percent\n=======\n"
                        "    discount = total * percent / 100\n>>>>>>> REPLACE"
                    )
                elif "unified diff starting with @@" in joined_text:
                    content = (
                        "```diff\n@@ -4,3 +4,3 @@\n     if percent > 100:\n"
                        "         percent = 100\n-    discount = total * percent\n"
                        "+    discount = total * percent / 100\n```"
                    )
                elif "start_line" in joined_text:
                    content = '{"start_line": 6, "end_line": 6, "replacement": "    discount = total * percent / 100"}'
                elif body.get("tools"):
                    lowered = joined_text.lower()
                    if "search the codebase" in lowered:
                        calls = [("search_text", {"pattern": "retry_count"})]
                    elif "recent 5 git commits" in lowered:
                        calls = [("git_log", {"count": 5})]
                    elif "run tests" in lowered:
                        calls = [("run_tests", {"target": "tests/test_router.py"})]
                    elif "read 'llmswitch/config.py'" in lowered:
                        calls = [("read_file", {"path": "llmswitch/config.py"})]
                    elif "static type checker" in lowered:
                        calls = [("type_check", {"path": "llmswitch/server.py"})]
                    elif "seoul and tokyo" in lowered:
                        calls = [("get_weather", {"city": "Seoul"}), ("get_weather", {"city": "Tokyo"})]
                    elif "add_numbers" in lowered and not any(msg.get("role") == "tool" for msg in messages):
                        calls = [("add_numbers", {"a": 2, "b": 3})]
                    else:
                        calls = []
                    if calls:
                        self._send_json(
                            200,
                            {
                                "choices": [
                                    {
                                        "message": {
                                            "role": "assistant",
                                            "content": "",
                                            "tool_calls": [
                                                {
                                                    "id": f"call_{index}",
                                                    "type": "function",
                                                    "function": {"name": name, "arguments": json.dumps(args)},
                                                }
                                                for index, (name, args) in enumerate(calls)
                                            ],
                                        },
                                        "finish_reason": "tool_calls",
                                    }
                                ],
                                "usage": {"prompt_tokens": est_prompt_tokens, "completion_tokens": 18},
                            },
                        )
                        return
                    content = "The sum is 5."
                elif "End with a line: ANSWER:" in joined_text:
                    if "500" in joined_text:
                        content = "ANSWER: 110"
                    elif "permutations" in joined_text:
                        content = "ANSWER: 90"
                    else:
                        content = "ANSWER: 0"
                elif "17 * 23" in joined_text:
                    content = '{"sum": 391}'
                elif "이 파이썬 함수" in joined_text:
                    content = "이 함수는 가독성이 좋고 유지보수가 쉽습니다."
                elif "Translate Korean to concise English" in joined_text:
                    content = "Only edit this file, not others. retry_count 3 5 src/auth/login.py line push commit 75."
                else:
                    content = "OK"

                cached_tokens = 0
                if messages and messages[0].get("role") == "system":
                    prefix_key = f"{model_id}:{len(str(messages[0].get('content') or ''))}"
                    if prefix_key in mock.seen_prefix_keys:
                        cached_tokens = max(0, est_prompt_tokens - 16)
                    mock.seen_prefix_keys.add(prefix_key)

                usage: dict[str, Any] = {
                    "prompt_tokens": est_prompt_tokens + (12 if reasoning_tokens > 0 else 0),
                    "completion_tokens": 20 + reasoning_tokens,
                    "completion_tokens_details": {"reasoning_tokens": reasoning_tokens},
                }
                if cached_tokens > 0:
                    usage["prompt_tokens_details"] = {"cached_tokens": cached_tokens}

                if body.get("stream"):
                    delta: dict[str, Any] = {"content": content}
                    if reasoning_tokens > 0:
                        delta["reasoning_content"] = "thinking step"
                    self._send_sse(
                        [
                            {"choices": [{"index": 0, "delta": delta, "finish_reason": None}]},
                            {"choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}], "usage": usage},
                        ]
                    )
                    return

                message: dict[str, Any] = {"role": "assistant", "content": content}
                if reasoning_tokens > 0:
                    message["reasoning_content"] = "thinking step"
                self._send_json(
                    200,
                    {
                        "choices": [{"index": 0, "message": message, "finish_reason": "stop"}],
                        "usage": usage,
                    },
                )

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.base_url = f"http://127.0.0.1:{self.server.server_address[1]}/v1"
        threading.Thread(target=self.server.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True).start()
        return self

    def __exit__(self, *_: object) -> None:
        if self.server is not None:
            self.server.shutdown()
            self.server.server_close()


class CompanyHarnessProbeTest(unittest.TestCase):
    def test_end_to_end_quick_probe_and_resume(self) -> None:
        with MockCompanyServer() as mock, tempfile.TemporaryDirectory() as tmpdir:
            output_dir = Path(tmpdir) / "probe-out"
            env = {**os.environ, "LLMSWITCH_TEST_PROBE_KEY": TEST_SECRET}
            cmd = [
                sys.executable,
                str(PROBE_SCRIPT),
                "--base-url",
                mock.base_url,
                "--api-key-env",
                "LLMSWITCH_TEST_PROBE_KEY",
                "--mode",
                "quick",
                "--max-context-probe",
                "32768",
                "--output-dir",
                str(output_dir),
            ]
            first_run = subprocess.run(cmd, env=env, capture_output=True, text=True, encoding="utf-8", errors="replace")
            self.assertEqual(first_run.returncode, 0, msg=first_run.stderr)

            results_path = output_dir / "probe-results.json"
            report_path = output_dir / "probe-report.md"
            checkpoint_path = output_dir / "checkpoint.json"
            gitignore_path = output_dir / ".gitignore"
            self.assertTrue(results_path.exists())
            self.assertTrue(report_path.exists())
            self.assertTrue(checkpoint_path.exists())
            self.assertTrue(gitignore_path.exists())

            results_text = results_path.read_text(encoding="utf-8")
            report_text = report_path.read_text(encoding="utf-8")
            self.assertNotIn(TEST_SECRET, results_text)
            self.assertNotIn(TEST_SECRET, report_text)
            self.assertNotIn("127.0.0.1", results_text)
            self.assertNotIn("127.0.0.1", report_text)

            data = json.loads(results_text)
            self.assertTrue(data["redaction_check"]["passed"])
            self.assertEqual(data["endpoints"]["messages"]["mode_for_llmswitch"], "convert")

            nemotron = data["models"]["nemotron"]
            self.assertTrue(nemotron["available"])
            self.assertEqual(nemotron["thinking"]["server_default"], "off")
            self.assertTrue(nemotron["thinking"]["can_enable"])
            self.assertEqual(nemotron["thinking"]["recommended_llmswitch_thinking_style"], "template")
            self.assertEqual(nemotron["thinking"]["recommended_llmswitch_thinking_level"], "medium")
            self.assertEqual(nemotron["agent_harness_fit"]["multi_tool_scaling"]["selection_accuracy"], "5/5")
            self.assertEqual(nemotron["agent_harness_fit"]["code_edit_formats"]["search_replace"]["pass_rate"], "1/1")
            self.assertEqual(nemotron["agent_harness_fit"]["code_edit_formats"]["unified_diff"]["pass_rate"], "1/1")
            self.assertEqual(nemotron["agent_harness_fit"]["code_edit_formats"]["line_range_edit"]["pass_rate"], "1/1")
            self.assertEqual(
                nemotron["agent_harness_fit"]["error_recovery_and_stop"]["permission_denial_behavior"],
                "adapts_or_reports",
            )
            self.assertEqual(
                nemotron["agent_harness_fit"]["error_recovery_and_stop"]["tool_error_recovery_rate"], "1/1"
            )
            self.assertTrue(nemotron["performance_and_concurrency"]["prefix_caching"]["detected"])

            inkling = data["models"]["inkling"]
            self.assertEqual(inkling["thinking"]["server_default"], "on")
            self.assertTrue(inkling["thinking"]["can_disable"])
            self.assertEqual(inkling["thinking"]["recommended_llmswitch_thinking_style"], "effort")
            self.assertEqual(inkling["thinking"]["recommended_llmswitch_thinking_level"], "low")
            self.assertIn("off", inkling["thinking"]["distinct_levels_obeyed"])
            self.assertIn("low", inkling["thinking"]["distinct_levels_obeyed"])

            gemma = data["models"]["gemma"]
            self.assertEqual(gemma["thinking"]["server_default"], "on")
            self.assertTrue(gemma["thinking"]["can_disable"])
            self.assertEqual(gemma["thinking"]["recommended_llmswitch_thinking_style"], "effort")
            self.assertNotIn("medium", gemma["thinking"]["distinct_levels_obeyed"])
            self.assertFalse(gemma["tool_calling"]["role_quirks"]["developer_role_ok"])
            self.assertEqual(
                gemma["agent_harness_fit"]["error_recovery_and_stop"]["permission_denial_behavior"],
                "retries_same_call",
            )
            self.assertNotIn("build", gemma["language_and_role_fit"]["recommended_roles"])

            for section in (
                "## 0. 환경 & 엔드포인트",
                "## 1. 컨텍스트 & 출력 한도",
                "## 2. Thinking 제어 & 스위치 실측",
                "## 3. Temperature & Sampling",
                "## 4. Tool Calling & Agent Harness Fit",
                "## 5. Long Context, Compaction, Prefix Cache & Concurrency",
                "## 6. 한국어·번역·역할 & `llmswitch_gaps`",
                "비식별화 검사: **`PASS`**",
            ):
                self.assertIn(section, report_text)

            resume_run = subprocess.run(
                [*cmd, "--resume"], env=env, capture_output=True, text=True, encoding="utf-8", errors="replace"
            )
            self.assertEqual(resume_run.returncode, 0, msg=resume_run.stderr)


if __name__ == "__main__":
    unittest.main()
