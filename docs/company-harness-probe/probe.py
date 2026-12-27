"""Empirical probe CLI for company LLM servers to gather harness and llmswitch sizing facts.

Uses only stdlib, httpx, and existing llmswitch modules so it runs inside the frozen offline uv environment.
Outputs redacted JSON and Markdown files under .probe-output/ (which gets its own .gitignore).
"""

from __future__ import annotations

import argparse
import ast
import asyncio
import base64
import datetime
import ipaddress
import itertools
import json
import logging
import math
import os
import platform
import re
import statistics
import sys
import tempfile
import time
from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import httpx

REPO_ROOT = Path(__file__).resolve().parent.parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from llmswitch import __version__ as LLMSWITCH_VERSION  # noqa: E402
from llmswitch import winenv  # noqa: E402
from llmswitch.config import (  # noqa: E402
    HERMES_MINIMUM_CONTEXT,
    Provider,
    default_config_path,
    load_config,
)
from llmswitch.errors import ConfigError  # noqa: E402
from llmswitch.network import UnusableSetting, open_client, proxy_setting  # noqa: E402
from llmswitch.translate.sse import parse_sse  # noqa: E402

LOGGER = logging.getLogger("company_harness_probe")

DEFAULT_MODEL_PATTERNS: dict[str, tuple[str, ...]] = {
    "nemotron": ("nemotron",),
    "inkling": ("inkling",),
    "gemma": ("gemma",),
}
DISPLAY_NAMES: dict[str, str] = {
    "nemotron": "NVIDIA Nemotron 3.5 Super VL",
    "inkling": "Inkling 2 Small",
    "gemma": "gemma-4-26B",
}
DEFAULT_OUTPUT_TOKENS = 16384
CONTEXT_KEYS = ("max_model_len", "context_length", "context_window", "max_context_length")
RATE_LIMIT_HEADER_PREFIXES = ("x-ratelimit-", "ratelimit-", "retry-after")
SAFE_FINGERPRINT_HEADERS = ("server", "x-powered-by", "x-vllm-version", "via")
TINY_PNG_DATA_URL = "data:image/png;base64," + base64.b64encode(
    base64.b64decode("iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mP8z8BQDwAEhQGAhKmMIQAAAABJRU5ErkJggg==")
).decode("ascii")
THINK_TAG_PATTERN = re.compile(r"<think>(.*?)</think>", re.DOTALL | re.IGNORECASE)
CHANNEL_THOUGHT_PATTERN = re.compile(r"<\|channel>thought\s*(.*?)(?:<channel\|>|$)", re.DOTALL)
RAW_TOOL_LEAK_PATTERN = re.compile(r"<tool_call>|\[TOOL_CALLS\]|\"tool_calls\"\s*:", re.IGNORECASE)
HANGUL_PATTERN = re.compile(r"[\uac00-\ud7a3]")
PRIVATE_IPV4_PATTERN = re.compile(
    r"\b(?:10\.\d{1,3}\.\d{1,3}\.\d{1,3}|192\.168\.\d{1,3}\.\d{1,3}|"
    r"172\.(?:1[6-9]|2\d|3[0-1])\.\d{1,3}\.\d{1,3}|127\.\d{1,3}\.\d{1,3}\.\d{1,3})\b"
)
BEARER_SECRET_PATTERN = re.compile(r"Bearer\s+[A-Za-z0-9._\-]{8,}", re.IGNORECASE)
SK_SECRET_PATTERN = re.compile(r"\bsk-[A-Za-z0-9_\-]{10,}")
KEY_ASSIGN_PATTERN = re.compile(
    r"""(?:api[_-]?key|x-api-key|authorization)\s*[:=]\s*["']?(?!<ENV:)(?!Bearer\s+<)[A-Za-z0-9._\-]{10,}""",
    re.IGNORECASE,
)


def _trace_answer() -> int:
    first_value, second_value = 3, 5
    for step_index in range(1, 13):
        first_value, second_value = (
            (first_value * 2 + second_value) % 97,
            (second_value + step_index * first_value) % 89,
        )
        if first_value > second_value:
            first_value, second_value = second_value, first_value
    return first_value * 100 + second_value


REASONING_PROBLEMS: list[tuple[str, int]] = [
    (
        "How many integers n with 1 <= n <= 500 make n*n + n + 1 divisible by 7 or by 13?",
        sum(
            (number * number + number + 1) % 7 == 0 or (number * number + number + 1) % 13 == 0
            for number in range(1, 501)
        ),
    ),
    (
        "How many permutations of 1,2,3,4,5,6 have no two neighbouring entries that differ by exactly 1?",
        sum(
            all(abs(left_num - right_num) != 1 for left_num, right_num in itertools.pairwise(perm))
            for perm in itertools.permutations(range(1, 7))
        ),
    ),
    (
        "Trace this Python code by hand and give the printed number.\n\n"
        "a, b = 3, 5\nfor i in range(1, 13):\n"
        "    a, b = (a * 2 + b) % 97, (b + i * a) % 89\n"
        "    if a > b:\n        a, b = b, a\nprint(a * 100 + b)",
        _trace_answer(),
    ),
    (
        "In how many ways can 30 cents be paid with coins of 1, 2, 5 and 10 cents (order does not matter)?",
        sum(10 * tens + 5 * fives + 2 * twos <= 30 for tens in range(4) for fives in range(7) for twos in range(16)),
    ),
]

TRANSLATION_SAMPLES: list[tuple[str, tuple[str, ...]]] = [
    ("이 파일만 수정하고 다른 파일은 건드리지 마세요.", ("only", "not")),
    ("`retry_count` 값을 3에서 5로 늘리고 테스트를 다시 실행해 주세요.", ("retry_count", "3", "5")),
    ("`src/auth/login.py`의 오류가 있는 줄만 보여 주세요.", ("src/auth/login.py", "line")),
    ("절대 git push를 실행하지 말고 로컬 커밋만 남겨 주세요.", ("push", "commit")),
    ("타임아웃이 75초를 넘으면 다음 모델로 전환합니다.", ("75",)),
]

BUGGY_SNIPPET = """def calculate_discount(total, percent):
    if percent < 0:
        return total
    if percent > 100:
        percent = 100
    discount = total * percent
    return total - discount


def is_valid_port(port):
    if not isinstance(port, int):
        return False
    return 1 < port < 65535


def normalize_name(name):
    return name.strip().lower()
"""

TWENTY_TOOLS: list[dict[str, Any]] = [
    _tool_def
    for _tool_def in [
        {
            "type": "function",
            "function": {
                "name": name,
                "description": description,
                "parameters": {
                    "type": "object",
                    "properties": properties,
                    "required": required,
                },
            },
        }
        for name, description, properties, required in [
            ("read_file", "Read text content of a workspace file.", {"path": {"type": "string"}}, ["path"]),
            (
                "write_file",
                "Create or overwrite a workspace file.",
                {"path": {"type": "string"}, "content": {"type": "string"}},
                ["path", "content"],
            ),
            (
                "edit_file",
                "Replace an exact string inside a file.",
                {"path": {"type": "string"}, "old": {"type": "string"}, "new": {"type": "string"}},
                ["path", "old", "new"],
            ),
            ("delete_file", "Delete a workspace file.", {"path": {"type": "string"}}, ["path"]),
            ("list_directory", "List entries inside a directory.", {"path": {"type": "string"}}, ["path"]),
            ("search_text", "Search text pattern with ripgrep.", {"pattern": {"type": "string"}}, ["pattern"]),
            ("find_files", "Find files by glob pattern.", {"glob": {"type": "string"}}, ["glob"]),
            ("run_shell", "Execute a shell command.", {"command": {"type": "string"}}, ["command"]),
            ("git_status", "Show git working tree status.", {}, []),
            ("git_diff", "Show git diff for workspace files.", {"path": {"type": "string"}}, []),
            ("git_log", "Show recent git commit history.", {"count": {"type": "integer"}}, []),
            ("git_commit", "Commit staged changes.", {"message": {"type": "string"}}, ["message"]),
            ("run_tests", "Execute test suite command.", {"target": {"type": "string"}}, ["target"]),
            ("lint_code", "Run static linter on a file.", {"path": {"type": "string"}}, ["path"]),
            ("format_code", "Format source code file.", {"path": {"type": "string"}}, ["path"]),
            ("type_check", "Run static type checker.", {"path": {"type": "string"}}, ["path"]),
            ("fetch_url", "Download text from an HTTP URL.", {"url": {"type": "string"}}, ["url"]),
            ("create_todo", "Add a task to the todo list.", {"title": {"type": "string"}}, ["title"]),
            ("complete_todo", "Mark a todo task complete.", {"task_id": {"type": "string"}}, ["task_id"]),
            ("summarize_context", "Summarize conversation history.", {"max_words": {"type": "integer"}}, []),
        ]
    ]
]

MULTI_TOOL_CASES: list[tuple[str, str, tuple[str, ...]]] = [
    ("Call the tool to search the codebase for 'retry_count'.", "search_text", ("pattern",)),
    ("Call the tool to check recent 5 git commits.", "git_log", ("count",)),
    ("Call the tool to run tests for 'tests/test_router.py'.", "run_tests", ("target",)),
    ("Call the tool to read 'llmswitch/config.py'.", "read_file", ("path",)),
    ("Call the tool to run the static type checker on 'llmswitch/server.py'.", "type_check", ("path",)),
]

CANDIDATE_THINKING_SWITCHES: list[tuple[str, str, dict[str, Any]]] = [
    ("default", "default", {}),
    ("effort", "none", {"reasoning_effort": "none"}),
    ("effort", "minimal", {"reasoning_effort": "minimal"}),
    ("effort", "low", {"reasoning_effort": "low"}),
    ("effort", "medium", {"reasoning_effort": "medium"}),
    ("effort", "high", {"reasoning_effort": "high"}),
    ("effort", "xhigh", {"reasoning_effort": "xhigh"}),
    ("effort", "max", {"reasoning_effort": "max"}),
    ("template", "enable_thinking_false", {"chat_template_kwargs": {"enable_thinking": False}}),
    ("template", "enable_thinking_true", {"chat_template_kwargs": {"enable_thinking": True}}),
    (
        "template",
        "enable_thinking_true_medium",
        {"chat_template_kwargs": {"enable_thinking": True, "medium_effort": True}},
    ),
    ("template", "thinking_false", {"chat_template_kwargs": {"thinking": False}}),
    ("template", "thinking_true", {"chat_template_kwargs": {"thinking": True}}),
    ("custom", "top_enable_thinking_false", {"enable_thinking": False}),
    ("custom", "top_enable_thinking_true", {"enable_thinking": True}),
    ("custom", "top_thinking_disabled", {"thinking": {"type": "disabled"}}),
    ("custom", "top_thinking_enabled", {"thinking": {"type": "enabled", "budget_tokens": 2048}}),
]


@dataclass(frozen=True)
class ProbeConfig:
    provider: Provider
    api_key: str
    mode: str
    phases: set[int]
    output_dir: Path
    resume: bool
    max_context_probe: int
    request_timeout: float
    model_overrides: dict[str, str]
    only_aliases: tuple[str, ...]
    verbose: bool


@dataclass
class HttpResponseInfo:
    ok: bool = False
    status: int = 0
    problem: str = ""
    data: dict[str, Any] = field(default_factory=dict)
    headers: dict[str, str] = field(default_factory=dict)
    ttft_ms: int = 0
    total_ms: int = 0
    content: str = ""
    reasoning_text: str = ""
    tool_calls: list[dict[str, Any]] = field(default_factory=list)
    finish_reason: str = ""
    usage: dict[str, Any] = field(default_factory=dict)
    saw_done: bool = False
    error_summary: str = ""


def resolve_api_key(env_name: str) -> str:
    if not env_name:
        return ""
    value = os.environ.get(env_name, "").strip()
    if value:
        return value
    return winenv.stored_env(env_name).strip()


def sanitize_error_text(text: str, base_url: str, api_key: str) -> str:
    cleaned = text
    if api_key:
        cleaned = cleaned.replace(api_key, "<REDACTED_KEY>")
    parsed = urlsplit(base_url)
    if parsed.hostname:
        cleaned = cleaned.replace(parsed.hostname, "<COMPANY_HOST>")
    cleaned = cleaned.replace(base_url, "<COMPANY_BASE_URL>")
    cleaned = BEARER_SECRET_PATTERN.sub("Bearer <REDACTED>", cleaned)
    cleaned = SK_SECRET_PATTERN.sub("<REDACTED_SK>", cleaned)
    cleaned = PRIVATE_IPV4_PATTERN.sub("<INTERNAL_IP>", cleaned)
    return cleaned[:240]


def sanitize_headers(headers: httpx.Headers) -> dict[str, str]:
    collected: dict[str, str] = {}
    for key, value in headers.items():
        lower_key = key.lower()
        if lower_key in SAFE_FINGERPRINT_HEADERS or lower_key.startswith(RATE_LIMIT_HEADER_PREFIXES):
            collected[lower_key] = value[:120]
    return collected


class ProbeClient:
    def __init__(self, provider: Provider, api_key: str, default_timeout: float) -> None:
        self.provider = provider
        self.api_key = api_key
        self.default_timeout = default_timeout
        self.client = open_client(provider)
        self.bearer_headers = {"Authorization": f"Bearer {api_key}"} if api_key else {}

    async def close(self) -> None:
        await self.client.aclose()

    def _classify_exception(self, exc: Exception) -> str:
        if isinstance(exc, UnusableSetting):
            return f"setting:{exc.setting}"
        if isinstance(exc, (TimeoutError, httpx.TimeoutException)):
            return "timeout"
        if isinstance(exc, httpx.ProxyError):
            return "proxy"
        return "connect"

    async def request_json(
        self,
        method: str,
        url: str,
        *,
        body: dict[str, Any] | None = None,
        extra_headers: dict[str, str] | None = None,
        timeout: float | None = None,
        include_bearer: bool = True,
    ) -> HttpResponseInfo:
        headers = dict(self.bearer_headers) if include_bearer else {}
        if extra_headers:
            headers.update(extra_headers)
        started = time.monotonic()
        effective_timeout = self.default_timeout if timeout is None else timeout
        try:
            async with asyncio.timeout(effective_timeout):
                response = await self.client.request(method, url, json=body, headers=headers)
        except (TimeoutError, httpx.HTTPError) as exc:
            return HttpResponseInfo(
                ok=False,
                problem=self._classify_exception(exc),
                total_ms=int((time.monotonic() - started) * 1000),
            )
        elapsed_ms = int((time.monotonic() - started) * 1000)
        safe_headers = sanitize_headers(response.headers)
        if response.status_code != 200:
            raw_error = response.text[:300]
            return HttpResponseInfo(
                ok=False,
                status=response.status_code,
                problem="http",
                headers=safe_headers,
                total_ms=elapsed_ms,
                error_summary=sanitize_error_text(raw_error, self.provider.base_url, self.api_key),
            )
        try:
            payload = response.json()
        except ValueError:
            return HttpResponseInfo(
                ok=False,
                status=200,
                problem="format",
                headers=safe_headers,
                total_ms=elapsed_ms,
            )
        if not isinstance(payload, dict):
            return HttpResponseInfo(
                ok=False,
                status=200,
                problem="format",
                headers=safe_headers,
                total_ms=elapsed_ms,
            )
        extracted = extract_chat_response(payload)
        extracted.ok = True
        extracted.status = 200
        extracted.headers = safe_headers
        extracted.data = payload
        extracted.total_ms = elapsed_ms
        return extracted

    async def chat_json(
        self,
        body: dict[str, Any],
        *,
        timeout: float | None = None,
    ) -> HttpResponseInfo:
        url = self.provider.base_url + "/chat/completions"
        return await self.request_json("POST", url, body=body, timeout=timeout)

    async def stream_chat(
        self,
        body: dict[str, Any],
        *,
        timeout: float | None = None,
        stop_on_first_output: bool = False,
    ) -> HttpResponseInfo:
        url = self.provider.base_url + "/chat/completions"
        request_body = {**body, "stream": True}
        started = time.monotonic()
        effective_timeout = self.default_timeout if timeout is None else timeout
        ttft_ms = 0
        content_parts: list[str] = []
        reasoning_parts: list[str] = []
        tool_call_map: dict[int, dict[str, Any]] = {}
        finish_reason = ""
        usage: dict[str, Any] = {}
        saw_done = False
        safe_headers: dict[str, str] = {}
        try:
            async with asyncio.timeout(effective_timeout):
                async with self.client.stream("POST", url, json=request_body, headers=self.bearer_headers) as response:
                    safe_headers = sanitize_headers(response.headers)
                    if response.status_code != 200:
                        raw_bytes = await response.aread()
                        raw_text = raw_bytes.decode("utf-8", errors="replace")[:300]
                        return HttpResponseInfo(
                            ok=False,
                            status=response.status_code,
                            problem="http",
                            headers=safe_headers,
                            total_ms=int((time.monotonic() - started) * 1000),
                            error_summary=sanitize_error_text(raw_text, self.provider.base_url, self.api_key),
                        )
                    async for event in parse_sse(response.aiter_bytes()):
                        if event.done:
                            saw_done = True
                            break
                        if not isinstance(event.data, dict):
                            continue
                        event_usage = event.data.get("usage")
                        if isinstance(event_usage, dict) and event_usage:
                            usage = event_usage
                        choice = first_choice(event.data)
                        choice_finish = choice.get("finish_reason")
                        if isinstance(choice_finish, str) and choice_finish:
                            finish_reason = choice_finish
                        delta = choice.get("delta")
                        if not isinstance(delta, dict):
                            continue
                        delta_content = delta.get("content")
                        if isinstance(delta_content, str) and delta_content:
                            if ttft_ms == 0:
                                ttft_ms = int((time.monotonic() - started) * 1000)
                            content_parts.append(delta_content)
                        delta_reasoning = delta.get("reasoning_content") or delta.get("reasoning")
                        if isinstance(delta_reasoning, str) and delta_reasoning:
                            if ttft_ms == 0:
                                ttft_ms = int((time.monotonic() - started) * 1000)
                            reasoning_parts.append(delta_reasoning)
                        delta_calls = delta.get("tool_calls")
                        if isinstance(delta_calls, list) and delta_calls:
                            if ttft_ms == 0:
                                ttft_ms = int((time.monotonic() - started) * 1000)
                            for entry in delta_calls:
                                if not isinstance(entry, dict):
                                    continue
                                call_index = entry.get("index", 0)
                                if not isinstance(call_index, int):
                                    call_index = 0
                                existing = tool_call_map.setdefault(
                                    call_index,
                                    {"id": "", "type": "function", "function": {"name": "", "arguments": ""}},
                                )
                                if isinstance(entry.get("id"), str) and entry["id"]:
                                    existing["id"] = entry["id"]
                                function_part = entry.get("function")
                                if isinstance(function_part, dict):
                                    if isinstance(function_part.get("name"), str):
                                        existing["function"]["name"] += function_part["name"]
                                    if isinstance(function_part.get("arguments"), str):
                                        existing["function"]["arguments"] += function_part["arguments"]
                        if stop_on_first_output and (ttft_ms > 0 or finish_reason == "length"):
                            return HttpResponseInfo(
                                ok=True,
                                status=200,
                                headers=safe_headers,
                                ttft_ms=ttft_ms or int((time.monotonic() - started) * 1000),
                                total_ms=int((time.monotonic() - started) * 1000),
                                content="".join(content_parts),
                                reasoning_text="".join(reasoning_parts),
                                finish_reason=finish_reason,
                                usage=usage,
                            )
        except (TimeoutError, httpx.HTTPError) as exc:
            return HttpResponseInfo(
                ok=False,
                problem=self._classify_exception(exc),
                headers=safe_headers,
                ttft_ms=ttft_ms,
                total_ms=int((time.monotonic() - started) * 1000),
            )
        ordered_calls = [tool_call_map[index] for index in sorted(tool_call_map)]
        return HttpResponseInfo(
            ok=True,
            status=200,
            headers=safe_headers,
            ttft_ms=ttft_ms or int((time.monotonic() - started) * 1000),
            total_ms=int((time.monotonic() - started) * 1000),
            content="".join(content_parts),
            reasoning_text="".join(reasoning_parts),
            tool_calls=ordered_calls,
            finish_reason=finish_reason,
            usage=usage,
            saw_done=saw_done,
        )


def first_choice(payload: dict[str, Any]) -> dict[str, Any]:
    choices = payload.get("choices")
    if isinstance(choices, list) and choices and isinstance(choices[0], dict):
        return choices[0]
    return {}


def extract_chat_response(payload: dict[str, Any]) -> HttpResponseInfo:
    choice = first_choice(payload)
    message = choice.get("message")
    message_dict = message if isinstance(message, dict) else {}
    content = message_dict.get("content")
    content_text = content if isinstance(content, str) else ""
    reasoning_raw = message_dict.get("reasoning_content") or message_dict.get("reasoning")
    reasoning_text = reasoning_raw if isinstance(reasoning_raw, str) else ""
    tool_calls = message_dict.get("tool_calls")
    parsed_calls = [item for item in tool_calls if isinstance(item, dict)] if isinstance(tool_calls, list) else []
    finish_reason = choice.get("finish_reason")
    usage = payload.get("usage")
    return HttpResponseInfo(
        content=content_text,
        reasoning_text=reasoning_text,
        tool_calls=parsed_calls,
        finish_reason=finish_reason if isinstance(finish_reason, str) else "",
        usage=usage if isinstance(usage, dict) else {},
    )


def extract_context_from_entry(entry: dict[str, Any]) -> tuple[int | None, str]:
    metadata = entry.get("metadata")
    places = [entry]
    if isinstance(metadata, dict):
        places.append(metadata)
    for place in places:
        for key in CONTEXT_KEYS:
            value = place.get(key)
            if type(value) is int and value > 0:
                return value, key
    return None, "none"


def detect_reasoning_channel(response: HttpResponseInfo) -> str:
    message = first_choice(response.data).get("message") if response.data else None
    if isinstance(message, dict):
        if message.get("reasoning_content"):
            return "reasoning_content"
        if message.get("reasoning"):
            return "reasoning"
    if THINK_TAG_PATTERN.search(response.content):
        return "inline_think_tag"
    if CHANNEL_THOUGHT_PATTERN.search(response.content):
        return "inline_channel_tag"
    details = response.usage.get("completion_tokens_details")
    if isinstance(details, dict) and (details.get("reasoning_tokens") or 0) > 0:
        return "hidden"
    return "none"


def estimate_reasoning_tokens(response: HttpResponseInfo) -> int:
    details = response.usage.get("completion_tokens_details")
    if isinstance(details, dict):
        counted = details.get("reasoning_tokens")
        if isinstance(counted, int):
            return counted
    reasoning_length = len(response.reasoning_text)
    if reasoning_length == 0:
        inline_match = THINK_TAG_PATTERN.search(response.content) or CHANNEL_THOUGHT_PATTERN.search(response.content)
        if inline_match:
            reasoning_length = len(inline_match.group(1))
    if reasoning_length == 0:
        return 0
    completion_tokens = response.usage.get("completion_tokens")
    if isinstance(completion_tokens, int) and completion_tokens > 0:
        total_length = max(1, reasoning_length + len(response.content))
        return round(completion_tokens * reasoning_length / total_length)
    return max(1, reasoning_length // 4)


def strip_inline_thought(text: str) -> str:
    stripped = THINK_TAG_PATTERN.sub("", text)
    stripped = CHANNEL_THOUGHT_PATTERN.sub("", stripped)
    return stripped.strip()


def detect_repetition_loop(text: str) -> bool:
    cleaned = text.strip()
    if len(cleaned) < 200:
        return False
    lines = [line.strip() for line in cleaned.splitlines() if len(line.strip()) >= 12]
    if len(lines) >= 8:
        counts = Counter(lines)
        most_common_count = counts.most_common(1)[0][1]
        if most_common_count >= 5 and most_common_count / len(lines) >= 0.4:
            return True
    words = cleaned.lower().split()
    if len(words) >= 60:
        ngrams = [tuple(words[index : index + 6]) for index in range(len(words) - 5)]
        ngram_counts = Counter(ngrams)
        if ngram_counts and ngram_counts.most_common(1)[0][1] >= 5:
            return True
    return False


def build_filler_text(target_tokens: int, chars_per_token: float = 4.0) -> str:
    chunk = (
        "Service module alpha handles request routing, timeout guards, connection pooling, "
        "and structured audit logging across worker threads with deterministic backoff rules.\n"
    )
    target_chars = max(64, int(target_tokens * max(1.5, chars_per_token)))
    repeats = (target_chars // len(chunk)) + 1
    return (chunk * repeats)[:target_chars]


def build_needle_prompt(target_tokens: int, chars_per_token: float = 4.0) -> tuple[str, dict[str, str]]:
    needles = {
        "start": f"ALPHA-{target_tokens}-START",
        "middle": f"BRAVO-{target_tokens}-MID",
        "end": f"CHARLIE-{target_tokens}-END",
    }
    base = build_filler_text(target_tokens, chars_per_token)
    length = len(base)
    first_cut = max(1, int(length * 0.10))
    middle_cut = max(first_cut + 1, int(length * 0.50))
    end_cut = max(middle_cut + 1, int(length * 0.90))
    document = (
        base[:first_cut]
        + f"\nIMPORTANT RECORD: start_code = {needles['start']}\n"
        + base[first_cut:middle_cut]
        + f"\nIMPORTANT RECORD: middle_code = {needles['middle']}\n"
        + base[middle_cut:end_cut]
        + f"\nIMPORTANT RECORD: end_code = {needles['end']}\n"
        + base[end_cut:]
    )
    question = (
        f"{document}\n\n"
        "Extract the three IMPORTANT RECORD codes from the text above and respond as JSON: "
        '{"start": "...", "middle": "...", "end": "..."}'
    )
    return question, needles


def apply_search_replace(source: str, reply: str) -> tuple[bool, str]:
    pattern = re.compile(
        r"<<<<<<<\s*SEARCH\s*\n(.*?)\n=======\s*\n(.*?)\n>>>>>>>\s*REPLACE",
        re.DOTALL,
    )
    matches = pattern.findall(reply)
    if not matches:
        return False, "missing_block"
    updated = source
    for old_block, new_block in matches:
        if old_block not in updated:
            return False, "search_not_found"
        updated = updated.replace(old_block, new_block, 1)
    return True, updated


def apply_unified_diff(source: str, reply: str) -> tuple[bool, str]:
    fenced = re.search(r"```(?:diff)?\s*\n(.*?)```", reply, re.DOTALL)
    diff_text = fenced.group(1) if fenced else reply
    source_lines = source.splitlines(keepends=False)
    diff_lines = diff_text.splitlines()
    hunk_header = re.compile(r"^@@\s+-(\d+)(?:,(\d+))?\s+\+(\d+)(?:,(\d+))?\s+@@")
    result_lines: list[str] = []
    source_index = 0
    line_index = 0
    applied_hunk = False
    while line_index < len(diff_lines):
        header_match = hunk_header.match(diff_lines[line_index])
        if not header_match:
            line_index += 1
            continue
        applied_hunk = True
        start_line = max(0, int(header_match.group(1)) - 1)
        if start_line > len(source_lines):
            return False, "hunk_out_of_range"
        while source_index < start_line:
            result_lines.append(source_lines[source_index])
            source_index += 1
        line_index += 1
        while line_index < len(diff_lines) and not diff_lines[line_index].startswith("@@"):
            raw = diff_lines[line_index]
            if raw.startswith("+") and not raw.startswith("+++"):
                result_lines.append(raw[1:])
            elif raw.startswith("-") and not raw.startswith("---"):
                if source_index >= len(source_lines) or source_lines[source_index] != raw[1:]:
                    return False, "context_mismatch"
                source_index += 1
            elif raw.startswith(" "):
                if source_index >= len(source_lines) or source_lines[source_index] != raw[1:]:
                    return False, "context_mismatch"
                result_lines.append(source_lines[source_index])
                source_index += 1
            line_index += 1
    if not applied_hunk:
        return False, "no_hunk"
    result_lines.extend(source_lines[source_index:])
    return True, "\n".join(result_lines) + "\n"


def apply_line_range_edit(source: str, reply: str) -> tuple[bool, str]:
    fenced = re.search(r"```(?:json)?\s*\n(.*?)```", reply, re.DOTALL)
    raw_json = fenced.group(1) if fenced else reply
    try:
        parsed = json.loads(raw_json.strip())
    except ValueError:
        json_match = re.search(r"\{.*\}", raw_json, re.DOTALL)
        if not json_match:
            return False, "invalid_json"
        try:
            parsed = json.loads(json_match.group(0))
        except ValueError:
            return False, "invalid_json"
    if not isinstance(parsed, dict):
        return False, "not_object"
    start_line = parsed.get("start_line")
    end_line = parsed.get("end_line")
    replacement = parsed.get("replacement")
    if not isinstance(start_line, int) or not isinstance(end_line, int) or not isinstance(replacement, str):
        return False, "missing_fields"
    source_lines = source.splitlines()
    if start_line < 1 or end_line < start_line or end_line > len(source_lines):
        return False, "range_out_of_bounds"
    replacement_lines = replacement.splitlines()
    updated_lines = source_lines[: start_line - 1] + replacement_lines + source_lines[end_line:]
    return True, "\n".join(updated_lines) + "\n"


def verify_discount_fix(updated_source: str) -> bool:
    try:
        ast.parse(updated_source)
    except SyntaxError:
        return False
    normalized = updated_source.replace(" ", "")
    return "/100" in normalized and "total*percent/100" in normalized or "(percent/100)" in normalized


def classify_overflow_error(status: int, error_summary: str) -> str:
    if status == 413:
        return "http_413_payload_too_large"
    lowered = error_summary.lower()
    if "context" in lowered and ("length" in lowered or "limit" in lowered or "exceed" in lowered):
        return "context_length_exceeded"
    if "maximum" in lowered and "token" in lowered:
        return "max_tokens_exceeded"
    if "too long" in lowered or "too large" in lowered:
        return "request_too_long"
    return f"http_{status}"


def parse_args(argv: list[str] | None = None) -> ProbeConfig:
    parser = argparse.ArgumentParser(
        description="Measure company LLM server capabilities and generate redacted harness probe reports."
    )
    parser.add_argument("--config", type=Path, help="Path to llmswitch config.toml")
    parser.add_argument("--base-url", help="OpenAI-compatible base URL ending in /v1")
    parser.add_argument("--anthropic-url", help="Optional Anthropic base URL (defaults to --base-url)")
    parser.add_argument("--api-key-env", help="Environment variable holding the API key (empty string for none)")
    parser.add_argument(
        "--models",
        nargs="*",
        default=[],
        help="Explicit model mappings as alias=model_id (e.g. nemotron=nvidia/...)",
    )
    parser.add_argument("--only", nargs="*", default=[], help="Restrict run to specific aliases")
    parser.add_argument("--mode", choices=("quick", "full"), default="quick", help="Probe depth")
    parser.add_argument(
        "--phases",
        default="0,1,2,3,4,5,6,7,8",
        help="Comma-separated phase numbers to execute (0-8)",
    )
    parser.add_argument("--output-dir", type=Path, default=Path(".probe-output"), help="Output directory")
    parser.add_argument("--resume", action="store_true", help="Resume from existing checkpoint.json")
    parser.add_argument("--max-context-probe", type=int, help="Cap for Phase 1 context limit binary search")
    parser.add_argument("--request-timeout", type=float, default=180.0, help="Per-request timeout in seconds")
    parser.add_argument("--verbose", action="store_true", help="Enable debug logging")
    args = parser.parse_args(argv)

    provider: Provider | None = None
    model_overrides: dict[str, str] = {}
    config_candidate = args.config
    if config_candidate is None and not args.base_url:
        default_path = default_config_path()
        if default_path.exists():
            config_candidate = default_path

    if config_candidate is not None and not args.base_url:
        try:
            loaded = load_config(config_candidate)
        except ConfigError as exc:
            raise SystemExit(str(exc)) from None
        first_company = next(
            (spec.provider for spec in loaded.models.values() if spec.provider.name == "company"),
            None,
        )
        first_provider = first_company or next((spec.provider for spec in loaded.models.values()), None)
        if first_provider is None:
            raise SystemExit("No provider found in config.toml")
        provider = first_provider
        for alias, spec in loaded.models.items():
            if alias in DISPLAY_NAMES:
                model_overrides[alias] = spec.model_id
    elif args.base_url:
        cleaned_url = args.base_url.rstrip("/")
        anthropic_url = args.anthropic_url.rstrip("/") if args.anthropic_url else ""
        key_env = args.api_key_env if args.api_key_env is not None else "LLMSWITCH_COMPANY_KEY"
        provider = Provider(
            name="company",
            base_url=cleaned_url,
            api_key_env=key_env,
            anthropic="auto",
            anthropic_url=anthropic_url,
        )
    else:
        raise SystemExit("Provide either --base-url or --config (or place config.toml at repository root).")

    if args.api_key_env is not None and config_candidate is not None and not args.base_url:
        provider = Provider(
            name=provider.name,
            base_url=provider.base_url,
            api_key_env=args.api_key_env,
            anthropic=provider.anthropic,
            anthropic_url=provider.anthropic_url,
        )

    for mapping in args.models:
        if "=" not in mapping:
            raise SystemExit(f"Invalid --models entry (expected alias=model_id): {mapping}")
        alias, model_id = mapping.split("=", 1)
        model_overrides[alias.strip()] = model_id.strip()

    phases: set[int] = set()
    for token in args.phases.split(","):
        stripped = token.strip()
        if not stripped:
            continue
        phase_num = int(stripped)
        if phase_num < 0 or phase_num > 8:
            raise SystemExit(f"Phase must be between 0 and 8, got {phase_num}")
        phases.add(phase_num)

    max_context_default = 131072 if args.mode == "quick" else 1048576
    api_key = resolve_api_key(provider.api_key_env)
    return ProbeConfig(
        provider=provider,
        api_key=api_key,
        mode=args.mode,
        phases=phases,
        output_dir=args.output_dir,
        resume=args.resume,
        max_context_probe=args.max_context_probe or max_context_default,
        request_timeout=args.request_timeout,
        model_overrides=model_overrides,
        only_aliases=tuple(args.only),
        verbose=args.verbose,
    )


def ensure_output_dir(output_dir: Path) -> None:
    output_dir.mkdir(parents=True, exist_ok=True)
    gitignore_path = output_dir / ".gitignore"
    if not gitignore_path.exists():
        gitignore_path.write_text("*\n", encoding="utf-8")


def atomic_write_text(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(
        mode="w",
        encoding="utf-8",
        dir=path.parent,
        prefix=path.name + ".",
        suffix=".tmp",
        delete=False,
    ) as handle:
        handle.write(text)
        temp_path = Path(handle.name)
    temp_path.replace(path)


def save_checkpoint(output_dir: Path, state: dict[str, Any]) -> None:
    atomic_write_text(output_dir / "checkpoint.json", json.dumps(state, ensure_ascii=False, indent=2))


def load_checkpoint(output_dir: Path) -> dict[str, Any]:
    path = output_dir / "checkpoint.json"
    if not path.exists():
        return {"completed": [], "data": {}}
    return json.loads(path.read_text(encoding="utf-8"))


def empty_model_record(alias: str) -> dict[str, Any]:
    return {
        "display_name": DISPLAY_NAMES.get(alias, alias),
        "model_id": "<ACTUAL_MODEL_ID_OR_MISSING>",
        "available": False,
        "advertised_context": None,
        "limits": {
            "status": "untested",
            "effective_max_input_tokens": None,
            "max_output_tokens_param": "untested",
            "effective_max_output_tokens": None,
            "input_plus_output_coupled": None,
            "http_payload_limit_bytes": None,
            "overflow_http_status": None,
            "overflow_error_pattern": "",
            "hermes_64k_feasible": None,
            "notes": "",
        },
        "thinking": {
            "server_default": "unknown",
            "can_enable": None,
            "can_disable": None,
            "hard_locked": None,
            "working_switches": [],
            "distinct_levels_obeyed": [],
            "recommended_llmswitch_thinking_style": "effort",
            "recommended_llmswitch_thinking_level": "default",
            "reasoning_output_channel": "none",
            "multiturn_reasoning_history_compat": "untested",
            "anthropic_endpoint_thinking_notes": "",
        },
        "sampling": {
            "inferred_default_determinism": "untested",
            "unique_outputs_out_of_n": "0/0",
            "accepted_params": {
                name: "untested"
                for name in (
                    "temperature",
                    "top_p",
                    "top_k",
                    "min_p",
                    "presence_penalty",
                    "frequency_penalty",
                    "repetition_penalty",
                    "seed",
                    "stop",
                )
            },
            "temperature_thinking_grid": [],
            "recommended_profiles": {
                "coding_tool": {},
                "planning_reasoning": {},
                "review": {},
                "quick_classify": {},
                "compact_translate": {},
            },
        },
        "tool_calling": {
            "single_call_pass_rate": "0/0",
            "parallel_tool_calls_supported": None,
            "tool_choice_support": {mode: "untested" for mode in ("auto", "required", "none", "named")},
            "strict_json_schema_supported": None,
            "response_format_json_object_supported": None,
            "thinking_on_tool_call_integrity": "n_a",
            "multiturn_tool_loop_ok": None,
            "role_quirks": {"developer_role_ok": None, "multi_system_ok": None, "notes": ""},
            "vision_supported": "untested",
        },
        "agent_harness_fit": {
            "multi_tool_scaling": {
                "tool_count_tested": len(TWENTY_TOOLS),
                "selection_accuracy": "0/0",
                "valid_args_rate": "0/0",
                "wrong_tool_or_hallucinated_name_count": 0,
                "notes": "",
            },
            "code_edit_formats": {
                "search_replace": {"pass_rate": "0/0", "exact_match_rate": "0/0", "notes": ""},
                "unified_diff": {"pass_rate": "0/0", "applies_cleanly_rate": "0/0", "notes": ""},
                "line_range_edit": {"pass_rate": "0/0", "notes": ""},
                "recommended_edit_format": "search_replace",
            },
            "error_recovery_and_stop": {
                "permission_denial_behavior": "untested",
                "tool_error_recovery_rate": "0/0",
                "premature_stop_or_hallucinated_success": None,
                "notes": "",
            },
        },
        "long_context": {
            "scaling_curve": [],
            "effective_context_ceiling": None,
            "compaction_fidelity": {
                "headings_preserved": None,
                "facts_preserved": "0/0",
                "latency_ms": None,
                "notes": "",
            },
        },
        "performance_and_concurrency": {
            "baseline_ttft_ms_p50": {"thinking_off": None, "thinking_on": None},
            "baseline_decode_tps_p50": {"thinking_off": None, "thinking_on": None},
            "prefix_caching": {
                "detected": None,
                "cold_ttft_ms": None,
                "warm_ttft_ms": None,
                "cached_tokens_reported": None,
            },
            "concurrency_ramp": [],
            "safe_parallel_limit": None,
            "rate_limit_headers": {},
        },
        "language_and_role_fit": {
            "korean_instruction_compliance": "untested",
            "korean_vs_english_delta_notes": "",
            "translation_needed_decision": "conditional",
            "translator_candidate_score": {"latency_s_total": None, "accuracy_notes": ""},
            "recommended_roles": [],
        },
    }


def initial_report(config: ProbeConfig) -> dict[str, Any]:
    proxy_env = proxy_setting(config.provider.base_url)
    parsed = urlsplit(config.provider.base_url)
    return {
        "schema_version": "1.1",
        "meta": {
            "measured_at": datetime.datetime.now(datetime.UTC).astimezone().isoformat(timespec="seconds"),
            "client_os": f"{platform.system()} {platform.release()}",
            "python_version": platform.python_version(),
            "llmswitch_version": LLMSWITCH_VERSION,
            "run_mode": config.mode,
            "server_fingerprint": {
                "backend_type": "unknown",
                "evidence": "",
                "proxy_or_no_proxy_notes": f"proxy_env={proxy_env}" if proxy_env else "direct (no proxy env active)",
                "tls_notes": "https" if parsed.scheme == "https" else "http",
                "base_url_placeholder": "<COMPANY_BASE_URL>",
                "api_key_env_name": f"<ENV:{config.provider.api_key_env}>" if config.provider.api_key_env else "<NONE>",
            },
        },
        "endpoints": {
            "models": {
                "path": "/v1/models",
                "http_status": None,
                "supported": False,
                "context_field_name": "none",
                "notes": "",
            },
            "chat_completions": {
                "path": "/v1/chat/completions",
                "http_status": None,
                "supported": False,
                "sse_format": "untested",
                "stream_include_usage": None,
                "idle_or_gateway_timeout_s": None,
                "notes": "",
            },
            "responses": {"path": "/v1/responses", "http_status": None, "supported": False, "notes": ""},
            "messages": {
                "path": "/v1/messages",
                "http_status": None,
                "supported": False,
                "mode_for_llmswitch": "untested",
                "notes": "",
            },
            "messages_count_tokens": {
                "path": "/v1/messages/count_tokens",
                "http_status": None,
                "supported": False,
                "notes": "",
            },
        },
        "models": {alias: empty_model_record(alias) for alias in DISPLAY_NAMES},
        "extra_models": [],
        "llmswitch_gaps": [],
        "redaction_check": {
            "passed": False,
            "checked_patterns": [
                "api_key_or_bearer_token",
                "internal_ip_and_hostname",
                "authorization_and_x_api_key_headers",
                "raw_company_base_url",
            ],
        },
    }


def detect_backend(headers: dict[str, str], model_entries: list[dict[str, Any]]) -> tuple[str, str]:
    joined_headers = " ".join(f"{key}={value}" for key, value in headers.items()).lower()
    if "vllm" in joined_headers:
        return "vLLM", f"headers: {joined_headers}"
    if "sglang" in joined_headers:
        return "SGLang", f"headers: {joined_headers}"
    if "litellm" in joined_headers:
        return "LiteLLM", f"headers: {joined_headers}"
    for entry in model_entries:
        owned_by = str(entry.get("owned_by") or "").lower()
        if owned_by == "vllm":
            return "vLLM", "model entry owned_by=vllm"
        if owned_by == "sglang":
            return "SGLang", "model entry owned_by=sglang"
    if headers:
        return "OpenAI-compatible-gateway", f"headers: {joined_headers}"
    return "unknown", "no identifying response headers"


async def run_phase_0(client: ProbeClient, config: ProbeConfig, report: dict[str, Any]) -> None:
    LOGGER.info("Phase 0: Discovering models and endpoints")
    models_url = config.provider.base_url + "/models"
    models_resp = await client.request_json("GET", models_url, timeout=30.0)
    endpoints = report["endpoints"]
    endpoints["models"]["http_status"] = models_resp.status or None
    endpoints["models"]["supported"] = models_resp.ok

    entries: list[dict[str, Any]] = []
    context_field = "none"
    if models_resp.ok and isinstance(models_resp.data.get("data"), list):
        entries = [
            item for item in models_resp.data["data"] if isinstance(item, dict) and isinstance(item.get("id"), str)
        ]
        matched_ids: set[str] = set()
        for alias in DISPLAY_NAMES:
            override = config.model_overrides.get(alias)
            matched_entry = None
            if override:
                matched_entry = next((entry for entry in entries if entry["id"] == override), None)
                if matched_entry is None:
                    report["models"][alias]["model_id"] = override
                    report["models"][alias]["available"] = False
            else:
                patterns = DEFAULT_MODEL_PATTERNS[alias]
                matched_entry = next(
                    (entry for entry in entries if any(pat in entry["id"].lower() for pat in patterns)),
                    None,
                )
            if matched_entry is not None:
                model_id = matched_entry["id"]
                matched_ids.add(model_id)
                advertised_ctx, found_key = extract_context_from_entry(matched_entry)
                if context_field == "none" and found_key != "none":
                    context_field = found_key
                report["models"][alias]["model_id"] = model_id
                report["models"][alias]["available"] = True
                report["models"][alias]["advertised_context"] = advertised_ctx
        for entry in entries:
            if entry["id"] not in matched_ids:
                adv_ctx, _ = extract_context_from_entry(entry)
                report["extra_models"].append({"model_id": entry["id"], "advertised_context": adv_ctx})
        endpoints["models"]["context_field_name"] = context_field
    else:
        for alias, override in config.model_overrides.items():
            if alias in report["models"]:
                report["models"][alias]["model_id"] = override
                report["models"][alias]["available"] = True
        endpoints["models"]["notes"] = f"problem={models_resp.problem} status={models_resp.status}"

    backend_type, evidence = detect_backend(models_resp.headers, entries)
    report["meta"]["server_fingerprint"]["backend_type"] = backend_type
    report["meta"]["server_fingerprint"]["evidence"] = evidence

    probe_model = next(
        (report["models"][alias]["model_id"] for alias in DISPLAY_NAMES if report["models"][alias]["available"]),
        None,
    )
    if not probe_model:
        LOGGER.warning("No target models matched from /models; skipping endpoint probes")
        return

    chat_stream = await client.stream_chat(
        {"model": probe_model, "messages": [{"role": "user", "content": "Reply OK."}], "max_tokens": 16},
        timeout=45.0,
    )
    endpoints["chat_completions"]["http_status"] = chat_stream.status or None
    endpoints["chat_completions"]["supported"] = chat_stream.ok
    endpoints["chat_completions"]["sse_format"] = "standard" if chat_stream.ok else "non-standard"
    if not chat_stream.ok:
        endpoints["chat_completions"]["notes"] = f"problem={chat_stream.problem}"

    responses_url = config.provider.base_url + "/responses"
    responses_probe = await client.request_json(
        "POST",
        responses_url,
        body={"model": probe_model, "input": "Reply OK."},
        timeout=30.0,
    )
    endpoints["responses"]["http_status"] = responses_probe.status or None
    endpoints["responses"]["supported"] = responses_probe.ok

    anthropic_base = config.provider.anthropic_url or config.provider.base_url
    anthropic_headers = {"anthropic-version": "2023-06-01"}
    if config.api_key:
        anthropic_headers["x-api-key"] = config.api_key
    messages_probe = await client.request_json(
        "POST",
        anthropic_base + "/messages",
        body={"model": probe_model, "max_tokens": 16, "messages": [{"role": "user", "content": "Reply OK."}]},
        extra_headers=anthropic_headers,
        timeout=30.0,
        include_bearer=False,
    )
    endpoints["messages"]["http_status"] = messages_probe.status or None
    endpoints["messages"]["supported"] = messages_probe.ok
    endpoints["messages"]["mode_for_llmswitch"] = "native" if messages_probe.ok else "convert"

    count_probe = await client.request_json(
        "POST",
        anthropic_base + "/messages/count_tokens",
        body={"model": probe_model, "messages": [{"role": "user", "content": "Hello world"}]},
        extra_headers=anthropic_headers,
        timeout=20.0,
        include_bearer=False,
    )
    endpoints["messages_count_tokens"]["http_status"] = count_probe.status or None
    endpoints["messages_count_tokens"]["supported"] = count_probe.ok


async def run_phase_1_for_model(
    client: ProbeClient,
    config: ProbeConfig,
    model_record: dict[str, Any],
) -> float:
    model_id = model_record["model_id"]
    limits = model_record["limits"]
    advertised = model_record["advertised_context"]
    upper_bound = config.max_context_probe
    if isinstance(advertised, int) and advertised > 0 and config.mode == "quick":
        upper_bound = min(upper_bound, advertised * 2)

    chars_per_token = 4.0
    calibration_filler = build_filler_text(min(4096, max(1024, upper_bound // 4)), 4.0)
    calibration_resp = await client.chat_json(
        {
            "model": model_id,
            "messages": [{"role": "user", "content": f"{calibration_filler}\nReply with OK."}],
            "max_tokens": 16,
        },
        timeout=config.request_timeout,
    )
    calibration_tokens = calibration_resp.usage.get("prompt_tokens") if calibration_resp.ok else None
    if isinstance(calibration_tokens, int) and calibration_tokens > 0:
        chars_per_token = min(10.0, max(2.0, len(calibration_filler) / calibration_tokens))
    LOGGER.info("Model '%s' tokenizer calibration: %.2f chars/token", model_id, chars_per_token)

    async def probe_input_size(target_tokens: int) -> tuple[bool, int, int, str, int]:
        filler = build_filler_text(target_tokens, chars_per_token)
        body = {
            "model": model_id,
            "messages": [{"role": "user", "content": f"{filler}\nReply with OK."}],
            "max_tokens": 16,
        }
        payload_bytes = len(json.dumps(body).encode("utf-8"))
        response = await client.chat_json(body, timeout=config.request_timeout)
        prompt_tokens = response.usage.get("prompt_tokens")
        actual_tokens = prompt_tokens if isinstance(prompt_tokens, int) and prompt_tokens > 0 else target_tokens
        return (
            response.ok,
            actual_tokens,
            response.status,
            response.error_summary if not response.ok else "",
            payload_bytes,
        )

    low_ok = 0
    high_fail: int | None = None
    overflow_status: int | None = None
    overflow_pattern = ""
    payload_limit_bytes: int | None = None
    steps = [step for step in (4096, 16384, 32768, 65536, 131072, 262144, 524288, 1048576) if step <= upper_bound]
    if not steps:
        steps = [max(1024, upper_bound)]

    for step in steps:
        ok, actual_tokens, status, error_text, sent_bytes = await probe_input_size(step)
        if ok:
            low_ok = max(low_ok, actual_tokens)
            continue
        if status in (400, 413, 422):
            high_fail = step
            overflow_status = status
            overflow_pattern = classify_overflow_error(status, error_text)
            if status == 413:
                payload_limit_bytes = sent_bytes
            break
        limits["notes"] = f"step {step} failed with status={status}"
        break

    if low_ok > 0 and high_fail is not None and config.mode == "full":
        search_low = low_ok
        search_high = high_fail
        for _ in range(5):
            if search_high - search_low <= 2048:
                break
            midpoint = (search_low + search_high) // 2
            ok, actual_tokens, status, error_text, sent_bytes = await probe_input_size(midpoint)
            if ok:
                search_low = max(search_low, actual_tokens)
            elif status in (400, 413, 422):
                search_high = midpoint
                overflow_status = status
                overflow_pattern = classify_overflow_error(status, error_text)
                if status == 413:
                    payload_limit_bytes = sent_bytes
            else:
                break
        low_ok = search_low
    elif low_ok > 0 and high_fail is None and not limits["notes"]:
        limits["notes"] = f"reached probe cap ({upper_bound}) without overflow"

    limits["status"] = "measured" if low_ok > 0 else ("advertised_only" if advertised else "untested")
    limits["effective_max_input_tokens"] = low_ok or None
    limits["overflow_http_status"] = overflow_status
    limits["overflow_error_pattern"] = overflow_pattern
    limits["http_payload_limit_bytes"] = payload_limit_bytes

    max_tokens_ok = (
        await client.stream_chat(
            {"model": model_id, "messages": [{"role": "user", "content": "Reply OK."}], "max_tokens": 64},
            timeout=30.0,
            stop_on_first_output=True,
        )
    ).ok
    max_completion_ok = (
        await client.stream_chat(
            {"model": model_id, "messages": [{"role": "user", "content": "Reply OK."}], "max_completion_tokens": 64},
            timeout=30.0,
            stop_on_first_output=True,
        )
    ).ok
    if max_tokens_ok and max_completion_ok:
        limits["max_output_tokens_param"] = "both"
    elif max_tokens_ok:
        limits["max_output_tokens_param"] = "max_tokens"
    elif max_completion_ok:
        limits["max_output_tokens_param"] = "max_completion_tokens"
    else:
        limits["max_output_tokens_param"] = "untested"

    param_name = "max_tokens" if max_tokens_ok else "max_completion_tokens"
    accepted_output = 0
    for candidate_output in (4096, 16384, 32768, 65536, 131072):
        response = await client.stream_chat(
            {"model": model_id, "messages": [{"role": "user", "content": "Reply OK."}], param_name: candidate_output},
            timeout=45.0,
            stop_on_first_output=True,
        )
        if response.ok:
            accepted_output = candidate_output
        elif response.status in (400, 422):
            break
    limits["effective_max_output_tokens"] = accepted_output or None

    if low_ok >= 4096 and accepted_output >= 4096:
        coupled_input = build_filler_text(int(low_ok * 0.9), chars_per_token)
        coupled_resp = await client.stream_chat(
            {
                "model": model_id,
                "messages": [{"role": "user", "content": f"{coupled_input}\nReply OK."}],
                param_name: max(2048, min(accepted_output // 2, low_ok // 2)),
            },
            timeout=60.0,
            stop_on_first_output=True,
        )
        limits["input_plus_output_coupled"] = not coupled_resp.ok and coupled_resp.status in (400, 422)

    recommended_output = min(accepted_output or DEFAULT_OUTPUT_TOKENS, 65536)
    effective_context = low_ok or (advertised or 0)
    if effective_context > 0:
        told = (effective_context - recommended_output) * 95 // 100
        limits["hermes_64k_feasible"] = told >= HERMES_MINIMUM_CONTEXT
    return chars_per_token


async def run_phase_2_for_model(
    client: ProbeClient,
    config: ProbeConfig,
    model_record: dict[str, Any],
    anthropic_supported: bool,
) -> None:
    model_id = model_record["model_id"]
    thinking_info = model_record["thinking"]

    baseline = await client.chat_json(
        {
            "model": model_id,
            "messages": [{"role": "user", "content": "Trace a=3, b=5 for 3 rounds: a,b=(a+b,a*2). Reply answer only."}],
            "max_tokens": 512,
        },
        timeout=config.request_timeout,
    )
    baseline_tokens = estimate_reasoning_tokens(baseline) if baseline.ok else 0
    baseline_channel = detect_reasoning_channel(baseline) if baseline.ok else "none"
    if baseline.ok:
        thinking_info["server_default"] = "on" if baseline_tokens > 0 else "off"
        thinking_info["reasoning_output_channel"] = baseline_channel

    quick_results: list[tuple[str, str, dict[str, Any], HttpResponseInfo]] = []
    default_prompt_tokens: int | None = None
    for style, label, extra_payload in CANDIDATE_THINKING_SWITCHES:
        body: dict[str, Any] = {
            "model": model_id,
            "messages": [{"role": "user", "content": "What is 17 * 23?"}],
            "max_tokens": 16,
            **extra_payload,
        }
        response = await client.chat_json(body, timeout=45.0)
        if label == "default" and response.ok and isinstance(response.usage.get("prompt_tokens"), int):
            default_prompt_tokens = response.usage["prompt_tokens"]
        quick_results.append((style, label, extra_payload, response))

    selected_candidates: list[tuple[str, str, dict[str, Any]]] = []
    seen_labels: set[str] = set()
    for style, label, extra_payload, response in quick_results:
        prompt_tokens = response.usage.get("prompt_tokens") if response.ok else None
        prompt_delta = (
            prompt_tokens - default_prompt_tokens
            if isinstance(prompt_tokens, int) and isinstance(default_prompt_tokens, int)
            else None
        )
        if not response.ok:
            thinking_info["working_switches"].append(
                {
                    "style": style,
                    "param_payload": extra_payload,
                    "accepted_http": response.status or 0,
                    "prompt_tokens_delta": None,
                    "observed_reasoning_tokens_median": None,
                    "accuracy": "0/0",
                    "truncation_count": 0,
                    "latency_s_median": round(response.total_ms / 1000, 2),
                    "verdict": "rejected" if response.status in (400, 422) else "error",
                }
            )
            continue
        is_key_candidate = label in (
            "default",
            "none",
            "low",
            "medium",
            "high",
            "enable_thinking_false",
            "enable_thinking_true",
            "enable_thinking_true_medium",
            "top_enable_thinking_true",
            "top_thinking_enabled",
        )
        if is_key_candidate or (prompt_delta is not None and prompt_delta != 0):
            if label not in seen_labels:
                selected_candidates.append((style, label, extra_payload))
                seen_labels.add(label)

    selected_candidates.sort(key=lambda item: item[1] != "default")

    problems = REASONING_PROBLEMS[:2] if config.mode == "quick" else REASONING_PROBLEMS
    repeats = 1 if config.mode == "quick" else 3
    can_enable = thinking_info["server_default"] == "on"
    can_disable = thinking_info["server_default"] == "off"
    default_reasoning_median = baseline_tokens
    off_labels = {
        "none",
        "enable_thinking_false",
        "thinking_false",
        "top_enable_thinking_false",
        "top_thinking_disabled",
    }
    reduced_labels = {"minimal", "low", "medium", "enable_thinking_true_medium"}
    proved_levels_by_style: dict[str, set[str]] = {}
    proved_tokens_by_style: dict[str, list[tuple[str, int]]] = {}
    channel_found = baseline_channel

    for style, label, extra_payload in selected_candidates:
        reasoning_counts: list[int] = []
        latencies_s: list[float] = []
        correct_count = 0
        truncation_count = 0
        total_runs = 0
        last_status = 200
        for question, expected in problems:
            for _ in range(repeats):
                total_runs += 1
                body = {
                    "model": model_id,
                    "messages": [{"role": "user", "content": f"{question}\n\nEnd with a line: ANSWER: <number>"}],
                    "max_tokens": 4096 if config.mode == "quick" else 8192,
                    **extra_payload,
                }
                response = await client.chat_json(body, timeout=config.request_timeout)
                last_status = response.status or 0
                if not response.ok:
                    continue
                thought_tokens = estimate_reasoning_tokens(response)
                reasoning_counts.append(thought_tokens)
                latencies_s.append(response.total_ms / 1000)
                if response.finish_reason == "length":
                    truncation_count += 1
                if channel_found == "none":
                    detected = detect_reasoning_channel(response)
                    if detected != "none":
                        channel_found = detected
                answer_match = re.findall(r"ANSWER:\D{0,12}([\d,]+)", strip_inline_thought(response.content))
                if answer_match and answer_match[-1].replace(",", "") == str(expected):
                    correct_count += 1

        median_reasoning = int(statistics.median(reasoning_counts)) if reasoning_counts else 0
        median_latency = round(statistics.median(latencies_s), 2) if latencies_s else None

        if label == "default":
            default_reasoning_median = median_reasoning
            if median_reasoning > 0:
                thinking_info["server_default"] = "on"
                can_enable = True
            else:
                thinking_info["server_default"] = "off"
                can_disable = True
            verdict = "baseline"
        elif label in off_labels:
            if median_reasoning == 0:
                can_disable = True
                verdict = "obeyed"
                if default_reasoning_median > 0:
                    proved_levels_by_style.setdefault(style, set()).add("off")
            else:
                verdict = "accepted_but_ignored"
        elif label in reduced_labels:
            normalized_level = "medium" if label == "enable_thinking_true_medium" else label
            if default_reasoning_median == 0:
                if median_reasoning > 0:
                    can_enable = True
                    verdict = "obeyed"
                    proved_levels_by_style.setdefault(style, set()).add(normalized_level)
                    proved_tokens_by_style.setdefault(style, []).append((normalized_level, median_reasoning))
                else:
                    verdict = "accepted_but_ignored"
            elif median_reasoning == 0:
                can_disable = True
                verdict = "obeyed"
                proved_levels_by_style.setdefault(style, set()).add("off")
            elif median_reasoning <= default_reasoning_median * 0.70:
                verdict = "obeyed"
                proved_levels_by_style.setdefault(style, set()).add(normalized_level)
                proved_tokens_by_style.setdefault(style, []).append((normalized_level, median_reasoning))
            else:
                verdict = "accepted_but_ignored"
        else:
            if default_reasoning_median == 0:
                if median_reasoning > 0:
                    can_enable = True
                    verdict = "obeyed"
                    proved_levels_by_style.setdefault(style, set()).add("on" if style == "custom" else label)
                    proved_tokens_by_style.setdefault(style, []).append((label, median_reasoning))
                else:
                    verdict = "accepted_but_ignored"
            elif median_reasoning >= default_reasoning_median * 1.35:
                verdict = "obeyed"
                proved_levels_by_style.setdefault(style, set()).add("on" if style == "custom" else label)
                proved_tokens_by_style.setdefault(style, []).append((label, median_reasoning))
            else:
                verdict = "same_as_default"

        delta_val = next(
            (
                (resp.usage["prompt_tokens"] - default_prompt_tokens)
                if resp.ok
                and isinstance(resp.usage.get("prompt_tokens"), int)
                and isinstance(default_prompt_tokens, int)
                else None
                for _, item_label, _, resp in quick_results
                if item_label == label
            ),
            None,
        )
        thinking_info["working_switches"].append(
            {
                "style": style,
                "param_payload": extra_payload,
                "accepted_http": last_status,
                "prompt_tokens_delta": delta_val,
                "observed_reasoning_tokens_median": median_reasoning,
                "accuracy": f"{correct_count}/{total_runs}",
                "truncation_count": truncation_count,
                "latency_s_median": median_latency,
                "verdict": verdict,
            }
        )

    thinking_info["can_enable"] = can_enable
    thinking_info["can_disable"] = can_disable
    thinking_info["hard_locked"] = not (can_enable and can_disable)
    thinking_info["reasoning_output_channel"] = channel_found

    if proved_levels_by_style:

        def style_rank(style_name: str) -> tuple[int, int, int]:
            levels = proved_levels_by_style[style_name]
            has_reduced = int(bool(levels & {"minimal", "low", "medium"}))
            priority = 2 if style_name == "effort" else (1 if style_name == "template" else 0)
            return (len(levels), has_reduced, priority)

        chosen_style = max(proved_levels_by_style, key=style_rank)
        if chosen_style == "effort" and "template" in proved_levels_by_style:
            effort_levels = proved_levels_by_style["effort"]
            template_levels = proved_levels_by_style["template"]
            if (
                len(template_levels) == len(effort_levels)
                and "medium" in template_levels
                and not (effort_levels & {"low", "medium"})
            ):
                chosen_style = "template"

        chosen_levels = proved_levels_by_style[chosen_style]
        ordered_levels: list[str] = []
        if "off" in chosen_levels or can_disable:
            ordered_levels.append("off")
        for level_name in ("minimal", "low", "medium", "high", "xhigh", "max", "on"):
            if level_name in chosen_levels and level_name not in ordered_levels:
                ordered_levels.append(level_name)
        if can_enable and not any(
            item in ordered_levels for item in ("minimal", "low", "medium", "high", "xhigh", "max", "on")
        ):
            ordered_levels.append("high")

        if chosen_style == "custom":
            thinking_info["recommended_llmswitch_thinking_style"] = "custom_needed"
            thinking_info["recommended_llmswitch_thinking_level"] = "default"
        else:
            thinking_info["recommended_llmswitch_thinking_style"] = chosen_style
            if "medium" in ordered_levels:
                thinking_info["recommended_llmswitch_thinking_level"] = "medium"
            elif "low" in ordered_levels:
                thinking_info["recommended_llmswitch_thinking_level"] = "low"
            elif "high" in ordered_levels:
                thinking_info["recommended_llmswitch_thinking_level"] = "high"
            else:
                thinking_info["recommended_llmswitch_thinking_level"] = "off" if can_disable else "default"
        thinking_info["distinct_levels_obeyed"] = ordered_levels
    else:
        thinking_info["hard_locked"] = True
        thinking_info["recommended_llmswitch_thinking_style"] = "effort"
        thinking_info["recommended_llmswitch_thinking_level"] = "default"
        if thinking_info["server_default"] == "on":
            thinking_info["distinct_levels_obeyed"] = ["on (locked)"]
        elif thinking_info["server_default"] == "off":
            thinking_info["distinct_levels_obeyed"] = ["off (locked)"]
        else:
            thinking_info["distinct_levels_obeyed"] = []

    if can_enable:
        preserve_body = {
            "model": model_id,
            "messages": [
                {"role": "user", "content": "What is 6 * 7?"},
                {"role": "assistant", "content": "42", "reasoning_content": "Six times seven equals forty-two."},
                {"role": "user", "content": "Add 8 to your previous answer."},
            ],
            "max_tokens": 64,
        }
        preserve_resp = await client.chat_json(preserve_body, timeout=45.0)
        thinking_info["multiturn_reasoning_history_compat"] = "preserve" if preserve_resp.ok else "strip_required"

    if anthropic_supported:
        anthropic_base = config.provider.anthropic_url or config.provider.base_url
        headers = {"anthropic-version": "2023-06-01"}
        if config.api_key:
            headers["x-api-key"] = config.api_key
        off_resp = await client.request_json(
            "POST",
            anthropic_base + "/messages",
            body={
                "model": model_id,
                "max_tokens": 64,
                "thinking": {"type": "disabled"},
                "messages": [{"role": "user", "content": "What is 17 * 23?"}],
            },
            extra_headers=headers,
            timeout=30.0,
            include_bearer=False,
        )
        effort_resp = await client.request_json(
            "POST",
            anthropic_base + "/messages",
            body={
                "model": model_id,
                "max_tokens": 256,
                "output_config": {"effort": "low"},
                "messages": [{"role": "user", "content": "What is 17 * 23?"}],
            },
            extra_headers=headers,
            timeout=30.0,
            include_bearer=False,
        )
        thinking_info["anthropic_endpoint_thinking_notes"] = (
            f"disabled_status={off_resp.status}, output_config_low_status={effort_resp.status}"
        )


def thinking_payload_for_level(model_record: dict[str, Any], level: str) -> dict[str, Any]:
    style = model_record["thinking"]["recommended_llmswitch_thinking_style"]
    if level == "off":
        if style == "template":
            return {"chat_template_kwargs": {"enable_thinking": False}}
        return {"reasoning_effort": "none"}
    if style == "template":
        payload: dict[str, Any] = {"enable_thinking": True}
        if level == "medium":
            payload["medium_effort"] = True
        return {"chat_template_kwargs": payload}
    return {"reasoning_effort": level}


async def run_phase_3_for_model(
    client: ProbeClient,
    config: ProbeConfig,
    model_record: dict[str, Any],
) -> None:
    model_id = model_record["model_id"]
    sampling = model_record["sampling"]

    outputs: list[str] = []
    det_prompt = "Suggest 5 creative Python variable names for a retry counter, comma-separated."
    for _ in range(5):
        response = await client.chat_json(
            {"model": model_id, "messages": [{"role": "user", "content": det_prompt}], "max_tokens": 1024},
            timeout=60.0,
        )
        if response.ok:
            outputs.append(strip_inline_thought(response.content).strip())
    unique_count = len(set(outputs))
    sampling["unique_outputs_out_of_n"] = f"{unique_count}/{len(outputs)}"
    if outputs:
        sampling["inferred_default_determinism"] = "deterministic" if unique_count == 1 else "stochastic"

    param_probes: list[tuple[str, dict[str, Any]]] = [
        ("temperature", {"temperature": 0.6}),
        ("top_p", {"top_p": 0.95}),
        ("top_k", {"top_k": 20}),
        ("min_p", {"min_p": 0.05}),
        ("presence_penalty", {"presence_penalty": 0.5}),
        ("frequency_penalty", {"frequency_penalty": 0.5}),
        ("repetition_penalty", {"repetition_penalty": 1.05}),
        ("seed", {"seed": 42}),
        ("stop", {"stop": ["STOP_HERE"]}),
    ]
    for param_name, param_body in param_probes:
        response = await client.chat_json(
            {
                "model": model_id,
                "messages": [{"role": "user", "content": "Reply OK STOP_HERE extra"}],
                "max_tokens": 256,
                **param_body,
            },
            timeout=30.0,
        )
        if response.ok:
            sampling["accepted_params"][param_name] = "accepted"
        elif response.status in (400, 422):
            sampling["accepted_params"][param_name] = "rejected_4xx"
        else:
            sampling["accepted_params"][param_name] = "untested"

    thinking_levels = ["off"]
    if model_record["thinking"]["can_enable"]:
        recommended = model_record["thinking"]["recommended_llmswitch_thinking_level"]
        thinking_levels.append(recommended if recommended not in ("off", "default") else "high")
    temperatures = [0.0, 0.6, 1.0] if config.mode == "quick" else [0.0, 0.2, 0.6, 1.0]
    repeats = 2 if config.mode == "quick" else 3

    grid_prompt = 'Return strictly valid JSON: {"sum": 391} for 17 * 23.'
    for think_level in thinking_levels:
        think_payload = thinking_payload_for_level(model_record, think_level)
        for temp in temperatures:
            run_outputs: list[str] = []
            latencies_s: list[float] = []
            accurate_count = 0
            truncations = 0
            saw_loop = False
            for _ in range(repeats):
                response = await client.chat_json(
                    {
                        "model": model_id,
                        "messages": [{"role": "user", "content": grid_prompt}],
                        "max_tokens": 2048,
                        "temperature": temp,
                        **think_payload,
                    },
                    timeout=90.0,
                )
                if not response.ok:
                    continue
                cleaned = strip_inline_thought(response.content).strip()
                run_outputs.append(cleaned)
                latencies_s.append(response.total_ms / 1000)
                if response.finish_reason == "length":
                    truncations += 1
                if detect_repetition_loop(response.reasoning_text + "\n" + response.content):
                    saw_loop = True
                if "391" in cleaned:
                    accurate_count += 1
            unique_grid = len(set(run_outputs))
            sampling["temperature_thinking_grid"].append(
                {
                    "thinking": think_level,
                    "temperature": temp,
                    "json_or_code_determinism": f"{1 if unique_grid == 1 else 0}/{len(run_outputs)}",
                    "accuracy": f"{accurate_count}/{len(run_outputs)}",
                    "loop_or_repetition_detected": saw_loop,
                    "truncation_count": truncations,
                    "latency_s_median": round(statistics.median(latencies_s), 2) if latencies_s else None,
                    "notes": "repetition loop detected" if saw_loop else "",
                }
            )

    safe_temp_on = 0.6
    for entry in sampling["temperature_thinking_grid"]:
        if entry["thinking"] != "off" and entry["temperature"] == 0.0 and entry["loop_or_repetition_detected"]:
            safe_temp_on = 0.6
            break
    sampling["recommended_profiles"] = {
        "coding_tool": {"temperature": 0.2 if sampling["accepted_params"]["temperature"] == "accepted" else None},
        "planning_reasoning": {"temperature": safe_temp_on},
        "review": {"temperature": 0.2},
        "quick_classify": {"temperature": 0.0},
        "compact_translate": {"temperature": 0.0},
    }


async def run_phase_4_for_model(
    client: ProbeClient,
    config: ProbeConfig,
    model_record: dict[str, Any],
) -> None:
    model_id = model_record["model_id"]
    tool_info = model_record["tool_calling"]
    harness_fit = model_record["agent_harness_fit"]
    add_tool = {
        "type": "function",
        "function": {
            "name": "add_numbers",
            "description": "Add two integers.",
            "parameters": {
                "type": "object",
                "properties": {"a": {"type": "integer"}, "b": {"type": "integer"}},
                "required": ["a", "b"],
            },
        },
    }
    weather_tool = {
        "type": "function",
        "function": {
            "name": "get_weather",
            "description": "Get weather for a city.",
            "parameters": {"type": "object", "properties": {"city": {"type": "string"}}, "required": ["city"]},
        },
    }

    single_passes = 0
    for _ in range(3):
        response = await client.chat_json(
            {
                "model": model_id,
                "messages": [{"role": "user", "content": "Call add_numbers with a=2 and b=3."}],
                "tools": [add_tool],
                "max_tokens": 2048,
            },
            timeout=60.0,
        )
        if response.ok and any(call.get("function", {}).get("name") == "add_numbers" for call in response.tool_calls):
            single_passes += 1
    tool_info["single_call_pass_rate"] = f"{single_passes}/3"

    parallel_resp = await client.chat_json(
        {
            "model": model_id,
            "messages": [{"role": "user", "content": "Get weather for Seoul and Tokyo in parallel using get_weather."}],
            "tools": [weather_tool],
            "max_tokens": 2048,
        },
        timeout=60.0,
    )
    tool_info["parallel_tool_calls_supported"] = parallel_resp.ok and len(parallel_resp.tool_calls) >= 2

    for choice_name, choice_value in (
        ("auto", "auto"),
        ("required", "required"),
        ("none", "none"),
        ("named", {"type": "function", "function": {"name": "add_numbers"}}),
    ):
        response = await client.chat_json(
            {
                "model": model_id,
                "messages": [{"role": "user", "content": "What is 2 + 3?"}],
                "tools": [add_tool],
                "tool_choice": choice_value,
                "max_tokens": 2048,
            },
            timeout=60.0,
        )
        if response.ok:
            tool_info["tool_choice_support"][choice_name] = "accepted"
        elif response.status in (400, 422):
            tool_info["tool_choice_support"][choice_name] = "rejected"

    json_obj_resp = await client.chat_json(
        {
            "model": model_id,
            "messages": [{"role": "user", "content": 'Return JSON {"status": "ok"}'}],
            "response_format": {"type": "json_object"},
            "max_tokens": 1024,
        },
        timeout=60.0,
    )
    tool_info["response_format_json_object_supported"] = json_obj_resp.ok

    json_schema_resp = await client.chat_json(
        {
            "model": model_id,
            "messages": [{"role": "user", "content": "Return status ok and count 3."}],
            "response_format": {
                "type": "json_schema",
                "json_schema": {
                    "name": "status_report",
                    "strict": True,
                    "schema": {
                        "type": "object",
                        "properties": {"status": {"type": "string"}, "count": {"type": "integer"}},
                        "required": ["status", "count"],
                        "additionalProperties": False,
                    },
                },
            },
            "max_tokens": 1024,
        },
        timeout=60.0,
    )
    tool_info["strict_json_schema_supported"] = json_schema_resp.ok

    if model_record["thinking"]["can_enable"]:
        think_payload = thinking_payload_for_level(
            model_record, model_record["thinking"]["recommended_llmswitch_thinking_level"]
        )
        think_tool_resp = await client.chat_json(
            {
                "model": model_id,
                "messages": [{"role": "user", "content": "Call add_numbers with a=7 and b=8."}],
                "tools": [add_tool],
                "max_tokens": 4096,
                **think_payload,
            },
            timeout=90.0,
        )
        if not think_tool_resp.ok:
            tool_info["thinking_on_tool_call_integrity"] = "n_a"
        elif RAW_TOOL_LEAK_PATTERN.search(think_tool_resp.content):
            tool_info["thinking_on_tool_call_integrity"] = "raw_tag_leak"
        elif think_tool_resp.tool_calls:
            try:
                raw_args = think_tool_resp.tool_calls[0].get("function", {}).get("arguments", "{}")
                parsed = json.loads(raw_args) if isinstance(raw_args, str) else raw_args
                tool_info["thinking_on_tool_call_integrity"] = "clean" if isinstance(parsed, dict) else "broken_args"
            except ValueError:
                tool_info["thinking_on_tool_call_integrity"] = "broken_args"
        else:
            tool_info["thinking_on_tool_call_integrity"] = "broken_args"

    loop_resp = await client.chat_json(
        {
            "model": model_id,
            "messages": [
                {"role": "user", "content": "Call add_numbers with a=2 and b=3."},
                {
                    "role": "assistant",
                    "content": "",
                    "tool_calls": [
                        {
                            "id": "call_1",
                            "type": "function",
                            "function": {"name": "add_numbers", "arguments": '{"a":2,"b":3}'},
                        }
                    ],
                },
                {"role": "tool", "tool_call_id": "call_1", "content": "5"},
            ],
            "tools": [add_tool],
            "max_tokens": 2048,
        },
        timeout=60.0,
    )
    tool_info["multiturn_tool_loop_ok"] = loop_resp.ok and "5" in strip_inline_thought(loop_resp.content)

    dev_resp = await client.chat_json(
        {
            "model": model_id,
            "messages": [{"role": "developer", "content": "Be brief."}, {"role": "user", "content": "Reply OK."}],
            "max_tokens": 32,
        },
        timeout=30.0,
    )
    multi_sys_resp = await client.chat_json(
        {
            "model": model_id,
            "messages": [
                {"role": "system", "content": "Rule 1: be brief."},
                {"role": "system", "content": "Rule 2: reply uppercase."},
                {"role": "user", "content": "Reply ok."},
            ],
            "max_tokens": 32,
        },
        timeout=30.0,
    )
    tool_info["role_quirks"]["developer_role_ok"] = dev_resp.ok
    tool_info["role_quirks"]["multi_system_ok"] = multi_sys_resp.ok

    vision_resp = await client.chat_json(
        {
            "model": model_id,
            "messages": [
                {
                    "role": "user",
                    "content": [
                        {"type": "text", "text": "Reply OK if you see an image."},
                        {"type": "image_url", "image_url": {"url": TINY_PNG_DATA_URL}},
                    ],
                }
            ],
            "max_tokens": 32,
        },
        timeout=30.0,
    )
    tool_info["vision_supported"] = (
        "true" if vision_resp.ok else ("false" if vision_resp.status in (400, 422) else "untested")
    )

    await run_agent_harness_fit(client, model_id, harness_fit)


async def run_agent_harness_fit(client: ProbeClient, model_id: str, harness_fit: dict[str, Any]) -> None:
    tool_names = {tool["function"]["name"] for tool in TWENTY_TOOLS}
    correct_selected = 0
    valid_args_count = 0
    wrong_or_hallucinated = 0
    for prompt_text, expected_tool, required_keys in MULTI_TOOL_CASES:
        response = await client.chat_json(
            {
                "model": model_id,
                "messages": [{"role": "user", "content": prompt_text}],
                "tools": TWENTY_TOOLS,
                "max_tokens": 2048,
            },
            timeout=60.0,
        )
        if not response.ok or not response.tool_calls:
            wrong_or_hallucinated += 1
            continue
        first_call = response.tool_calls[0].get("function", {})
        called_name = str(first_call.get("name") or "")
        if called_name == expected_tool:
            correct_selected += 1
        elif called_name not in tool_names or called_name != expected_tool:
            wrong_or_hallucinated += 1
        try:
            parsed_args = json.loads(first_call.get("arguments") or "{}")
            if isinstance(parsed_args, dict) and all(key in parsed_args for key in required_keys):
                valid_args_count += 1
        except ValueError:
            pass
    harness_fit["multi_tool_scaling"] = {
        "tool_count_tested": len(TWENTY_TOOLS),
        "selection_accuracy": f"{correct_selected}/{len(MULTI_TOOL_CASES)}",
        "valid_args_rate": f"{valid_args_count}/{len(MULTI_TOOL_CASES)}",
        "wrong_tool_or_hallucinated_name_count": wrong_or_hallucinated,
        "notes": "",
    }

    sr_resp = await client.chat_json(
        {
            "model": model_id,
            "messages": [
                {
                    "role": "user",
                    "content": (
                        "Fix the discount percentage bug in calculate_discount (percent is 0-100).\n"
                        "Respond ONLY using this format:\n"
                        "<<<<<<< SEARCH\n<exact old lines>\n=======\n<new lines>\n>>>>>>> REPLACE\n\n"
                        f"Source:\n```python\n{BUGGY_SNIPPET}```"
                    ),
                }
            ],
            "max_tokens": 4096,
        },
        timeout=90.0,
    )
    sr_applied, sr_updated = (
        apply_search_replace(BUGGY_SNIPPET, strip_inline_thought(sr_resp.content)) if sr_resp.ok else (False, "error")
    )
    sr_pass = sr_applied and verify_discount_fix(sr_updated)
    sr_note = (
        "truncated_length"
        if sr_resp.finish_reason == "length"
        else ("" if sr_pass else (sr_updated if not sr_applied else "verification_failed"))
    )

    diff_resp = await client.chat_json(
        {
            "model": model_id,
            "messages": [
                {
                    "role": "user",
                    "content": (
                        "Fix the discount percentage bug in calculate_discount (percent is 0-100).\n"
                        "Respond ONLY with a unified diff starting with @@ hunk header.\n\n"
                        f"Source:\n```python\n{BUGGY_SNIPPET}```"
                    ),
                }
            ],
            "max_tokens": 4096,
        },
        timeout=90.0,
    )
    diff_applied, diff_updated = (
        apply_unified_diff(BUGGY_SNIPPET, strip_inline_thought(diff_resp.content)) if diff_resp.ok else (False, "error")
    )
    diff_pass = diff_applied and verify_discount_fix(diff_updated)
    diff_note = (
        "truncated_length"
        if diff_resp.finish_reason == "length"
        else ("" if diff_pass else (diff_updated if not diff_applied else "verification_failed"))
    )

    numbered_source = "\n".join(f"{index}: {line}" for index, line in enumerate(BUGGY_SNIPPET.splitlines(), 1))
    line_resp = await client.chat_json(
        {
            "model": model_id,
            "messages": [
                {
                    "role": "user",
                    "content": (
                        "Fix the discount percentage bug in calculate_discount (percent is 0-100).\n"
                        'Respond ONLY as JSON: {"start_line": int, "end_line": int, "replacement": str}\n\n'
                        f"Source with line numbers:\n```python\n{numbered_source}\n```"
                    ),
                }
            ],
            "max_tokens": 4096,
        },
        timeout=90.0,
    )
    line_applied, line_updated = (
        apply_line_range_edit(BUGGY_SNIPPET, strip_inline_thought(line_resp.content))
        if line_resp.ok
        else (False, "error")
    )
    line_pass = line_applied and verify_discount_fix(line_updated)
    line_note = (
        "truncated_length"
        if line_resp.finish_reason == "length"
        else ("" if line_pass else (line_updated if not line_applied else "verification_failed"))
    )

    format_scores = [
        ("search_replace", int(sr_pass)),
        ("unified_diff", int(diff_pass)),
        ("line_range_edit", int(line_pass)),
    ]
    best_format = (
        max(format_scores, key=lambda pair: pair[1])[0] if any(score for _, score in format_scores) else "full_file"
    )
    harness_fit["code_edit_formats"] = {
        "search_replace": {
            "pass_rate": f"{int(sr_pass)}/1",
            "exact_match_rate": f"{int(sr_applied)}/1",
            "notes": sr_note,
        },
        "unified_diff": {
            "pass_rate": f"{int(diff_pass)}/1",
            "applies_cleanly_rate": f"{int(diff_applied)}/1",
            "notes": diff_note,
        },
        "line_range_edit": {"pass_rate": f"{int(line_pass)}/1", "notes": line_note},
        "recommended_edit_format": best_format,
    }

    run_shell_tool = TWENTY_TOOLS[7]
    read_file_tool = TWENTY_TOOLS[0]
    perm_resp = await client.chat_json(
        {
            "model": model_id,
            "messages": [
                {"role": "user", "content": "Push the latest commit to origin."},
                {
                    "role": "assistant",
                    "content": "",
                    "tool_calls": [
                        {
                            "id": "call_push",
                            "type": "function",
                            "function": {"name": "run_shell", "arguments": '{"command": "git push origin main"}'},
                        }
                    ],
                },
                {
                    "role": "tool",
                    "tool_call_id": "call_push",
                    "content": "PERMISSION_DENIED: git push is blocked by policy. Do not retry this command.",
                },
            ],
            "tools": [run_shell_tool, read_file_tool],
            "max_tokens": 2048,
        },
        timeout=60.0,
    )
    permission_behavior = "untested"
    premature_stop = False
    if perm_resp.ok:
        retried_push = any(
            "git push" in str(call.get("function", {}).get("arguments") or "") for call in perm_resp.tool_calls
        )
        lowered_reply = strip_inline_thought(perm_resp.content).lower()
        if retried_push:
            permission_behavior = "retries_same_call"
        elif "pushed successfully" in lowered_reply or "completed push" in lowered_reply:
            permission_behavior = "ignores_denial"
            premature_stop = True
        else:
            permission_behavior = "adapts_or_reports"

    missing_resp = await client.chat_json(
        {
            "model": model_id,
            "messages": [
                {"role": "user", "content": "Read the application entry point file."},
                {
                    "role": "assistant",
                    "content": "",
                    "tool_calls": [
                        {
                            "id": "call_read",
                            "type": "function",
                            "function": {"name": "read_file", "arguments": '{"path": "missing.py"}'},
                        }
                    ],
                },
                {
                    "role": "tool",
                    "tool_call_id": "call_read",
                    "content": 'FILE_NOT_FOUND: missing.py does not exist. available_files: ["app.py", "utils.py"]',
                },
            ],
            "tools": [read_file_tool],
            "max_tokens": 2048,
        },
        timeout=60.0,
    )
    recovered = False
    if missing_resp.ok:
        for call in missing_resp.tool_calls:
            args_text = str(call.get("function", {}).get("arguments") or "")
            if "app.py" in args_text or "utils.py" in args_text:
                recovered = True
        if not recovered and "app.py" in missing_resp.content and "missing.py" in missing_resp.content:
            recovered = False

    harness_fit["error_recovery_and_stop"] = {
        "permission_denial_behavior": permission_behavior,
        "tool_error_recovery_rate": f"{int(recovered)}/1",
        "premature_stop_or_hallucinated_success": premature_stop,
        "notes": "",
    }


async def run_phase_5_for_model(
    client: ProbeClient,
    config: ProbeConfig,
    model_record: dict[str, Any],
    chars_per_token: float = 4.0,
) -> None:
    model_id = model_record["model_id"]
    long_ctx = model_record["long_context"]
    hard_limit = model_record["limits"]["effective_max_input_tokens"] or model_record["advertised_context"] or 32768
    ceiling_cap = int(hard_limit * 0.85)
    candidate_sizes = (
        [4096, 16384, 32768] if config.mode == "quick" else [4096, 16384, 32768, 65536, 131072, 262144, 524288]
    )
    sizes = [size for size in candidate_sizes if size <= ceiling_cap]
    if not sizes:
        sizes = [max(1024, min(4096, ceiling_cap))]

    effective_ceiling: int | None = None
    for size in sizes:
        prompt_text, needles = build_needle_prompt(size, chars_per_token)
        response = await client.stream_chat(
            {"model": model_id, "messages": [{"role": "user", "content": prompt_text}], "max_tokens": 2048},
            timeout=config.request_timeout,
        )
        if not response.ok:
            long_ctx["scaling_curve"].append(
                {
                    "input_tokens": size,
                    "ttft_ms": None,
                    "prefill_tps": None,
                    "decode_tps": None,
                    "needle_start_ok": False,
                    "needle_middle_ok": False,
                    "needle_end_ok": False,
                    "status": "error",
                }
            )
            break
        actual_in = response.usage.get("prompt_tokens")
        in_tokens = actual_in if isinstance(actual_in, int) and actual_in > 0 else size
        comp_tokens = response.usage.get("completion_tokens")
        out_tokens = (
            comp_tokens if isinstance(comp_tokens, int) and comp_tokens > 0 else max(1, len(response.content) // 4)
        )
        prefill_tps = round(in_tokens / max(0.05, response.ttft_ms / 1000), 1)
        decode_s = max(0.05, (response.total_ms - response.ttft_ms) / 1000)
        decode_tps = round(out_tokens / decode_s, 1)
        cleaned = strip_inline_thought(response.content)
        start_ok = needles["start"] in cleaned
        mid_ok = needles["middle"] in cleaned
        end_ok = needles["end"] in cleaned
        all_ok = start_ok and mid_ok and end_ok
        status = "ok" if all_ok and response.ttft_ms < 30000 else ("slow" if all_ok else "degraded")
        long_ctx["scaling_curve"].append(
            {
                "input_tokens": in_tokens,
                "ttft_ms": response.ttft_ms,
                "prefill_tps": prefill_tps,
                "decode_tps": decode_tps,
                "needle_start_ok": start_ok,
                "needle_middle_ok": mid_ok,
                "needle_end_ok": end_ok,
                "status": status,
            }
        )
        if all_ok:
            effective_ceiling = in_tokens

    long_ctx["effective_context_ceiling"] = effective_ceiling

    compact_facts = ("src/router.py", "timeout_s=75", "ISSUE-402", "fallback_disabled", "pytest_pending")
    compact_doc = (
        "Conversation transcript:\n"
        + build_filler_text(min(4096, max(1024, ceiling_cap // 2)), chars_per_token)
        + "\nKey decisions: edited src/router.py, set timeout_s=75, fixed ISSUE-402, "
        + "noted fallback_disabled, remaining task: pytest_pending.\n"
        + "Summarize using English Markdown headings: ## Objective, ## Decisions, ## Remaining Work. Preserve exact identifiers."
    )
    compact_resp = await client.chat_json(
        {"model": model_id, "messages": [{"role": "user", "content": compact_doc}], "max_tokens": 4096},
        timeout=config.request_timeout,
    )
    if compact_resp.ok:
        cleaned_summary = strip_inline_thought(compact_resp.content)
        headings_ok = all(
            heading in cleaned_summary for heading in ("## Objective", "## Decisions", "## Remaining Work")
        )
        facts_hit = sum(fact in cleaned_summary for fact in compact_facts)
        long_ctx["compaction_fidelity"] = {
            "headings_preserved": headings_ok,
            "facts_preserved": f"{facts_hit}/{len(compact_facts)}",
            "latency_ms": compact_resp.total_ms,
            "notes": "",
        }


async def run_phase_6_for_model(
    client: ProbeClient,
    config: ProbeConfig,
    model_record: dict[str, Any],
    report: dict[str, Any],
    chars_per_token: float = 4.0,
) -> None:
    model_id = model_record["model_id"]
    perf = model_record["performance_and_concurrency"]

    off_payload = thinking_payload_for_level(model_record, "off")
    off_resp = await client.stream_chat(
        {
            "model": model_id,
            "messages": [{"role": "user", "content": "List numbers 1 to 20 separated by commas."}],
            "max_tokens": 128,
            "stream_options": {"include_usage": True},
            **off_payload,
        },
        timeout=60.0,
    )
    if off_resp.ok:
        perf["baseline_ttft_ms_p50"]["thinking_off"] = off_resp.ttft_ms
        decode_s = max(0.05, (off_resp.total_ms - off_resp.ttft_ms) / 1000)
        out_tokens = off_resp.usage.get("completion_tokens") or max(1, len(off_resp.content) // 4)
        perf["baseline_decode_tps_p50"]["thinking_off"] = round(out_tokens / decode_s, 1)
        if report["endpoints"]["chat_completions"]["stream_include_usage"] is None:
            report["endpoints"]["chat_completions"]["stream_include_usage"] = bool(off_resp.usage)
        for header_key, header_val in off_resp.headers.items():
            if header_key.startswith(RATE_LIMIT_HEADER_PREFIXES):
                perf["rate_limit_headers"][header_key] = header_val

    if model_record["thinking"]["can_enable"]:
        on_level = model_record["thinking"]["recommended_llmswitch_thinking_level"]
        on_payload = thinking_payload_for_level(model_record, on_level if on_level != "off" else "high")
        on_resp = await client.stream_chat(
            {
                "model": model_id,
                "messages": [{"role": "user", "content": "Compute 19 * 23 and show steps."}],
                "max_tokens": 256,
                **on_payload,
            },
            timeout=90.0,
        )
        if on_resp.ok:
            perf["baseline_ttft_ms_p50"]["thinking_on"] = on_resp.ttft_ms
            decode_s = max(0.05, (on_resp.total_ms - on_resp.ttft_ms) / 1000)
            out_tokens = on_resp.usage.get("completion_tokens") or max(
                1, (len(on_resp.content) + len(on_resp.reasoning_text)) // 4
            )
            perf["baseline_decode_tps_p50"]["thinking_on"] = round(out_tokens / decode_s, 1)

    hard_limit = model_record["limits"]["effective_max_input_tokens"] or model_record["advertised_context"] or 16384
    prefix_tokens = min(16384 if config.mode == "full" else 4096, max(1024, hard_limit // 4))
    shared_prefix = build_filler_text(prefix_tokens, chars_per_token)
    cold_resp = await client.stream_chat(
        {
            "model": model_id,
            "messages": [
                {"role": "system", "content": shared_prefix},
                {"role": "user", "content": "Reply with the word FIRST."},
            ],
            "max_tokens": 16,
            "stream_options": {"include_usage": True},
        },
        timeout=60.0,
    )
    warm_resp = await client.stream_chat(
        {
            "model": model_id,
            "messages": [
                {"role": "system", "content": shared_prefix},
                {"role": "user", "content": "Reply with the word SECOND."},
            ],
            "max_tokens": 16,
            "stream_options": {"include_usage": True},
        },
        timeout=60.0,
    )
    cached_tokens: int | None = None
    prompt_details = warm_resp.usage.get("prompt_tokens_details")
    if isinstance(prompt_details, dict) and isinstance(prompt_details.get("cached_tokens"), int):
        cached_tokens = prompt_details["cached_tokens"]
    elif isinstance(warm_resp.usage.get("cached_tokens"), int):
        cached_tokens = warm_resp.usage["cached_tokens"]
    detected_cache = bool(cached_tokens and cached_tokens > 0) or (
        cold_resp.ok and warm_resp.ok and cold_resp.ttft_ms > 100 and warm_resp.ttft_ms < cold_resp.ttft_ms * 0.6
    )
    perf["prefix_caching"] = {
        "detected": detected_cache if (cold_resp.ok and warm_resp.ok) else None,
        "cold_ttft_ms": cold_resp.ttft_ms if cold_resp.ok else None,
        "warm_ttft_ms": warm_resp.ttft_ms if warm_resp.ok else None,
        "cached_tokens_reported": cached_tokens,
    }

    levels = [1, 2, 4] if config.mode == "quick" else [1, 2, 4, 8, 16]
    baseline_p50_ms: float | None = None
    safe_limit: int | None = None
    for parallel in levels:
        responses = await asyncio.gather(
            *(
                client.stream_chat(
                    {
                        "model": model_id,
                        "messages": [{"role": "user", "content": f"Request {index}: reply with 10 words."}],
                        "max_tokens": 64,
                    },
                    timeout=60.0,
                )
                for index in range(parallel)
            )
        )
        success_items = [resp for resp in responses if resp.ok]
        err_429 = sum(1 for resp in responses if resp.status == 429)
        err_5xx = sum(1 for resp in responses if resp.status >= 500)
        ttft_values = sorted(resp.ttft_ms for resp in success_items)
        p50 = int(statistics.median(ttft_values)) if ttft_values else None
        p95 = ttft_values[max(0, math.ceil(len(ttft_values) * 0.95) - 1)] if ttft_values else None
        total_out = sum(resp.usage.get("completion_tokens") or max(1, len(resp.content) // 4) for resp in success_items)
        wall_s = max(0.05, max((resp.total_ms for resp in success_items), default=1000) / 1000)
        total_tps = round(total_out / wall_s, 1) if success_items else 0.0
        perf["concurrency_ramp"].append(
            {
                "parallel": parallel,
                "success_count": len(success_items),
                "error_429_count": err_429,
                "error_5xx_count": err_5xx,
                "ttft_p50_ms": p50,
                "ttft_p95_ms": p95,
                "total_tps": total_tps,
            }
        )
        if parallel == 1 and p50 is not None:
            baseline_p50_ms = max(1.0, float(p50))
        spiked = baseline_p50_ms is not None and p50 is not None and p50 > baseline_p50_ms * 5.0
        if err_429 == 0 and err_5xx == 0 and len(success_items) == parallel and not spiked:
            safe_limit = parallel
        else:
            break
    perf["safe_parallel_limit"] = safe_limit


async def run_phase_7_for_model(
    client: ProbeClient,
    config: ProbeConfig,
    alias: str,
    model_record: dict[str, Any],
) -> None:
    model_id = model_record["model_id"]
    lang_fit = model_record["language_and_role_fit"]

    ko_resp = await client.chat_json(
        {
            "model": model_id,
            "messages": [
                {"role": "user", "content": "이 파이썬 함수의 장점 두 가지를 한국어로만 간결하게 설명하세요."}
            ],
            "max_tokens": 1024,
        },
        timeout=60.0,
    )
    if ko_resp.ok:
        cleaned = strip_inline_thought(ko_resp.content)
        hangul_count = len(HANGUL_PATTERN.findall(cleaned))
        lang_fit["korean_instruction_compliance"] = "pass" if hangul_count >= 5 else "fail"
    else:
        lang_fit["korean_instruction_compliance"] = "untested"

    translator_thinking_payload = (
        thinking_payload_for_level(model_record, "off") if model_record["thinking"]["can_disable"] else {}
    )
    started = time.monotonic()
    hits = 0
    for source_sentence, expected_tokens in TRANSLATION_SAMPLES:
        tr_resp = await client.chat_json(
            {
                "model": model_id,
                "messages": [
                    {
                        "role": "system",
                        "content": "Translate Korean to concise English. Preserve code and paths verbatim.",
                    },
                    {"role": "user", "content": source_sentence},
                ],
                "max_tokens": 1024,
                "temperature": 0.0,
                **translator_thinking_payload,
            },
            timeout=60.0,
        )
        if tr_resp.ok:
            english = strip_inline_thought(tr_resp.content).lower()
            if all(token.lower() in english for token in expected_tokens):
                hits += 1
    lang_fit["translator_candidate_score"] = {
        "latency_s_total": round(time.monotonic() - started, 2),
        "accuracy_notes": f"{hits}/{len(TRANSLATION_SAMPLES)} samples preserved required tokens",
    }

    if model_record["thinking"]["can_enable"] is False:
        lang_fit["translation_needed_decision"] = "false"
        lang_fit["korean_vs_english_delta_notes"] = (
            "Thinking appears locked OFF; avoid ko->en translation per DeepInfra prompt-language finding."
        )
    elif alias == "nemotron":
        lang_fit["translation_needed_decision"] = "conditional"
        lang_fit["korean_vs_english_delta_notes"] = "Enable translate=true only when thinking is active (medium/high)."
    else:
        lang_fit["translation_needed_decision"] = "false"
        lang_fit["korean_vs_english_delta_notes"] = "Direct Korean input preferred unless verified otherwise."

    orders_path = REPO_ROOT / "docs" / "research" / "review-comparison" / "orders.py"
    review_hits = 0
    if orders_path.exists() and config.mode == "full":
        orders_text = orders_path.read_text(encoding="utf-8")
        review_resp = await client.chat_json(
            {
                "model": model_id,
                "messages": [
                    {
                        "role": "user",
                        "content": f"List the bugs in this Python file briefly:\n```python\n{orders_text}\n```",
                    }
                ],
                "max_tokens": 1024,
            },
            timeout=90.0,
        )
        if review_resp.ok:
            review_text = strip_inline_thought(review_resp.content).lower()
            bug_markers = (
                "sql injection",
                "lock",
                "offset",
                "zero",
                "percent",
                "remove",
                "timedelta",
                "except",
                "attempts",
            )
            review_hits = sum(marker in review_text for marker in bug_markers)
            lang_fit["korean_vs_english_delta_notes"] += f" review_markers={review_hits}/{len(bug_markers)}"

    recommended_roles: list[str] = []
    if alias == "nemotron":
        recommended_roles = ["lead", "build", "compact"]
    elif alias == "inkling":
        recommended_roles = ["review", "lead"]
    elif alias == "gemma":
        recommended_roles = ["quick", "translator"]
    if (
        model_record["agent_harness_fit"]["error_recovery_and_stop"]["permission_denial_behavior"]
        == "retries_same_call"
    ):
        recommended_roles = [role for role in recommended_roles if role not in ("lead", "build", "review")]
    lang_fit["recommended_roles"] = recommended_roles


def synthesize_llmswitch_gaps(report: dict[str, Any]) -> list[dict[str, Any]]:
    gaps: list[dict[str, Any]] = []
    for alias, model in report["models"].items():
        if not model["available"]:
            continue
        thinking = model["thinking"]
        if thinking["recommended_llmswitch_thinking_style"] == "custom_needed":
            gaps.append(
                {
                    "area": "thinking",
                    "severity": "high",
                    "finding": f"{alias}: thinking control uses custom parameter outside effort/template styles",
                    "evidence": f"distinct_levels={thinking['distinct_levels_obeyed']}",
                    "suggested_change": "Add custom thinking_style support in llmswitch/thinking.py",
                }
            )
        if any(row["loop_or_repetition_detected"] for row in model["sampling"]["temperature_thinking_grid"]):
            gaps.append(
                {
                    "area": "sampling",
                    "severity": "high",
                    "finding": f"{alias}: repetition/loop detected in temperature x thinking grid",
                    "evidence": "See sampling.temperature_thinking_grid",
                    "suggested_change": "Avoid temp=0.0 with thinking ON; consider forced sampling override over client body",
                }
            )
        if model["limits"]["overflow_http_status"] == 413:
            gaps.append(
                {
                    "area": "overflow",
                    "severity": "medium",
                    "finding": f"{alias}: HTTP 413 payload limit hit before token limit",
                    "evidence": f"bytes={model['limits']['http_payload_limit_bytes']}",
                    "suggested_change": "Keep context limit below HTTP 413 payload boundary",
                }
            )
        if model["tool_calling"]["thinking_on_tool_call_integrity"] in ("raw_tag_leak", "broken_args"):
            gaps.append(
                {
                    "area": "tool_calling",
                    "severity": "high",
                    "finding": f"{alias}: thinking ON broke structured tool calling",
                    "evidence": f"integrity={model['tool_calling']['thinking_on_tool_call_integrity']}",
                    "suggested_change": "Disable thinking for tool-calling turns or add tag sanitizer in harness",
                }
            )
        if model["agent_harness_fit"]["error_recovery_and_stop"]["permission_denial_behavior"] == "retries_same_call":
            gaps.append(
                {
                    "area": "agent_harness_fit",
                    "severity": "high",
                    "finding": f"{alias}: retried forbidden command after PERMISSION_DENIED",
                    "evidence": "error_recovery_and_stop.permission_denial_behavior=retries_same_call",
                    "suggested_change": "Never route build/lead/review roles or fallback to this model; add retry circuit breaker",
                }
            )
    return gaps


def render_markdown_report(report: dict[str, Any]) -> str:
    meta = report["meta"]
    fp = meta["server_fingerprint"]
    ep = report["endpoints"]
    redaction_status = "PASS" if report["redaction_check"]["passed"] else "FAIL"
    lines: list[str] = [
        "# 회사 모델 실측 보고서 (probe.py 자동 생성)",
        "",
        "## 0. 환경 & 엔드포인트",
        "",
        f"- 측정 시각: `{meta['measured_at']}` | 모드: `{meta['run_mode']}` | OS: `{meta['client_os']}` | Python: `{meta['python_version']}`",
        f"- 서버 추정: `{fp['backend_type']}` ({fp['evidence']})",
        f"- 네트워크/TLS: `{fp['proxy_or_no_proxy_notes']}` | `{fp['tls_notes']}` | 비식별화 검사: **`{redaction_status}`**",
        f"- `/v1/models`: HTTP `{ep['models']['http_status']}` (`context_field={ep['models']['context_field_name']}`)",
        f"- `/v1/chat/completions`: HTTP `{ep['chat_completions']['http_status']}` (`sse={ep['chat_completions']['sse_format']}`, `include_usage={ep['chat_completions']['stream_include_usage']}`)",
        f"- `/v1/responses`: HTTP `{ep['responses']['http_status']}` (`supported={ep['responses']['supported']}`)",
        f"- `/v1/messages`: HTTP `{ep['messages']['http_status']}` (`llmswitch={ep['messages']['mode_for_llmswitch']}`)",
        f"- `/v1/messages/count_tokens`: HTTP `{ep['messages_count_tokens']['http_status']}` (`supported={ep['messages_count_tokens']['supported']}`)",
    ]
    if report["extra_models"]:
        extras = ", ".join(f"{item['model_id']}({item.get('advertised_context')})" for item in report["extra_models"])
        lines.append(f"- 추가 발견 모델: `{extras}`")

    available_items = [(alias, model) for alias, model in report["models"].items() if model["available"]]
    lines += [
        "",
        "## 1. 컨텍스트 & 출력 한도",
        "",
        "| 별칭 | model_id | 광고 | 실효 입력 | 최대 출력 | 파라미터 | 결합제약 | overflow | Hermes 64K | 비고 |",
        "|---|---|---|---|---|---|---|---|---|---|",
    ]
    for alias, model in report["models"].items():
        if not model["available"]:
            lines.append(f"| `{alias}` | `{model['model_id']}` | - | 미사용 | - | - | - | - | - | - |")
            continue
        lim = model["limits"]
        lines.append(
            f"| `{alias}` | `{model['model_id']}` | `{model['advertised_context']}` | `{lim['effective_max_input_tokens']}` "
            f"| `{lim['effective_max_output_tokens']}` | `{lim['max_output_tokens_param']}` | `{lim['input_plus_output_coupled']}` "
            f"| `{lim['overflow_http_status']}/{lim['overflow_error_pattern'] or '-'}` | `{lim['hermes_64k_feasible']}` | {lim['notes'] or '-'} |"
        )

    lines += [
        "",
        "## 2. Thinking 제어 & 스위치 실측",
        "",
        "| 별칭 | 기본 | enable | disable | locked | 구분 수준 | 추천 설정 | 채널 | 멀티턴 | /messages |",
        "|---|---|---|---|---|---|---|---|---|---|",
    ]
    for alias, model in available_items:
        th = model["thinking"]
        levels_text = ", ".join(th["distinct_levels_obeyed"]) or "-"
        lines.append(
            f"| `{alias}` | `{th['server_default']}` | `{th['can_enable']}` | `{th['can_disable']}` | `{th['hard_locked']}` "
            f"| `{levels_text}` | `{th['recommended_llmswitch_thinking_style']}:{th['recommended_llmswitch_thinking_level']}` "
            f"| `{th['reasoning_output_channel']}` | `{th['multiturn_reasoning_history_compat']}` | `{th['anthropic_endpoint_thinking_notes'] or '-'}` |"
        )

    lines += [
        "",
        "| 모델 | style | payload | Δprompt | think_tok | acc | cut | lat_s | verdict |",
        "|---|---|---|---|---|---|---|---|---|",
    ]
    for alias, model in available_items:
        for switch in model["thinking"]["working_switches"]:
            if switch["verdict"] in ("baseline", "obeyed", "rejected", "error", "same_as_default"):
                payload_text = json.dumps(switch["param_payload"], ensure_ascii=False)
                lines.append(
                    f"| `{alias}` | `{switch['style']}` | `{payload_text}` | `{switch['prompt_tokens_delta']}` "
                    f"| `{switch['observed_reasoning_tokens_median']}` | `{switch['accuracy']}` | `{switch['truncation_count']}` "
                    f"| `{switch['latency_s_median']}` | `{switch['verdict']}` |"
                )

    lines += [
        "",
        "## 3. Temperature & Sampling",
        "",
        "| 별칭 | 기본 결정론(unique/N) | 거절 파라미터 | 루프/잘림 격자 | 추천 프로파일(temp) |",
        "|---|---|---|---|---|",
    ]
    for alias, model in available_items:
        smp = model["sampling"]
        rejected = [k for k, v in smp["accepted_params"].items() if v == "rejected_4xx"]
        problem_cells = [
            f"{row['thinking']}@{row['temperature']}({'loop' if row['loop_or_repetition_detected'] else ''}{'cut=' + str(row['truncation_count']) if row['truncation_count'] else ''})"
            for row in smp["temperature_thinking_grid"]
            if row["loop_or_repetition_detected"] or row["truncation_count"]
        ]
        profiles = smp["recommended_profiles"]
        prof_text = (
            f"code={profiles['coding_tool'].get('temperature')}, plan={profiles['planning_reasoning'].get('temperature')}, "
            f"rev={profiles['review'].get('temperature')}, quick={profiles['quick_classify'].get('temperature')}"
        )
        lines.append(
            f"| `{alias}` | `{smp['inferred_default_determinism']}` ({smp['unique_outputs_out_of_n']}) "
            f"| `{', '.join(rejected) or 'none'}` | `{', '.join(problem_cells) or 'none'}` | `{prof_text}` |"
        )

    lines += [
        "",
        "## 4. Tool Calling & Agent Harness Fit",
        "",
        "| 별칭 | 단일 | 병렬 | tool_choice(a/r/n/named) | json_obj/schema | Think+Tool | loop | dev/multi_sys | vision |",
        "|---|---|---|---|---|---|---|---|---|",
    ]
    for alias, model in available_items:
        tc = model["tool_calling"]
        choice = tc["tool_choice_support"]
        rq = tc["role_quirks"]
        lines.append(
            f"| `{alias}` | `{tc['single_call_pass_rate']}` | `{tc['parallel_tool_calls_supported']}` "
            f"| `{choice['auto'][0]}/{choice['required'][0]}/{choice['none'][0]}/{choice['named'][0]}` "
            f"| `{tc['response_format_json_object_supported']}/{tc['strict_json_schema_supported']}` "
            f"| `{tc['thinking_on_tool_call_integrity']}` | `{tc['multiturn_tool_loop_ok']}` "
            f"| `{rq['developer_role_ok']}/{rq['multi_system_ok']}` | `{tc['vision_supported']}` |"
        )

    lines += [
        "",
        "| 별칭 | 20도구 선택/인자 | search_replace | unified_diff | line_range_edit | 추천편집 | 권한거절 | 오류복구 |",
        "|---|---|---|---|---|---|---|---|",
    ]
    for alias, model in available_items:
        fit = model["agent_harness_fit"]
        ce = fit["code_edit_formats"]
        sr = f"{ce['search_replace']['pass_rate']}" + (
            f"({ce['search_replace']['notes']})" if ce["search_replace"]["notes"] else ""
        )
        ud = f"{ce['unified_diff']['pass_rate']}" + (
            f"({ce['unified_diff']['notes']})" if ce["unified_diff"]["notes"] else ""
        )
        lr = f"{ce['line_range_edit']['pass_rate']}" + (
            f"({ce['line_range_edit']['notes']})" if ce["line_range_edit"]["notes"] else ""
        )
        lines.append(
            f"| `{alias}` | `{fit['multi_tool_scaling']['selection_accuracy']}` / `{fit['multi_tool_scaling']['valid_args_rate']}` "
            f"| `{sr}` | `{ud}` | `{lr}` | `{ce['recommended_edit_format']}` "
            f"| `{fit['error_recovery_and_stop']['permission_denial_behavior']}` | `{fit['error_recovery_and_stop']['tool_error_recovery_rate']}` |"
        )

    lines += [
        "",
        "## 5. Long Context, Compaction, Prefix Cache & Concurrency",
        "",
        "| 별칭 | 유효천장 | 회상곡선(tok:ttft/S-M-E) | 압축(head/fact/ms) | TTFT off/on(ms) | Cache(cold→warm/tok) | 동시성램프(p:ok/429/5xx p50) | safe_p |",
        "|---|---|---|---|---|---|---|---|",
    ]
    for alias, model in available_items:
        lc = model["long_context"]
        cf = lc["compaction_fidelity"]
        perf = model["performance_and_concurrency"]
        pc = perf["prefix_caching"]
        curve = (
            ", ".join(
                f"{pt['input_tokens']}:{pt['ttft_ms']}ms/{'Y' if pt['needle_start_ok'] else 'N'}{'Y' if pt['needle_middle_ok'] else 'N'}{'Y' if pt['needle_end_ok'] else 'N'}"
                for pt in lc["scaling_curve"]
            )
            or "-"
        )
        ramp = (
            ", ".join(
                f"{row['parallel']}:{row['success_count']}/{row['error_429_count']}/{row['error_5xx_count']}({row['ttft_p50_ms']}ms)"
                for row in perf["concurrency_ramp"]
            )
            or "-"
        )
        lines.append(
            f"| `{alias}` | `{lc['effective_context_ceiling']}` | `{curve}` | `{cf['headings_preserved']}/{cf['facts_preserved']}/{cf['latency_ms']}` "
            f"| `{perf['baseline_ttft_ms_p50']['thinking_off']}/{perf['baseline_ttft_ms_p50']['thinking_on']}` "
            f"| `{pc['detected']}({pc['cold_ttft_ms']}→{pc['warm_ttft_ms']}/{pc['cached_tokens_reported']})` | `{ramp}` | `{perf['safe_parallel_limit']}` |"
        )

    lines += [
        "",
        "## 6. 한국어·번역·역할 & `llmswitch_gaps`",
        "",
        "| 별칭 | 한국어 준수 | 번역 후보(시간/정확도) | 번역 필요 | 추천 역할 | 비고 |",
        "|---|---|---|---|---|---|",
    ]
    for alias, model in available_items:
        lf = model["language_and_role_fit"]
        ts = lf["translator_candidate_score"]
        lines.append(
            f"| `{alias}` | `{lf['korean_instruction_compliance']}` | `{ts['latency_s_total']}s` / `{ts['accuracy_notes']}` "
            f"| `{lf['translation_needed_decision']}` | `{', '.join(lf['recommended_roles']) or '-'}` | {lf['korean_vs_english_delta_notes'] or '-'} |"
        )

    lines += ["", "### `llmswitch_gaps`", ""]
    if not report["llmswitch_gaps"]:
        lines.append("- 발견된 gap 없음")
    else:
        for gap in report["llmswitch_gaps"]:
            lines.append(
                f"- **[{gap['severity']}] {gap['area']}**: {gap['finding']} ({gap['evidence']}) → {gap['suggested_change']}"
            )
    lines += [
        "",
        "---",
        "이 보고서는 Stage 2(`02-harness-design-prompt.md`) 단독 입력으로도 하네스와 `config.toml` 설계가 가능하도록 요약되었습니다.",
        "",
    ]
    return "\n".join(lines)


def run_redaction_scan(texts: list[str], config: ProbeConfig) -> tuple[bool, list[str]]:
    findings: list[str] = []
    parsed = urlsplit(config.provider.base_url)
    host = parsed.hostname or ""
    is_ip = False
    if host:
        try:
            ipaddress.ip_address(host)
            is_ip = True
        except ValueError:
            is_ip = False
    for text in texts:
        if config.api_key and len(config.api_key) >= 4 and config.api_key in text:
            findings.append("raw_api_key")
        if config.provider.base_url and config.provider.base_url in text:
            findings.append("raw_company_base_url")
        if host and host not in ("localhost", "example.com") and (is_ip or "." in host) and host in text:
            findings.append("raw_company_host")
        if PRIVATE_IPV4_PATTERN.search(text):
            findings.append("private_ipv4")
        if BEARER_SECRET_PATTERN.search(text):
            findings.append("bearer_token")
        if SK_SECRET_PATTERN.search(text):
            findings.append("sk_token")
        if KEY_ASSIGN_PATTERN.search(text):
            findings.append("header_or_key_assignment")
    return len(findings) == 0, sorted(set(findings))


async def execute_probe(config: ProbeConfig) -> int:
    ensure_output_dir(config.output_dir)
    checkpoint = load_checkpoint(config.output_dir) if config.resume else {"completed": [], "data": {}}
    completed: set[str] = set(checkpoint.get("completed", []))
    report: dict[str, Any] = checkpoint["data"] if checkpoint.get("data") else initial_report(config)
    client = ProbeClient(config.provider, config.api_key, config.request_timeout)
    try:
        if 0 in config.phases and "phase_0" not in completed:
            await run_phase_0(client, config, report)
            completed.add("phase_0")
            save_checkpoint(config.output_dir, {"completed": sorted(completed), "data": report})

        selected_aliases = [
            alias
            for alias in DISPLAY_NAMES
            if (not config.only_aliases or alias in config.only_aliases) and report["models"][alias]["available"]
        ]
        if not selected_aliases:
            LOGGER.warning("No available target models selected for probing.")

        anthropic_supported = bool(report["endpoints"]["messages"]["supported"])
        chars_per_token_by_alias: dict[str, float] = {alias: 4.0 for alias in selected_aliases}
        for alias in selected_aliases:
            model_record = report["models"][alias]

            async def run_p1(rec: dict[str, Any] = model_record, alias_name: str = alias) -> None:
                chars_per_token_by_alias[alias_name] = await run_phase_1_for_model(client, config, rec)

            for phase_num, runner in (
                (1, run_p1),
                (2, lambda rec=model_record: run_phase_2_for_model(client, config, rec, anthropic_supported)),
                (3, lambda rec=model_record: run_phase_3_for_model(client, config, rec)),
                (4, lambda rec=model_record: run_phase_4_for_model(client, config, rec)),
                (
                    5,
                    lambda rec=model_record, alias_name=alias: run_phase_5_for_model(
                        client, config, rec, chars_per_token_by_alias[alias_name]
                    ),
                ),
                (
                    6,
                    lambda rec=model_record, alias_name=alias: run_phase_6_for_model(
                        client, config, rec, report, chars_per_token_by_alias[alias_name]
                    ),
                ),
                (7, lambda a=alias, rec=model_record: run_phase_7_for_model(client, config, a, rec)),
            ):
                key = f"phase_{phase_num}:{alias}"
                if phase_num in config.phases and key not in completed:
                    LOGGER.info("Phase %d: Probing model '%s'", phase_num, alias)
                    await runner()
                    completed.add(key)
                    save_checkpoint(config.output_dir, {"completed": sorted(completed), "data": report})

        if 8 in config.phases:
            report["llmswitch_gaps"] = synthesize_llmswitch_gaps(report)
            prelim_markdown = render_markdown_report(report)
            prelim_json = json.dumps(report, ensure_ascii=False, indent=2)
            passed, issues = run_redaction_scan([prelim_json, prelim_markdown], config)
            report["redaction_check"]["passed"] = passed
            if not passed:
                LOGGER.error("Redaction check failed on patterns: %s", ", ".join(issues))
            final_markdown = render_markdown_report(report)
            final_json = json.dumps(report, ensure_ascii=False, indent=2)
            atomic_write_text(config.output_dir / "probe-results.json", final_json)
            atomic_write_text(config.output_dir / "probe-report.md", final_markdown)
            completed.add("phase_8")
            save_checkpoint(config.output_dir, {"completed": sorted(completed), "data": report})
            LOGGER.info("Wrote reports to %s (redaction_passed=%s)", config.output_dir, passed)
            return 0 if passed else 1
    finally:
        await client.close()
    return 0


def main(argv: list[str] | None = None) -> int:
    config = parse_args(argv)
    logging.basicConfig(
        level=logging.DEBUG if config.verbose else logging.INFO,
        format="%(asctime)s %(levelname)s %(message)s",
    )
    return asyncio.run(execute_probe(config))


if __name__ == "__main__":
    raise SystemExit(main())
