"""What the live tests see of a relay: GET /api/status as in docs/contracts.md, and streaming chat answers."""

from __future__ import annotations

import json
import re
import threading
import time
from collections import Counter
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

ROLES = {"lead": "nemotron", "build": "nemotron", "quick": "gemma", "review": "inkling", "compact": "nemotron"}
CANARY_RE = re.compile(r"LLMSWITCH-TEST-[0-9a-f]+")


class FakeRelay:
    def __init__(self) -> None:
        self.roles = dict(ROLES)
        self.translate = {"nemotron": True, "gemma": False, "inkling": False}
        self.slots = dict.fromkeys(self.translate, 24)  # requests a model serves at once
        self.delay_s = 0.0  # until the first output
        self.hold_until = 0  # no answer starts before this many questions have arrived
        self.slow: dict[str, float] = {}  # model -> its own delay_s
        self.fallback: dict[str, str] = {}  # model -> the model that answers instead
        self.broken: dict[str, str] = {}  # model -> "503" | "cut" | "silent" | "endless"
        self.status_code = 200  # of /api/status
        self.asked: list[dict[str, Any]] = []  # bodies of the chat requests
        self.records: list[dict[str, Any]] = []
        self.most_at_once = 0
        self.address = ""
        self._running: Counter[str] = Counter()
        self._lock = threading.Condition()
        self._closing = threading.Event()

    def __enter__(self) -> FakeRelay:
        self._server = _Server(("127.0.0.1", 0), _handler(self))
        self.address = "http://127.0.0.1:%d" % self._server.server_address[1]
        threading.Thread(target=self._server.serve_forever, args=(0.005,), daemon=True).start()
        return self

    def __exit__(self, *exc: object) -> None:
        self._closing.set()
        with self._lock:
            self._lock.notify_all()
        self._server.shutdown()
        self._server.server_close()

    def record(self, tool: str, role: str | None, text: str, **fields: Any) -> None:
        """Add a finished request whose body held ``text``."""
        model = self.roles.get(role or "", "nemotron")
        canaries = CANARY_RE.findall(text)
        entry = {
            "ts": time.time(),
            "id": "x",
            "tool": tool,
            "requested": role or model,
            "role": role,
            "model": model,
            "upstream_model": "org/" + model,
            "fallback_from": None,
            "status": 200,
            "error": "",
            "wait_ms": 0,
            "first_ms": 5,
            "total_ms": 9,
            "out_tokens": 1,
            "answer": "",
            "hangul_left": False,
            "skipped": 0,
            "history_uncached": 0,
            "canary": canaries[-1] if canaries else "",
        } | fields
        entry.setdefault("input", "translated" if self.translate.get(entry["model"]) else "model-off")
        with self._lock:
            self.records.insert(0, entry)

    def status(self) -> dict[str, Any]:
        with self._lock:
            models = [
                {"name": name, "translate": on, "running": self._running[name], "waiting": 0}
                for name, on in self.translate.items()
            ]
            return {"version": "0.1.0", "roles": self.roles, "models": models, "recent": self.records[:100]}

    def chat(self, body: dict[str, Any], send: Any) -> None:
        """Serve one streaming question like the relay: wait for a slot, answer, record."""
        arrived = time.monotonic()
        role, text = body["model"], body["messages"][-1]["content"]
        assigned = self.roles[role]
        model = self.fallback.get(assigned, assigned)
        with self._lock:
            self.asked.append(body)
            self._lock.notify_all()
            self._lock.wait_for(lambda: self._running[model] < self.slots[model])
            self._running[model] += 1
            self.most_at_once = max(self.most_at_once, self._running.total())
        fields: dict[str, Any] = {
            "wait_ms": int((time.monotonic() - arrived) * 1000),
            "fallback_from": assigned if model != assigned else None,
            "model": model,
        }
        try:
            with self._lock:
                if not self._lock.wait_for(
                    lambda: len(self.asked) >= self.hold_until or self._closing.is_set(), timeout=5
                ):
                    self.hold_until = 0  # the questions are not sent together: no later one waits again
            self._closing.wait(self.slow.get(model, self.delay_s))
            self._answer(model, fields, send)
        finally:
            with self._lock:
                self._running[model] -= 1
                self._lock.notify_all()
            self.record("omo", role, text, **fields)

    def _answer(self, model: str, fields: dict[str, Any], send: Any) -> None:
        trouble = self.broken.get(model)
        if trouble == "503":
            fields |= {"status": 503, "error": "%s 모델의 서버가 오류 503번으로 답했습니다." % model}
            send(503, b'{"error": {"message": "upstream said sk-very-secret-value"}}')
        elif trouble == "cut":
            fields["error"] = "답이 나오던 도중 모델 서버와 연결이 끊겼습니다. 다시 시도하세요."
            send(200, _event(_delta("서")), _event({"error": {"message": "x", "code": 502}}))
        elif trouble == "silent":
            send(200, b"data: [DONE]\n\n")
        elif trouble == "endless":
            fields["error"] = "답이 끝나기 전에 도구가 연결을 끊었습니다."
            while not self._closing.wait(0.05) and send(200, b": keep-alive\n\n"):
                pass
        else:
            send(200, _event(_delta("서울")), _event(_delta("", finish_reason="stop")), b"data: [DONE]\n\n")


def _delta(text: str, **fields: Any) -> dict[str, Any]:
    return {"choices": [{"index": 0, "delta": {"content": text}, **fields}]}


def _event(data: dict[str, Any]) -> bytes:
    return b"data: %s\n\n" % json.dumps(data).encode()


class _Server(ThreadingHTTPServer):
    daemon_threads = True
    request_queue_size = 256  # the default of 5 refuses some of many connections at once


def _handler(owner: FakeRelay) -> type[BaseHTTPRequestHandler]:
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: Any) -> None:
            return

        def send(self, status: int, *parts: bytes) -> bool:
            """False when the caller has left. The body ends with the connection, so parts can go out one by one."""
            try:
                self.send_response(status)
                self.end_headers()
                for part in parts:
                    self.wfile.write(part)
                    self.wfile.flush()
                return True
            except OSError:
                return False

        def do_GET(self) -> None:
            assert self.path == "/api/status", self.path
            self.send(owner.status_code, json.dumps(owner.status()).encode())

        def do_POST(self) -> None:
            assert self.path == "/omo/v1/chat/completions", self.path
            owner.chat(json.loads(self.rfile.read(int(self.headers["Content-Length"]))), self.send)

    return Handler
