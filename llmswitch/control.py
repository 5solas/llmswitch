"""The page at / and the addresses under /api that it and the `llm` command use."""

from __future__ import annotations

import asyncio
import json
import logging
import os
import time
from collections.abc import Awaitable, Callable, Collection, Mapping
from pathlib import Path
from typing import Any

from starlette.requests import Request
from starlette.responses import Response
from starlette.routing import BaseRoute, Route

from llmswitch import __version__, probe
from llmswitch.advice import FAIL, key_state, sendable
from llmswitch.check import SLOW_MS
from llmswitch.config import ROLES, TOOLS, Config, ModelSpec
from llmswitch.errors import ConfigError
from llmswitch.install import drift
from llmswitch.install.drift import Drift
from llmswitch.records import KEEP_RECENT
from llmswitch.relay import Relay
from llmswitch.serveradvice import chat_trouble

PAGE = Path(__file__).with_name("web") / "index.html"
MAX_BODY = 64 * 1024
SHOWN_RECENT = 100
SHOWN_PAIRS = 50
HOUR_S = 3600.0
LOOK_S = 10.0  # how long what was found in the settings of the tools is used again
# Claude Code has no name that stands for the review role.
PATHS = [(tool, role) for tool in TOOLS for role in ROLES if (tool, role) != ("claude", "review")]

logger = logging.getLogger(__name__)


def routes(relay: Relay) -> list[BaseRoute]:
    """What ``create_app`` mounts. Its guard already refuses requests with a foreign Host."""
    control = _Control(relay)
    writes = {
        "roles": control.set_role,
        "preset": control.use_preset,
        "limit": control.set_limit,
        "translation": control.set_translation,
        "measure": control.measure,
    }
    return [
        Route("/", _page),
        Route("/api/status", control.status),
        Route("/api/translations", control.translations),
        *(Route("/api/" + name, control.writing(change), methods=["POST"]) for name, change in writes.items()),
    ]


def suggested_preset(
    presets: Mapping[str, Mapping[str, str]], roles: Mapping[str, str], slow: Collection[str], failing: Collection[str]
) -> str | None:
    """When a slow model has a role: the preset without such a model that changes the fewest roles."""
    if not set(slow).intersection(roles.values()):
        return None
    avoided = {*slow, *failing}
    fitting = [name for name, preset in presets.items() if not avoided.intersection(preset.values())]
    return max(fitting, key=lambda name: sum(roles[role] == presets[name][role] for role in ROLES), default=None)


class _Refused(Exception):
    def __init__(self, status: int, message: str) -> None:
        super().__init__(message)
        self.status = status
        self.message = message


class _Control:
    def __init__(self, relay: Relay) -> None:
        self._relay = relay
        self._started = time.time()
        self._seen: dict[tuple[str, str], float] = {}  # when a tool last used a role
        self._looking = asyncio.Lock()
        self._found = Drift([], [])
        self._found_for: Config | None = None
        self._found_at = 0.0

    # ---- reading

    async def status(self, request: Request) -> Response:
        relay = self._relay
        relay.reload_if_changed()
        found = await self._drift(relay.cfg)
        cfg, state, now = relay.cfg, relay.state, time.monotonic()  # not before the wait: another request may reload
        recent = relay.records.recent(KEEP_RECENT)
        for record in reversed(recent):
            if record["role"]:
                self._seen[record["tool"], record["role"]] = record["ts"]
        running = relay.limiter.snapshot()
        models = []
        for name, spec in cfg.models.items():
            first_ms = relay.health.median_first_ms(name)
            models.append(
                {
                    "name": name,
                    "model_id": spec.model_id,
                    "provider": spec.provider.name,
                    "thinking": spec.thinking,
                    "context": spec.context,
                    "translate": state.translate[name],
                    "can_translate": name != cfg.translation.translator,
                    "parallel": state.parallel[name],
                    "running": running[name]["running"],
                    "waiting": running[name]["waiting"],
                    "cooling": relay.health.cooling(name, now),
                    "median_first_ms": first_ms,
                    "slow": first_ms is not None and first_ms > SLOW_MS,
                }
            )
        slow, cooling = (
            [name for name, model in zip(cfg.models, models, strict=True) if model[key]] for key in ("slow", "cooling")
        )
        return _json(
            {
                "version": __version__,
                "pid": os.getpid(),
                "started_ts": self._started,
                "config_path": str(relay.cfg_path),
                "config_problems": relay.config_problems,
                "roles": state.roles,
                "preset": state.preset,
                "preset_modified": state.modified(cfg),
                "presets": cfg.presets,
                "models": models,
                "roles_last_hour": relay.records.by_role(HOUR_S),
                "suggested_preset": suggested_preset(cfg.presets, state.roles, slow, cooling),
                "warnings": [*relay.config_problems, *_translation_warnings(recent), *found.warnings],
                "routes": found.routes,
                "seen": [
                    {"tool": tool, "role": role, "last_ts": self._seen.get((tool, role))}
                    for tool, role in dict.fromkeys([*PATHS, *self._seen])
                ],
                "recent": recent[:SHOWN_RECENT],
            }
        )

    async def translations(self, request: Request) -> Response:
        return _json({"pairs": self._relay.pairs.recent(SHOWN_PAIRS)})

    async def _drift(self, cfg: Config) -> Drift:
        """What is installed in the tools. Reading their files takes too long for every poll and for the event loop."""
        async with self._looking:
            if self._found_for is not cfg or time.monotonic() - self._found_at >= LOOK_S:
                try:
                    self._found = await asyncio.to_thread(drift.look, cfg)
                except Exception as exc:  # its text may quote a settings file
                    logger.warning("도구 설정을 살펴보지 못했습니다: %s", type(exc).__name__)
                    self._found = Drift([], [])
                self._found_for, self._found_at = cfg, time.monotonic()
            return self._found

    # ---- writing

    def writing(self, change: Callable[[dict[str, Any]], Awaitable[None]]) -> Callable[[Request], Awaitable[Response]]:
        """The handler that checks a request, makes the change and answers with the new status."""

        async def answer(request: Request) -> Response:
            try:
                # A web page elsewhere cannot send this header without the browser asking us first.
                if request.headers.get("x-llmswitch") != "1":
                    raise _Refused(403, "중계기 화면이나 llm 명령에서 온 요청만 받습니다.")
                values = await _read(request)
                self._relay.reload_if_changed()
                await change(values)
            except _Refused as exc:
                return _json({"error": exc.message}, exc.status)
            except ConfigError as exc:
                return _json({"error": str(exc)}, 400)
            return await self.status(request)

        return answer

    async def set_role(self, values: dict[str, Any]) -> None:
        self._relay.state.set_role(_value(values, "role", str), _value(values, "model", str))

    async def use_preset(self, values: dict[str, Any]) -> None:
        self._relay.state.use_preset(_value(values, "name", str))

    async def set_limit(self, values: dict[str, Any]) -> None:
        model, state = _value(values, "model", str), self._relay.state
        state.set_parallel(model, values.get("parallel", 0))  # which accepts whole numbers only
        self._relay.limiter.set_limit(model, state.parallel[model])

    async def set_translation(self, values: dict[str, Any]) -> None:
        self._relay.state.set_translate(_value(values, "model", str), _value(values, "on", bool))

    async def measure(self, values: dict[str, Any]) -> None:
        """Ask every model one short question, past the queue, and note when its answer begins."""
        cfg = self._relay.cfg
        troubles = await asyncio.gather(*(self._measure(cfg, spec) for spec in cfg.models.values()))
        if any(troubles):
            text = "다음 모델은 답하지 않아 시간을 재지 못했습니다. 자세한 내용은 llm check로 확인하세요.\n%s"
            raise _Refused(502, text % "\n".join(filter(None, troubles)))

    async def _measure(self, cfg: Config, spec: ModelSpec) -> str:
        """What went wrong in Korean, or ""."""
        key = spec.api_key()
        state = key_state(cfg, spec.provider, key)
        if state.status == FAIL:
            return "%s: %s" % (spec.name, state.detail)
        chat = await probe.ask(spec, sendable(key), cfg.first_output_timeout_s)
        if chat.problem:
            return "%s: %s" % (spec.name, chat_trouble(cfg, spec, chat).detail)
        self._relay.health.record(spec.name, True, chat.first_ms, time.monotonic())
        return ""


async def _page(request: Request) -> Response:
    headers = {"cache-control": "no-store", "content-security-policy": "frame-ancestors 'none'"}
    return Response(PAGE.read_bytes(), media_type="text/html", headers=headers)


async def _read(request: Request) -> dict[str, Any]:
    body = b""
    async for chunk in request.stream():
        body += chunk
        if len(body) > MAX_BODY:
            raise _Refused(413, "요청이 너무 큽니다.")
    try:
        values = json.loads(body)
    except ValueError, RecursionError:
        values = None
    if not isinstance(values, dict):
        raise _Refused(400, "요청 내용을 읽을 수 없습니다. JSON 형식이 아닙니다.")
    return values


def _value[T: (str, bool)](values: dict[str, Any], name: str, kind: type[T]) -> T:
    value = values.get(name)
    if not isinstance(value, kind):
        raise _Refused(400, "요청에 %s 값이 없거나 모양이 다릅니다." % name)
    return value


def _translation_warnings(recent: list[dict[str, Any]]) -> list[str]:
    """What went wrong with translations in the last hour."""
    start = time.time() - HOUR_S
    recent = [record for record in recent if record["ts"] >= start]
    failed = sum(record["input"] == "failed" for record in recent)
    left = sum(
        record["input"] != "failed" and (record["hangul_left"] or record["input"] == "hangul-left") for record in recent
    )
    answers = sum(record["answer"] == "failed" for record in recent)
    texts = (
        (
            failed,
            "최근 1시간에 영어로 바꾸지 못해 한국어 그대로 보낸 요청이 %d건 있습니다. llm check로 원인을 확인하세요.",
        ),
        (
            left,
            "최근 1시간에 영어로 바꾼 뒤에도 한국어가 남은 요청이 %d건 있습니다. llm translate --check로 번역을 확인하세요.",
        ),
        (answers, "최근 1시간에 답변을 한국어로 바꾸지 못한 요청이 %d건 있습니다. llm check로 원인을 확인하세요."),
    )
    return [text % count for count, text in texts if count]


def _json(data: dict[str, Any], status: int = 200) -> Response:
    # ASCII: half of a character pair, which a tool may have sent, could not be encoded as UTF-8.
    return Response(json.dumps(data), status, media_type="application/json", headers={"cache-control": "no-store"})
