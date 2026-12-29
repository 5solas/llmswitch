"""The page at / and the addresses under /api that it and the `llm` command use."""

from __future__ import annotations

import asyncio
import json
import logging
import os
import time
from collections import Counter
from collections.abc import Awaitable, Callable, Collection, Mapping
from pathlib import Path
from typing import Any

from starlette.requests import Request
from starlette.responses import Response
from starlette.routing import BaseRoute, Route

from llmswitch import __version__, probe
from llmswitch.advice import FAIL, bare, fitting_presets, key_state, sendable, short_roles, slow_roles
from llmswitch.check import SLOW_MS
from llmswitch.config import COMPACT, LONG_OUTPUT, ROLES, TOOLS, Config, ModelSpec, role_mates
from llmswitch.errors import ConfigError
from llmswitch.install import drift
from llmswitch.install.drift import Drift
from llmswitch.records import Cut
from llmswitch.relay import Relay
from llmswitch.serveradvice import chat_trouble

PAGE = Path(__file__).with_name("web") / "index.html"
MAX_BODY = 64 * 1024
SHOWN_RECENT = 100
SHOWN_PAIRS = 50
HOUR_S = 3600.0
LOOK_S = 10.0  # how long what was found in the settings of the tools is used again
NOT_LOOKED = "도구 설정을 살펴보지 못해 중계기를 거치는지 알 수 없습니다. 명령 창에서 llm check를 실행해 확인하세요."
# Claude Code has no name that stands for the review role, and shortens a conversation with the model in use.
UNUSED = (("claude", "review"), ("claude", COMPACT))
PATHS = [(tool, role) for tool in TOOLS for role in ROLES if (tool, role) not in UNUSED]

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
    """When a slow model holds up a role: the preset without such a model that changes the fewest roles."""
    if not slow_roles(roles, slow):
        return None
    fitting = fitting_presets(presets, slow, failing)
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
        seen = relay.records.last_used()
        running = relay.limiter.snapshot()
        models = []
        for name, spec in cfg.models.items():
            first_ms = relay.health.median_first_ms(name, now)
            speed = relay.health.median_speed(name, now)
            models.append(
                {
                    "name": name,
                    "model_id": spec.model_id,
                    "provider": spec.provider.name,
                    "roles": [role for role in ROLES if spec.may_have(role)],
                    "thinking": spec.thinking,
                    "context": spec.context,
                    "translate": state.translate[name],
                    "can_translate": name != cfg.translation.translator,
                    "parallel": state.parallel[name],
                    "running": running[name]["running"],
                    "waiting": running[name]["waiting"]
                    + (relay.translation.waiting if name == cfg.translation.translator else 0),
                    "cooling": relay.health.cooling(name, now),
                    "median_first_ms": first_ms,
                    "slow": first_ms is not None and first_ms > SLOW_MS,
                    "tokens_per_s": None if speed is None else round(speed, 1),
                }
            )
        short = short_roles(cfg, state.roles)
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
                "short_roles": short,
                "preset": state.preset,
                "preset_modified": state.modified(cfg),
                "presets": cfg.presets,
                "models": models,
                "roles_last_hour": relay.records.by_role(HOUR_S),
                "suggested_preset": suggested_preset(cfg.presets, state.roles, slow, cooling),
                "warnings": [
                    *relay.config_problems,
                    *_translation_warnings(relay.records.translation_trouble(HOUR_S)),
                    *_cut_warnings(cfg, relay.records.cut_answers(HOUR_S)),
                    *short.values(),
                    *found.warnings,
                ],
                "routes": found.routes,
                "seen": [
                    {"tool": tool, "role": role, "last_ts": seen.get((tool, role))}
                    for tool, role in dict.fromkeys([*PATHS, *seen])
                ],
                "recent": relay.records.recent(SHOWN_RECENT),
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
                    self._found = Drift([], [NOT_LOOKED])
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


def _translation_warnings(trouble: dict[str, int]) -> list[str]:
    """What went wrong with translations in the last hour, see ``Records.translation_trouble``."""
    texts = (
        (
            trouble["failed"],
            "최근 1시간에 영어로 바꾸지 못해 한국어 그대로 보낸 요청이 %d건 있습니다. llm check로 원인을 확인하세요.",
        ),
        (
            trouble["left"],
            "최근 1시간에 영어로 바꾼 뒤에도 한국어가 남은 요청이 %d건 있습니다. llm translate --check로 번역을 확인하세요.",
        ),
        (
            trouble["answer"],
            "최근 1시간에 답변을 한국어로 바꾸지 못한 요청이 %d건 있습니다. llm check로 원인을 확인하세요.",
        ),
    )
    return [text % count for count, text in texts if count]


def _cut_warnings(cfg: Config, cuts: dict[Cut, int]) -> list[str]:
    """What to do about the answers that were too long in the last hour, see ``Records.cut_answers``."""
    counts: Counter[tuple[str, str]] = Counter()
    for cut, count in cuts.items():
        spec = cfg.models.get(cut.model)
        if spec is not None and cut.output == spec.output:  # else config.toml was changed since
            counts[cut.model, _cut_advice(cfg, spec, cut.limit)] += count
    text = (
        "최근 1시간에 %s 모델의 답이 최대 길이에서 잘린 요청이 %d건 있습니다. 도구가 일을 끝내지 못할 수 있습니다. %s"
    )
    return [text % (name, count, advice) for (name, advice), count in counts.items()]


def _cut_advice(cfg: Config, spec: ModelSpec, limit: int) -> str:
    """How to get longer answers from ``spec``, whose answer was cut after ``limit`` tokens; 0: the request had none."""
    if not limit:
        return (
            "이 요청에는 길이 제한이 없었으므로 모델 서버가 정한 길이에서 잘린 것입니다."
            " 일을 더 작게 나누어 맡기고, 답의 최대 길이를 늘릴 수 있는지 서버 담당자에게 물어보세요."
        )
    mates = role_mates(cfg, spec.name)
    again = "llm check로 확인하고, llm install을 실행한 뒤 도구를 모두 닫았다가 여세요."
    if limit < spec.output:
        text = "config.toml의 output은 %d인데 도구가 %d까지만 요청했습니다. " % (spec.output, limit)
        short = [mate for mate in mates if mate.output < spec.output]
        return text + (_set_output(short, spec.output) + again if short else again)
    room = min(mate.context for mate in mates) // 6  # as in fitting_output
    longer = min(room, max(LONG_OUTPUT, 2 * spec.output))
    if longer <= spec.output:
        text = "지금 output(%d)은 이 모델의 입력 길이에 견주어 이미 깁니다. 늘리지 말고 일을 더 작게 나누어 맡기세요."
        return text % spec.output
    return _set_output([mate for mate in mates if mate.output < longer], longer) + again


def _set_output(specs: list[ModelSpec], output: int) -> str:
    tables = ", ".join("[models.%s]" % bare(spec.name) for spec in specs)
    each = " 각각" if len(specs) > 1 else ""
    return "config.toml의 %s 묶음에%s output = %d 줄을 넣거나 고치고 저장하세요. 그다음 " % (tables, each, output)


def _json(data: dict[str, Any], status: int = 200) -> Response:
    # ASCII: half of a character pair, which a tool may have sent, could not be encoded as UTF-8.
    return Response(json.dumps(data), status, media_type="application/json", headers={"cache-control": "no-store"})
