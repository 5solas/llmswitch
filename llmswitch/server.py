"""The relay's web server: its addresses, who may use them, and the command that runs it."""

from __future__ import annotations

import argparse
import ipaddress
import json
import os
import sys
from collections.abc import AsyncGenerator, Sequence
from contextlib import asynccontextmanager, suppress
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import httpx
import uvicorn
from starlette.applications import Starlette
from starlette.datastructures import Headers
from starlette.middleware import Middleware
from starlette.requests import Request
from starlette.responses import Response
from starlette.routing import Route
from starlette.types import ASGIApp, Receive, Scope, Send

from llmswitch import __version__, control
from llmswitch.anthropic.count import count_tokens
from llmswitch.anthropic.dialect import ANTHROPIC
from llmswitch.config import HOST, PORT, TOOLS, Config, data_dir, default_config_path, load_config
from llmswitch.dialect import OPENAI, Dialect
from llmswitch.errors import ConfigError
from llmswitch.exchange import Exchange
from llmswitch.relay import Relay
from llmswitch.router import NAMES, told_context
from llmswitch.state import State

CLAUDE = "claude"  # the one tool that speaks the Messages API
OPENAI_TOOLS = tuple(tool for tool in TOOLS if tool != CLAUDE)
STOP_S = 5  # how long running answers may go on after Ctrl+C
IDLE_S = 75  # tools reuse their connections; closing them early makes the next request fail now and then


def create_app(cfg_path: Path, state: State, *, client: httpx.AsyncClient | None = None) -> Starlette:
    relay = Relay(cfg_path, state, client)

    @asynccontextmanager
    async def lifespan(app: Starlette) -> AsyncGenerator[None]:
        yield
        await relay.aclose()

    routes = [*control.routes(relay), Route("/health", _health)]
    for tool in OPENAI_TOOLS:
        routes.append(Route("/%s/v1/models" % tool, _models))
        routes.append(Route("/%s/v1/chat/completions" % tool, _Chat(relay, OPENAI, tool), methods=["POST"]))
    routes += [
        Route("/claude/v1/messages", _Chat(relay, ANTHROPIC, CLAUDE), methods=["POST"]),
        Route("/claude/v1/messages/count_tokens", _count, methods=["POST"]),
        Route("/claude/v1/models", _claude_models),
        Route("/claude/api/hello", _hello, methods=["HEAD"]),
    ]
    app = Starlette(
        routes=routes,
        middleware=[Middleware(_Guard)],
        exception_handlers={404: _not_found, 405: _wrong_method},
        lifespan=lifespan,
    )
    app.router.redirect_slashes = False
    app.state.relay = relay
    return app


class _Guard:
    """Keeps web pages in the user's browser away from the relay."""

    def __init__(self, app: ASGIApp) -> None:
        self._app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] == "http":
            headers = Headers(scope=scope)
            tool = scope["path"].split("/")[1:2]
            if not _is_loopback(headers.get("host", "")):
                refusal = _error(scope["path"], 403, "이 컴퓨터 안에서 온 요청만 받습니다.")
                return await refusal(scope, receive, send)
            if "origin" in headers and tool and tool[0] in TOOLS:
                refusal = _error(scope["path"], 403, "웹페이지에서 온 요청은 모델로 보내지 않습니다.")
                return await refusal(scope, receive, send)
        await self._app(scope, receive, send)


def _is_loopback(host: str) -> bool:
    try:
        name = urlsplit("//" + host).hostname or ""
        return name == "localhost" or ipaddress.ip_address(name).is_loopback
    except ValueError:
        return False


class _Chat:
    """The chat address of one tool. An ASGI app, because only that sees a tool hang up."""

    def __init__(self, relay: Relay, dialect: Dialect, tool: str) -> None:
        self._relay = relay
        self._dialect = dialect
        self._tool = tool

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        refusal = _not_json(scope)
        if refusal is not None:
            return await refusal(scope, receive, send)
        await Exchange(self._relay, self._dialect, self._tool, scope, receive, send).run()


def _not_json(scope: Scope) -> Response | None:
    kind = Headers(scope=scope).get("content-type", "").partition(";")[0].strip().lower()
    if kind == "application/json":
        return None
    return _error(scope["path"], 415, "content-type이 application/json인 요청만 받습니다.")


async def _count(request: Request) -> Response:
    return _not_json(request.scope) or await count_tokens(request)


def _lengths(cfg: Config, name: str) -> dict[str, int]:
    """Under the names that tools look for."""
    return dict.fromkeys(("context_length", "max_model_len"), told_context(cfg, name))


async def _models(request: Request) -> Response:
    relay: Relay = request.app.state.relay
    relay.reload_if_changed()
    entries = [
        {
            "id": name,
            "object": "model",
            "created": 0,
            "owned_by": "llmswitch",
            **_lengths(relay.cfg, name),
        }
        for name in NAMES(relay.cfg)
    ]
    return _json(200, {"object": "list", "data": entries})


async def _claude_models(request: Request) -> Response:
    relay: Relay = request.app.state.relay
    relay.reload_if_changed()
    names = NAMES(relay.cfg)
    entries = [
        {
            "type": "model",
            "id": name,
            "display_name": name,
            "created_at": "1970-01-01T00:00:00Z",
            **_lengths(relay.cfg, name),
        }
        for name in names
    ]
    return _json(200, {"data": entries, "has_more": False, "first_id": names[0], "last_id": names[-1]})


async def _hello(request: Request) -> Response:
    """Claude Code looks whether its server is there."""
    return Response()


async def _health(request: Request) -> Response:
    relay: Relay = request.app.state.relay
    return _json(
        200, {"app": "llmswitch", "version": __version__, "pid": os.getpid(), "config_path": str(relay.cfg_path)}
    )


async def _not_found(request: Request, exc: Exception) -> Response:
    return _error(
        request.url.path,
        404,
        "중계기에 없는 주소입니다. 도구 설정의 주소가 http://%s:%d/도구이름/v1인지 확인하세요." % (HOST, PORT),
    )


async def _wrong_method(request: Request, exc: Exception) -> Response:
    return _error(request.url.path, 405, "이 주소에서는 %s 요청을 받지 않습니다." % request.method)


def _json(status: int, data: dict[str, Any]) -> Response:
    return Response(json.dumps(data, ensure_ascii=False), status, media_type="application/json")


def _error(path: str, status: int, message: str) -> Response:
    """An error in the format of the tool that ``path`` belongs to."""
    dialect = ANTHROPIC if path.split("/")[1:2] == [CLAUDE] else OPENAI
    return Response(dialect.error(status, message), status, media_type="application/json")


def main(argv: Sequence[str] | None = None, *, port: int = PORT) -> int:
    """Run the relay until it is stopped."""
    parser = argparse.ArgumentParser(prog="python -m llmswitch.server", description="중계기를 이 창에서 실행합니다.")
    parser.add_argument("--config", type=Path, default=default_config_path(), help="config.toml의 위치")
    cfg_path = parser.parse_args(argv).config.absolute()
    try:
        cfg = load_config(cfg_path)
    except ConfigError as exc:
        print("\n".join(["설정 파일을 고친 뒤 다시 실행하세요.", *exc.problems]), file=sys.stderr)
        return 2
    app = create_app(cfg_path, State.load(data_dir() / "state.json", cfg))
    server = uvicorn.Server(
        uvicorn.Config(
            app,
            host=HOST,
            port=port,
            access_log=False,
            log_level="warning",
            server_header=False,
            timeout_keep_alive=IDLE_S,
            timeout_graceful_shutdown=STOP_S,
        )
    )
    try:
        with suppress(KeyboardInterrupt):  # raised again after a stop with Ctrl+C
            server.run()
    except SystemExit:  # uvicorn's way to say that it could not start
        pass
    if not server.started:
        print("포트 %d에서 중계기를 시작하지 못했습니다. 이미 실행 중인지 확인하세요." % port, file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
