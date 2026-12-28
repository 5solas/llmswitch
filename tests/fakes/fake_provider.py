"""A fake model provider on loopback whose single capabilities can be broken one at a time.

It speaks /models, /chat/completions (plain and streamed) and /messages. Unlike ``FakeOpenAIServer`` its behaviour is
set per model, which is what the guided checks look at.
"""

from __future__ import annotations

import json
import ssl
import threading
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

from llmswitch.translate.common import SYSTEM_PROMPTS

CERTIFICATE = Path(__file__).with_name("localhost.pem")


@dataclass
class FakeModel:
    """One model of the provider. Every default is the healthy behaviour."""

    context: int | None = 262144
    context_key: str = "max_model_len"  # "metadata.context_length" nests it, as DeepInfra does
    tools: str = "call"  # "call" | "text" | "none" | "cut"
    off_switch: str = "effort"  # which request field stops the reasoning: "effort" | "template" | ""
    rejects: tuple[str, ...] = ()  # request fields answered with 400
    rejects_off: bool = False  # 400 for any request that switches the reasoning off
    chat_status: int = 200
    tools_status: int = 200  # for chats that bring tools
    messages_status: int = 200
    first_delay_s: float = 0.0
    longest_answer: int | None = None  # 400 for a request with more max_tokens


@dataclass
class FakeProvider:
    models: dict[str, FakeModel]
    key: str = ""  # "" accepts anyone
    tls: bool = False  # https with CERTIFICATE, which nobody trusts by default
    public_list: bool = False  # /models answers without a key, as DeepInfra does
    list_status: int = 200
    list_body: str | None = None  # sent instead of the model list
    hang: tuple[str, ...] = ()  # "models", "chat", "tools", "messages": never answered
    translate: Callable[[str, str], str] | None = None  # (text, "ko-en" | "en-ko") -> translation
    requests: list[tuple[str, dict[str, Any]]] = field(default_factory=list)
    headers: list[Mapping[str, str]] = field(default_factory=list)
    base_url: str = ""
    most_at_once: int = 0

    def __post_init__(self) -> None:
        self._lock = threading.Lock()
        self._running = 0
        self._closing = threading.Event()
        self._server: ThreadingHTTPServer | None = None

    def __enter__(self) -> FakeProvider:
        class Server(ThreadingHTTPServer):
            daemon_threads = True

        self._server = Server(("127.0.0.1", 0), _handler(self))
        if self.tls:
            context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
            context.load_cert_chain(CERTIFICATE)
            self._server.socket = context.wrap_socket(self._server.socket, server_side=True)
        self.base_url = "%s://127.0.0.1:%d/v1" % ("https" if self.tls else "http", self._server.server_address[1])
        threading.Thread(target=self._server.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True).start()
        return self

    def __exit__(self, *_: object) -> None:
        self._closing.set()
        if self._server is not None:
            self._server.shutdown()
            self._server.server_close()

    def bodies(self, path: str) -> list[dict[str, Any]]:
        return [body for where, body in self.requests if where == path]

    def wait_forever(self) -> None:
        self._closing.wait(60)

    def enter(self, path: str, body: dict[str, Any], headers: Mapping[str, str]) -> None:
        with self._lock:
            self.requests.append((path, body))
            self.headers.append(headers)
            self._running += 1
            self.most_at_once = max(self.most_at_once, self._running)

    def leave(self) -> None:
        with self._lock:
            self._running -= 1

    def model_list(self) -> dict[str, Any]:
        entries = []
        for model_id, model in self.models.items():
            entry: dict[str, Any] = {"id": model_id, "object": "model"}
            if model.context is not None:
                outer, _, inner = model.context_key.partition(".")
                entry[outer] = {inner: model.context} if inner else model.context
            entries.append(entry)
        return {"object": "list", "data": entries}

    def chat_message(self, body: dict[str, Any], model: FakeModel) -> tuple[dict[str, Any], str]:
        """The assistant message and its finish reason."""
        system = body["messages"][0]["content"] if body["messages"][0]["role"] == "system" else ""
        for direction, prompt in SYSTEM_PROMPTS.items():
            if str(system).startswith(prompt) and self.translate is not None:
                return {
                    "role": "assistant",
                    "content": self.translate(body["messages"][-1]["content"], direction),
                }, "stop"
        if body.get("tools"):
            return _tool_message(body["tools"][0]["function"], model.tools)
        message: dict[str, Any] = {"role": "assistant", "content": "391"}
        off = {
            "effort": body.get("reasoning_effort") == "none",
            "template": (body.get("chat_template_kwargs") or {}).get("enable_thinking") is False,
        }
        if not off.get(model.off_switch, False):
            message["reasoning_content"] = "17 times 23 is 391."
        return message, "stop"


def _tool_message(function: dict[str, Any], mode: str) -> tuple[dict[str, Any], str]:
    arguments = json.dumps(dict.fromkeys(function["parameters"]["properties"], 1))
    if mode == "call":
        call = {"id": "c1", "type": "function", "function": {"name": function["name"], "arguments": arguments}}
        return {"role": "assistant", "content": None, "tool_calls": [call]}, "tool_calls"
    if mode == "text":
        text = '<tool_call>{"name": "%s", "arguments": %s}</tool_call>' % (function["name"], arguments)
        return {"role": "assistant", "content": text}, "stop"
    if mode == "cut":
        return {"role": "assistant", "content": None, "reasoning_content": "Let me think"}, "length"
    return {"role": "assistant", "content": "The sum is 5."}, "stop"


def _handler(owner: FakeProvider) -> type[BaseHTTPRequestHandler]:
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: Any) -> None:
            return

        def reply(self, status: int, payload: Any, content_type: str = "application/json") -> None:
            raw = payload.encode("utf-8") if isinstance(payload, str) else json.dumps(payload).encode("utf-8")
            try:
                self.send_response(status)
                self.send_header("Content-Type", content_type)
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)
            except OSError:
                pass

        def allowed(self) -> bool:
            if not owner.key or self.headers.get("Authorization") == "Bearer %s" % owner.key:
                return True
            sent = self.headers.get("Authorization", "")
            self.reply(401, {"error": {"message": "Incorrect API key provided: %s" % sent}})  # echoed, as some do
            return False

        def do_GET(self) -> None:
            owner.enter(self.path, {}, dict(self.headers))
            try:
                if "models" in owner.hang:
                    owner.wait_forever()
                elif self.path != "/v1/models":
                    self.reply(404, {"error": "not found"})
                elif owner.public_list or self.allowed():
                    if owner.list_body is not None:
                        self.reply(200, owner.list_body, "text/html")
                    else:
                        self.reply(owner.list_status, owner.model_list())
            finally:
                owner.leave()

        def do_POST(self) -> None:
            body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            owner.enter(self.path, body, dict(self.headers))
            try:
                if not self.allowed():
                    return
                model = owner.models.get(body.get("model", ""))
                if self.path not in ("/v1/chat/completions", "/v1/messages") or model is None:
                    self.reply(404, {"error": "not found"})
                elif self.path == "/v1/messages":
                    self.messages(model)
                else:
                    self.chat(body, model)
            finally:
                owner.leave()

        def messages(self, model: FakeModel) -> None:
            if "messages" in owner.hang:
                owner.wait_forever()
                return
            answer = {"type": "message", "role": "assistant", "content": [{"type": "text", "text": "OK"}]}
            self.reply(model.messages_status, answer if model.messages_status == 200 else {"error": "refused"})

        def chat(self, body: dict[str, Any], model: FakeModel) -> None:
            if "chat" in owner.hang or ("tools" in owner.hang and body.get("tools")):
                owner.wait_forever()
                return
            time.sleep(model.first_delay_s)
            status = model.tools_status if body.get("tools") else model.chat_status
            if status != 200:
                self.reply(status, {"error": "refused"})
                return
            if model.longest_answer is not None and body.get("max_tokens", 0) > model.longest_answer:
                self.reply(400, {"error": "max_tokens is too large"})
                return
            template = body.get("chat_template_kwargs") or {}
            off = body.get("reasoning_effort") == "none" or template.get("enable_thinking") is False
            if any(name in body for name in model.rejects) or (off and model.rejects_off):
                self.reply(400, {"error": "unsupported parameter"})
                return
            message, finish = owner.chat_message(body, model)
            if not body.get("stream"):
                self.reply(200, {"choices": [{"index": 0, "message": message, "finish_reason": finish}]})
                return
            events = [{"role": "assistant"}, {key: value for key, value in message.items() if key != "role"}]
            lines = ["data: %s\n\n" % json.dumps({"choices": [{"index": 0, "delta": delta}]}) for delta in events]
            self.reply(200, "".join(lines) + "data: [DONE]\n\n", "text/event-stream")

    return Handler
