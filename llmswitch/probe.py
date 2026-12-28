"""Small direct calls to the model servers that find out what each of them can do. Facts only, no advice.

Key values are sent and nothing else: no result holds one, nor any text of the server, which may repeat it.
"""

from __future__ import annotations

import asyncio
import json
import re
import ssl
import time
from collections.abc import Awaitable, Callable, Collection, Iterable, Mapping
from dataclasses import dataclass, field, replace
from typing import Any

import httpx

from llmswitch.config import ModelSpec, Provider
from llmswitch.network import UnusableSetting, open_client, proxy_setting
from llmswitch.thinking import apply_anthropic, apply_openai
from llmswitch.translate.common import TranslateResult
from llmswitch.translate.defaults import DEFAULT_TRANSLATION
from llmswitch.translate.sse import parse_sse
from llmswitch.translate.translator import Translator

TRANSLATION_SAMPLE = "이 파일만 수정하고 다른 파일은 건드리지 마세요."
_CONTEXT_KEYS = ("max_model_len", "context_length", "context_window", "max_context_length")
_TOOL: dict[str, Any] = {
    "type": "function",
    "function": {
        "name": "add_numbers",
        "description": "Add two integers and return their sum.",
        "parameters": {
            "type": "object",
            "properties": {"a": {"type": "integer"}, "b": {"type": "integer"}},
            "required": ["a", "b"],
        },
    },
}
_THOUGHT_RE = re.compile(r"</think>|<\|channel>thought\s*[^\s<]")


@dataclass(frozen=True)
class TimeLimits:
    """Seconds for each of the three rounds. They run one after the other, so the sum is the longest wait."""

    models: float = 10
    chat: float = 30
    features: float = 45


@dataclass(frozen=True)
class Result:
    """``problem`` is "" when the call worked, else "http", "connect", "timeout", "format" or "empty".

    The way to the server has its own problems: "proxy" (the proxy refused), "certificate" (the server's is not
    trusted) and "setting" (an environment variable cannot be used). A tool call can also fail as "no-call" or "cut"
    (the answer length ran out first).
    """

    problem: str = ""
    status: int = 0  # the HTTP status when ``problem`` is "http" or "proxy"
    setting: str = ""  # for "setting" the variable to repair, otherwise the one that names the proxy in use, if any
    data: dict[str, Any] = field(default_factory=dict, repr=False)


@dataclass(frozen=True)
class ModelList(Result):
    contexts: dict[str, int | None] | None = None  # by model id; None when there is no list


@dataclass(frozen=True)
class Chat(Result):
    first_ms: int = 0
    level_refused: bool = False  # it only answers without the configured thinking level


@dataclass(frozen=True)
class ThinkingOff(Result):
    style: str = ""  # the thinking_style that really stops the model from thinking, if any
    refused: int = 0  # the HTTP status when the server refuses every way of switching it off


@dataclass
class Facts:
    """What was found, by provider name or model name. A name that is missing was not asked."""

    lists: dict[str, ModelList] = field(default_factory=dict)
    chats: dict[str, Chat] = field(default_factory=dict)
    longest: dict[str, Chat] = field(default_factory=dict)  # with the longest answer of config.toml
    tools: dict[str, Result] = field(default_factory=dict)
    thinking: dict[str, ThinkingOff] = field(default_factory=dict)
    messages: dict[str, Result] = field(default_factory=dict)
    translation: TranslateResult | None = None


async def probe(
    models: Collection[ModelSpec], keys: Mapping[str, str], translator: ModelSpec | None, limits: TimeLimits
) -> Facts:
    """Ask every given model at the same time. ``keys`` holds the key of each provider by its name."""
    facts = Facts()
    providers = {spec.provider.name: spec.provider for spec in models}
    servers = {name: _Server(provider, keys.get(name, "")) for name, provider in providers.items()}
    try:
        facts.lists = await _by_name(servers, lambda name: servers[name].models(limits.models))
        ready = {spec.name: spec for spec in models if _may_answer(spec, facts.lists[spec.provider.name])}
        home = {name: servers[spec.provider.name] for name, spec in ready.items()}
        facts.chats = await _by_name(ready, lambda name: home[name].chat(ready[name], limits.chat))
        ready = {
            name: replace(spec, thinking="default") if facts.chats[name].level_refused else spec
            for name, spec in ready.items()
            if not facts.chats[name].problem
        }

        async def translate() -> None:
            if translator is not None and translator.name in ready:
                facts.translation = await home[translator.name].translate(translator, limits.features)

        facts.tools, facts.longest, facts.thinking, facts.messages, _ = await asyncio.gather(
            _by_name(ready, lambda name: home[name].tool_call(ready[name], limits.features)),
            _by_name(ready, lambda name: home[name].longest_answer(ready[name], limits.features)),
            _by_name(ready, lambda name: home[name].thinking_off(ready[name], limits.features)),
            _by_name(
                [name for name, spec in ready.items() if spec.provider.anthropic != "convert"],
                lambda name: home[name].messages(ready[name], limits.features),
            ),
            translate(),
        )
    finally:
        await asyncio.gather(*(server.client.aclose() for server in servers.values()))
    return facts


async def list_models(provider: Provider, key: str, seconds: float = TimeLimits.models) -> ModelList:
    server = _Server(provider, key)
    async with server.client:
        return await server.models(seconds)


async def ask(spec: ModelSpec, key: str, seconds: float) -> Chat:
    """One short chat with one model, to see how fast it starts to answer."""
    server = _Server(spec.provider, key)
    async with server.client:
        return await server.chat(spec, seconds)


async def _by_name[T](names: Iterable[str], call: Callable[[str], Awaitable[T]]) -> dict[str, T]:
    """``{name: await call(name)}``, all at the same time."""
    names = list(names)
    return dict(zip(names, await asyncio.gather(*map(call, names)), strict=True))


def _may_answer(spec: ModelSpec, found: ModelList) -> bool:
    if found.contexts is not None:
        return spec.model_id in found.contexts
    return found.status in (404, 405)  # some gateways pass chats on but have no list


class _Server:
    def __init__(self, provider: Provider, key: str) -> None:
        self.client = open_client(provider)
        self._provider = provider
        self._headers = {"Authorization": "Bearer %s" % key} if key else {}
        self._key = key

    async def _ask(
        self, method: str, url: str, seconds: float, body: dict[str, Any] | None = None, **headers: str
    ) -> Result:
        try:
            async with asyncio.timeout(seconds):
                response = await self.client.request(method, url, json=body, headers=self._headers | headers)
        except (TimeoutError, httpx.HTTPError) as exc:
            return self._unanswered(exc)
        if response.status_code != 200:
            return self._refused(response.status_code)
        try:
            data = response.json()
        except ValueError:
            data = None
        if not isinstance(data, dict):
            return Result("format", setting=proxy_setting(self._provider.base_url))
        return Result(data=data)

    def _refused(self, status: int) -> Result:
        # Only a proxy asks for a sign-in with 407; anything else may come from the server or the proxy.
        return Result("proxy" if status == 407 else "http", status, proxy_setting(self._provider.base_url))

    def _unanswered(self, exc: Exception) -> Result:
        """Why no answer came. The text of ``exc`` is not kept, because it may hold an address with a password."""
        if isinstance(exc, UnusableSetting):
            return Result("setting", setting=exc.setting)
        setting = proxy_setting(self._provider.base_url)
        if isinstance(exc, TimeoutError | httpx.TimeoutException):
            return Result("timeout", setting=setting)
        if isinstance(exc, httpx.ProxyError):  # it did not open the way to an https server: "403 Forbidden"
            status = re.match(r"\d{3}\b", str(exc))
            return Result("proxy", int(status[0]) if status else 0, setting)
        return Result("certificate" if _distrusted(exc) else "connect", setting=setting)

    async def models(self, seconds: float) -> ModelList:
        found = await self._ask("GET", self._provider.base_url + "/models", seconds)
        if found.problem:
            return ModelList(found.problem, found.status, found.setting)
        entries = found.data.get("data")
        if not isinstance(entries, list):
            return ModelList("format", setting=proxy_setting(self._provider.base_url))
        named = [entry for entry in entries if isinstance(entry, dict) and isinstance(entry.get("id"), str)]
        contexts = {entry["id"]: _context(entry) for entry in named}
        return ModelList(contexts=contexts)

    def _body(self, spec: ModelSpec, question: str, max_tokens: int, level: str | None, **more: Any) -> dict[str, Any]:
        body: dict[str, Any] = dict(spec.sampling)
        body |= {"model": spec.model_id, "messages": [{"role": "user", "content": question}]}
        body |= {"max_tokens": min(max_tokens, spec.output), "stream": False, **more}
        return apply_openai(body, spec, level)

    async def chat(self, spec: ModelSpec, seconds: float) -> Chat:
        """A short streamed chat, as the relay would send it, and the time until the first output."""
        try:
            async with asyncio.timeout(seconds):
                chat = await self._stream(spec, None)
                if chat.status in (400, 422) and spec.thinking != "default":
                    plain = await self._stream(spec, "default")
                    if not plain.problem:
                        return replace(plain, level_refused=True)
                return chat
        except (TimeoutError, httpx.HTTPError) as exc:
            found = self._unanswered(exc)
            return Chat(found.problem, found.status, found.setting)

    async def longest_answer(self, spec: ModelSpec, seconds: float) -> Chat:
        """The same chat with room for the longest answer of config.toml. It hangs up at the first output."""
        try:
            async with asyncio.timeout(seconds):
                return await self._stream(spec, None, spec.output)
        except (TimeoutError, httpx.HTTPError) as exc:
            found = self._unanswered(exc)
            return Chat(found.problem, found.status, found.setting)

    async def _stream(self, spec: ModelSpec, level: str | None, max_tokens: int = 64) -> Chat:
        body = self._body(spec, "Reply with the single word OK.", max_tokens, level, stream=True)
        started = time.monotonic()
        async with self.client.stream("POST", self._chat_url(), json=body, headers=self._headers) as response:
            if response.status_code != 200:
                found = self._refused(response.status_code)
                return Chat(found.problem, found.status, found.setting)
            async for event in parse_sse(response.aiter_bytes()):
                message = _message(event.data or {}, "delta")
                used_up = _finish(event.data or {}) == "length"  # thought out of sight until the limit
                if _text(message) or _reasoning(message) or message.get("tool_calls") or used_up:
                    return Chat(first_ms=int((time.monotonic() - started) * 1000))
        return Chat("empty")

    def _chat_url(self) -> str:
        return self._provider.base_url + "/chat/completions"

    async def tool_call(self, spec: ModelSpec, seconds: float) -> Result:
        question = "Call the add_numbers tool with a=2 and b=3. Do not answer directly."
        found = await self._ask(
            "POST", self._chat_url(), seconds, self._body(spec, question, 1024, None, tools=[_TOOL])
        )
        if found.problem:
            return found
        calls = _message(found.data).get("tool_calls")
        if isinstance(calls, list) and any(map(_is_wanted_call, calls)):
            return Result()
        return Result("cut" if _finish(found.data) == "length" else "no-call")

    async def thinking_off(self, spec: ModelSpec, seconds: float) -> ThinkingOff:
        """Which way of switching the thinking off works; the configured way is tried first."""
        end = time.monotonic() + seconds
        refused = []
        for style in sorted(("effort", "template"), key=lambda style: style != spec.thinking_style):
            trial = replace(spec, thinking_style=style)
            body = self._body(trial, "What is 17 * 23? Answer with the number only.", 256, "off")
            found = await self._ask("POST", self._chat_url(), end - time.monotonic(), body)
            if found.problem and found.status not in (400, 422):
                return ThinkingOff(found.problem, found.status)
            if not found.problem and not _thought(found.data):
                return ThinkingOff(style=style)
            refused.append(found.status)
        return ThinkingOff(refused=min(refused))  # 0 when one of them was taken

    async def messages(self, spec: ModelSpec, seconds: float) -> Result:
        """One call in the form Claude Code uses."""
        body = {"model": spec.model_id, "max_tokens": 64, "messages": [{"role": "user", "content": "Reply with OK."}]}
        url = (self._provider.anthropic_url or self._provider.base_url) + "/messages"
        headers = {"anthropic-version": "2023-06-01"} | ({"x-api-key": self._key} if self._key else {})
        found = await self._ask("POST", url, seconds, apply_anthropic(body, spec), **headers)
        if not found.problem and not isinstance(found.data.get("content"), list):
            return Result("format")
        return replace(found, data={})

    async def translate(self, spec: ModelSpec, seconds: float) -> TranslateResult:
        translator = Translator(spec, DEFAULT_TRANSLATION, self.client, self._key)
        return await translator.translate(TRANSLATION_SAMPLE, "ko-en", time.monotonic() + seconds)


def _distrusted(exc: BaseException | None) -> bool:
    """Whether the certificate of the server was refused; httpx reports that as any other failed connection."""
    while exc is not None:
        if isinstance(exc, ssl.SSLCertVerificationError):
            return True
        exc = exc.__cause__ or exc.__context__
    return False


def _context(entry: dict[str, Any]) -> int | None:
    """The context length a server tells in its model list; DeepInfra puts it under "metadata"."""
    metadata = entry.get("metadata")
    for place in (entry, metadata if isinstance(metadata, dict) else {}):
        for key in _CONTEXT_KEYS:
            if type(place.get(key)) is int and place[key] > 0:
                return place[key]
    return None


def _choice(data: dict[str, Any]) -> dict[str, Any]:
    choices = data.get("choices")
    choice = choices[0] if isinstance(choices, list) and choices else None
    return choice if isinstance(choice, dict) else {}


def _message(data: dict[str, Any], key: str = "message") -> dict[str, Any]:
    message = _choice(data).get(key)
    return message if isinstance(message, dict) else {}


def _finish(data: dict[str, Any]) -> Any:
    return _choice(data).get("finish_reason")


def _text(message: dict[str, Any]) -> str:
    content = message.get("content")
    return content if isinstance(content, str) else ""


def _reasoning(message: dict[str, Any]) -> bool:
    return bool(message.get("reasoning") or message.get("reasoning_content"))


def _thought(data: dict[str, Any]) -> bool:
    """Whether the model still reasoned, also when the server hides it or leaves it in the answer."""
    message = _message(data)
    usage = data.get("usage")
    details = usage.get("completion_tokens_details") if isinstance(usage, dict) else None
    hidden = isinstance(details, dict) and bool(details.get("reasoning_tokens"))
    used_up = not _text(message).strip() and _finish(data) == "length"
    return _reasoning(message) or hidden or used_up or bool(_THOUGHT_RE.search(_text(message)))


def _is_wanted_call(call: Any) -> bool:
    function = call.get("function") if isinstance(call, dict) else None
    if not isinstance(function, dict) or function.get("name") != _TOOL["function"]["name"]:
        return False
    try:
        return isinstance(json.loads(function.get("arguments") or ""), dict)
    except TypeError, ValueError:
        return False
