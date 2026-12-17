"""Dependency-free fake OpenAI-compatible HTTP server for local tests.

Starts a threaded HTTP server on ``127.0.0.1`` with an ephemeral port and
responds to ``GET /v1/models`` and ``POST /v1/chat/completions`` according to
constructor options. Reusable by unit and end-to-end tests.
"""

from __future__ import annotations

import gzip as gzip_mod
import json
import threading
import time
import zlib
from collections.abc import Callable
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

DEFAULT_MODELS: list[dict[str, Any]] = [
    {"id": "nemotron-3.5-super-vl", "object": "model", "max_model_len": 131072},
    {"id": "gemma-4-26b", "object": "model", "max_model_len": 131072},
]


def _has_image_part(messages: Any) -> bool:
    if not isinstance(messages, list):
        return False
    for message in messages:
        if not isinstance(message, dict):
            continue
        content = message.get("content")
        if isinstance(content, list):
            for part in content:
                if isinstance(part, dict) and part.get("type") == "image_url":
                    return True
    return False


def _first_tool_info(tools: Any) -> tuple:
    if isinstance(tools, list) and tools and isinstance(tools[0], dict):
        func = tools[0].get("function")
        if isinstance(func, dict):
            name = func.get("name") or "tool"
            params = func.get("parameters")
            props = params.get("properties") if isinstance(params, dict) else None
            if isinstance(props, dict) and props:
                args = {key: 1 for key in props}
            else:
                args = {}
            return str(name), args
    return "tool", {}


class FakeOpenAIServer:
    """Context manager running a configurable fake OpenAI server on 127.0.0.1."""

    def __init__(
        self,
        *,
        models: list[dict[str, Any]] | None = None,
        require_key: str = "",
        tool_mode: str = "structured",
        thinking: str = "toggle",
        image_ok: bool = True,
        fail_status: int | None = None,
        reasoning_field: str = "reasoning",
        chat_content: str | None = "OK",
        non_json_body: str | None = None,
        delay_s: float = 0.0,
        chat_stream: list[dict[str, Any]] | Callable[[dict[str, Any]], list[dict[str, Any]]] | None = None,
        first_chunk_delay: float = 0.0,
        chunk_delay: float = 0.0,
        responder: Callable[[dict[str, Any]], dict[str, Any] | list[dict[str, Any]]] | None = None,
        gzip: bool = False,
        drop_after: int | None = None,
        error_event_after: int | None = None,
        status: int = 200,
        reject_dual_reasoning: bool = False,
        reject_any_reasoning: bool = False,
    ) -> None:
        self.reject_dual_reasoning = reject_dual_reasoning
        self.reject_any_reasoning = reject_any_reasoning
        self.models: list[dict[str, Any]] = (
            [dict(entry) for entry in DEFAULT_MODELS] if models is None else [dict(entry) for entry in models]
        )
        self.require_key = require_key or ""
        self.tool_mode = tool_mode
        self.thinking = thinking
        self.image_ok = image_ok
        self.fail_status = fail_status
        self.reasoning_field = reasoning_field
        self.chat_content = chat_content
        self.non_json_body = non_json_body
        self.delay_s = delay_s
        self.chat_stream = chat_stream
        self.first_chunk_delay = first_chunk_delay
        self.chunk_delay = chunk_delay
        self.responder = responder
        self.gzip = gzip
        self.drop_after = drop_after
        self.error_event_after = error_event_after
        self.status = status

        self.requests: list[dict[str, Any]] = []
        self.request_headers: list[dict[str, str]] = []
        self.headers_seen: list[dict[str, str]] = self.request_headers
        self.stream_closed = threading.Event()
        self._lock = threading.Lock()
        self._server: ThreadingHTTPServer | None = None
        self._thread: threading.Thread | None = None
        self.port: int = 0
        self.base_url: str = ""

    def _replay_error(self, messages: Any) -> str:
        """Return an error message when an assistant message carries rejected reasoning fields."""
        if not isinstance(messages, list):
            return ""
        for message in messages:
            if not isinstance(message, dict) or message.get("role") != "assistant":
                continue
            has_both = "reasoning" in message and "reasoning_content" in message
            has_any = "reasoning" in message or "reasoning_content" in message
            if self.reject_dual_reasoning and has_both:
                return "Failed to deserialize the JSON body: duplicate field reasoning_content"
            if self.reject_any_reasoning and has_any:
                return "unknown field in assistant message"
        return ""

    def start(self) -> FakeOpenAIServer:
        """Start listening on an ephemeral port on 127.0.0.1."""
        owner = self

        class _Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, format: str, *args: Any) -> None:
                return

            def _send_json(self, status: int, payload: Any, *, allow_gzip: bool = False) -> None:
                raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
                compressed = gzip_mod.compress(raw) if (allow_gzip and owner.gzip) else raw
                try:
                    self.send_response(status)
                    self.send_header("Content-Type", "application/json")
                    if allow_gzip and owner.gzip:
                        self.send_header("Content-Encoding", "gzip")
                    self.send_header("Content-Length", str(len(compressed)))
                    self.send_header("Connection", "close")
                    self.end_headers()
                    self.wfile.write(compressed)
                except OSError:
                    pass

            def _send_raw(self, status: int, body: str, content_type: str = "text/plain") -> None:
                raw = body.encode("utf-8")
                try:
                    self.send_response(status)
                    self.send_header("Content-Type", content_type)
                    self.send_header("Content-Length", str(len(raw)))
                    self.send_header("Connection", "close")
                    self.end_headers()
                    self.wfile.write(raw)
                except OSError:
                    pass

            def _send_stream(self, status: int, chunks: list[dict[str, Any]]) -> None:
                compressor = zlib.compressobj(wbits=16 + zlib.MAX_WBITS) if owner.gzip else None

                def write_chunk(payload: bytes) -> bool:
                    wire_bytes = (
                        compressor.compress(payload) + compressor.flush(zlib.Z_SYNC_FLUSH)
                        if compressor is not None
                        else payload
                    )
                    if not wire_bytes:
                        return True
                    frame = ("%x\r\n" % len(wire_bytes)).encode("ascii") + wire_bytes + b"\r\n"
                    try:
                        self.wfile.write(frame)
                        self.wfile.flush()
                    except OSError:
                        owner.stream_closed.set()
                        self.close_connection = True
                        return False
                    return True

                def finish_stream() -> None:
                    try:
                        if compressor is not None:
                            tail = compressor.flush(zlib.Z_FINISH)
                            if tail:
                                self.wfile.write(("%x\r\n" % len(tail)).encode("ascii") + tail + b"\r\n")
                        self.wfile.write(b"0\r\n\r\n")
                        self.wfile.flush()
                    except OSError:
                        owner.stream_closed.set()
                    finally:
                        self.close_connection = True

                try:
                    self.send_response(status)
                    self.send_header("Content-Type", "text/event-stream; charset=utf-8")
                    self.send_header("Cache-Control", "no-cache")
                    self.send_header("Transfer-Encoding", "chunked")
                    if owner.gzip:
                        self.send_header("Content-Encoding", "gzip")
                    self.send_header("Connection", "close")
                    self.end_headers()
                    self.wfile.flush()
                except OSError:
                    owner.stream_closed.set()
                    self.close_connection = True
                    return

                if owner.first_chunk_delay > 0:
                    time.sleep(owner.first_chunk_delay)

                if owner.drop_after == 0:
                    self.close_connection = True
                    return
                if owner.error_event_after == 0:
                    error_line = (
                        b"data: "
                        + json.dumps(
                            {"error": {"message": "upstream stream error", "type": "server_error"}},
                            ensure_ascii=False,
                        ).encode("utf-8")
                        + b"\n\n"
                    )
                    if write_chunk(error_line):
                        finish_stream()
                    return

                sent_count = 0
                for index, chunk in enumerate(chunks):
                    if index > 0 and owner.chunk_delay > 0:
                        time.sleep(owner.chunk_delay)
                    sse_bytes = b"data: " + json.dumps(chunk, ensure_ascii=False).encode("utf-8") + b"\n\n"
                    if not write_chunk(sse_bytes):
                        return
                    sent_count += 1
                    if owner.drop_after is not None and sent_count == owner.drop_after:
                        # Drop TCP connection without sending [DONE] or the terminating chunked 0-frame.
                        self.close_connection = True
                        return
                    if owner.error_event_after is not None and sent_count == owner.error_event_after:
                        error_line = (
                            b"data: "
                            + json.dumps(
                                {"error": {"message": "upstream stream error", "type": "server_error"}},
                                ensure_ascii=False,
                            ).encode("utf-8")
                            + b"\n\n"
                        )
                        if write_chunk(error_line):
                            finish_stream()
                        return

                if write_chunk(b"data: [DONE]\n\n"):
                    finish_stream()

            def _preflight(self) -> bool:
                with owner._lock:
                    owner.request_headers.append({k.lower(): v for k, v in self.headers.items()})
                if owner.delay_s > 0:
                    time.sleep(owner.delay_s)
                if owner.require_key:
                    auth = self.headers.get("Authorization", "")
                    if auth != "Bearer %s" % owner.require_key:
                        self._send_json(401, {"error": {"message": "unauthorized"}})
                        return False
                if owner.fail_status is not None:
                    self._send_json(owner.fail_status, {"error": {"message": "forced error %d" % owner.fail_status}})
                    return False
                if owner.non_json_body is not None:
                    self._send_raw(200, owner.non_json_body)
                    return False
                return True

            def do_GET(self) -> None:
                if not self._preflight():
                    return
                if self.path == "/v1/models":
                    self._send_json(200, {"object": "list", "data": owner.models}, allow_gzip=True)
                    return
                self._send_json(404, {"error": {"message": "not found"}})

            def do_POST(self) -> None:
                length = int(self.headers.get("Content-Length", "0") or "0")
                raw = self.rfile.read(length) if length > 0 else b""
                if not self._preflight():
                    return
                if self.path != "/v1/chat/completions":
                    self._send_json(404, {"error": {"message": "not found"}})
                    return
                try:
                    body = json.loads(raw.decode("utf-8"))
                except ValueError:
                    self._send_json(400, {"error": {"message": "invalid JSON body"}})
                    return
                with owner._lock:
                    owner.requests.append(body)

                replay_error = owner._replay_error(body.get("messages")) if isinstance(body, dict) else None
                if replay_error:
                    self._send_json(400, {"error": {"message": replay_error}})
                    return

                if owner.responder is not None:
                    response_value = owner.responder(body)
                    if isinstance(response_value, list):
                        self._send_stream(owner.status, response_value)
                        return
                    if isinstance(response_value, dict):
                        self._send_json(response_value.pop("_status", owner.status), response_value, allow_gzip=True)
                        return

                if owner.chat_stream is not None and body.get("stream") is not False:
                    if isinstance(owner.chat_stream, list):
                        chunks = list(owner.chat_stream)
                    else:
                        chunks = owner.chat_stream(body)
                    self._send_stream(owner.status, chunks)
                    return

                if owner.status >= 400:
                    self._send_json(
                        owner.status,
                        {"error": {"message": "forced status %d" % owner.status}},
                        allow_gzip=True,
                    )
                    return

                if _has_image_part(body.get("messages")):
                    if not owner.image_ok:
                        self._send_json(400, {"error": {"message": "image input rejected"}})
                        return
                    message: dict[str, Any] = {"role": "assistant", "content": "A tiny white image."}
                elif body.get("tools"):
                    tool_name, tool_args = _first_tool_info(body.get("tools"))
                    if owner.tool_mode == "structured":
                        message = {
                            "role": "assistant",
                            "content": None,
                            "tool_calls": [
                                {
                                    "id": "call_fake_1",
                                    "type": "function",
                                    "function": {
                                        "name": tool_name,
                                        "arguments": json.dumps(tool_args),
                                    },
                                }
                            ],
                        }
                    elif owner.tool_mode == "text":
                        message = {
                            "role": "assistant",
                            "content": '<tool_call>{"name": "%s", "arguments": %s}</tool_call>'
                            % (tool_name, json.dumps(tool_args)),
                        }
                    else:
                        message = {
                            "role": "assistant",
                            "content": "No tool was called.",
                        }
                else:
                    message = {"role": "assistant", "content": owner.chat_content}
                    kwargs = body.get("chat_template_kwargs")
                    enable_thinking = kwargs.get("enable_thinking") if isinstance(kwargs, dict) else None
                    if owner.thinking == "toggle":
                        if enable_thinking is True:
                            message[owner.reasoning_field] = "Thinking step by step."
                    elif owner.thinking == "always":
                        message[owner.reasoning_field] = "Always thinking."

                self._send_json(
                    owner.status,
                    {
                        "id": "chatcmpl-fake",
                        "object": "chat.completion",
                        "model": body.get("model", ""),
                        "choices": [{"index": 0, "message": message, "finish_reason": "stop"}],
                    },
                    allow_gzip=True,
                )

        class _QuietThreadingServer(ThreadingHTTPServer):
            daemon_threads = True

        self._server = _QuietThreadingServer(("127.0.0.1", 0), _Handler)
        self.port = self._server.server_address[1]
        self.base_url = "http://127.0.0.1:%d/v1" % self.port
        self._thread = threading.Thread(
            target=self._server.serve_forever,
            kwargs={"poll_interval": 0.02},
            daemon=True,
        )
        self._thread.start()
        return self

    def close(self) -> None:
        """Stop the server and join its thread."""
        if self._server is not None:
            self._server.shutdown()
            self._server.server_close()
            self._server = None
        if self._thread is not None:
            self._thread.join(timeout=5)
            self._thread = None

    def __enter__(self) -> FakeOpenAIServer:
        return self.start()

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        self.close()
