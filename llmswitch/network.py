"""The way to a model server: proxy and certificate settings of this computer, and requests that can be cancelled.

A proxy counts only when an environment variable names it, as in the relay. Python would also take the one from the
Windows settings, but without the exceptions listed there, and only until any proxy variable is set, even NO_PROXY.

Only names of environment variables leave this module. A proxy address may hold a password.
"""

from __future__ import annotations

import asyncio
import importlib.util
import ipaddress
import os
import sys
import urllib.request
from collections.abc import Coroutine
from typing import Any
from urllib.parse import urlsplit
from urllib.request import getproxies_environment

import httpx

from llmswitch.config import Provider

# httpcore tries to import this optional module many times for every request. Python does not remember a failed search,
# and each one reads the disk while all other requests wait: 0.3 s for 48 requests at once. None means "not there".
if "sniffio" not in sys.modules and importlib.util.find_spec("sniffio") is None:
    sys.modules["sniffio"] = None  # ty: ignore[invalid-assignment]


class UnusableSetting(httpx.TransportError):
    """``setting`` holds something no client can be made with. Raised by the first request."""

    def __init__(self, setting: str) -> None:
        super().__init__("%s cannot be used" % setting)
        self.setting = setting


_cleaning: set[asyncio.Task[None]] = set()  # the event loop itself would forget running tasks


async def send(client: httpx.AsyncClient, request: httpx.Request, *, stream: bool = False) -> httpx.Response:
    """``client.send()`` that returns at once when it is cancelled and still leaves nothing in the connection pool.

    httpx keeps a connection as busy for ever when a cancellation strikes between its opening and its first use, or
    while it is being given back. So the sending runs in a task of its own, which is stopped once and never then.
    A streamed response has its body already when the status is an error.
    """
    steps = _Steps()
    request.extensions = {**request.extensions, "trace": steps}
    task = asyncio.create_task(_send(client, request, stream))
    try:
        await asyncio.wait({task})
    except asyncio.CancelledError:
        steps.stop(task)
        _in_background(_close_unwanted(task))
        raise
    return task.result()


def release(response: httpx.Response, reading: asyncio.Task[None], linger_s: float = 0.0) -> None:
    """Close a streamed response of ``send`` that ``reading`` reads from, in the background.

    A complete answer may get ``linger_s`` for its last bytes: only then can its connection be used again.
    """
    _in_background(_close(response, reading, linger_s))


class _Steps:
    """Follows one request through httpx, which calls this before and after every step (its "trace" extension)."""

    def __init__(self) -> None:
        self._delicate = False  # httpx could not clean up after a cancellation right now
        self._stopped = False

    async def __call__(self, step: str, info: dict[str, Any]) -> None:
        if step.endswith(("connect_tcp.complete", "start_tls.started", "response_closed.started")):
            self._delicate = True
        elif step.endswith("send_request_headers.started"):
            self._delicate = False
            if self._stopped:
                raise asyncio.CancelledError

    def stop(self, task: asyncio.Task[Any]) -> None:
        """Cancel the task that runs the request, now or at the next good moment. Giving back ends by itself."""
        if self._delicate:
            self._stopped = True
        else:
            task.cancel()


async def _send(client: httpx.AsyncClient, request: httpx.Request, stream: bool) -> httpx.Response:
    response = await client.send(request, stream=stream)
    if stream and not response.is_success:
        try:
            await response.aread()
        finally:
            await response.aclose()
    return response


async def _close_unwanted(task: asyncio.Task[httpx.Response]) -> None:
    await asyncio.wait({task})
    if not task.cancelled() and task.exception() is None:
        await task.result().aclose()


async def _close(response: httpx.Response, reading: asyncio.Task[None], linger_s: float) -> None:
    await asyncio.wait({reading}, timeout=linger_s)
    response.request.extensions["trace"].stop(reading)
    await asyncio.wait({reading})
    await response.aclose()


def _in_background(work: Coroutine[Any, Any, None]) -> None:
    task = asyncio.create_task(work)
    _cleaning.add(task)
    task.add_done_callback(_cleaning.discard)


class _Unusable(httpx.AsyncBaseTransport):
    """Fails every request, except those that go around the proxies anyway: they are sent over ``direct``."""

    def __init__(self, setting: str, direct: httpx.AsyncHTTPTransport | None = None) -> None:
        self._setting = setting
        self._direct = direct

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        # A broken NO_PROXY does not tell which servers these are, apart from those on this computer.
        around = _is_local(url) if self._setting == "NO_PROXY" else _goes_around(url, getproxies_environment())
        if self._direct and around:
            return await self._direct.handle_async_request(request)
        raise UnusableSetting(self._setting)

    async def aclose(self) -> None:
        if self._direct:
            await self._direct.aclose()


def shared_client(**options: Any) -> httpx.AsyncClient:
    """``httpx.AsyncClient(**options)``, also when a proxy variable holds something httpx cannot use.

    httpx would raise, for example for ALL_PROXY=socks5://... Here the requests fail with ``UnusableSetting``, like a
    failed connection, and servers that go around the proxies still work.
    """
    try:
        return httpx.AsyncClient(**options)
    except ImportError, ValueError, httpx.InvalidURL:
        kept = {name: value for name, value in options.items() if name in ("verify", "limits")}
        options["transport"] = _Unusable(_broken_proxy_setting(), httpx.AsyncHTTPTransport(**kept))
        options["mounts"] = None
        options["trust_env"] = False
        return httpx.AsyncClient(**options)


def open_client(provider: Provider) -> httpx.AsyncClient:
    """A client for one provider. The proxy variables apply, but never to a server on this computer.

    With settings httpx cannot use, requests fail with ``UnusableSetting``, like a failed connection.
    """
    url = provider.base_url
    try:
        # trust_env=False would also drop SSL_CERT_FILE. For http too, because the relay has one client for all servers
        # and cannot start when the file is missing.
        verify = httpx.create_ssl_context()
        # Without any proxy variable httpx would use the proxy of the Windows settings.
        trust_env = bool(getproxies_environment()) and not _is_local(url)
        return shared_client(verify=verify, trust_env=trust_env, timeout=None)
    except OSError:  # the certificates are the only file it reads
        setting = "SSL_CERT_FILE" if os.environ.get("SSL_CERT_FILE") else "SSL_CERT_DIR"
    return httpx.AsyncClient(transport=_Unusable(setting), trust_env=False)


def proxy_setting(url: str) -> str:
    """The environment variable whose proxy calls to ``url`` go through, or "" when they go straight there."""
    proxies = getproxies_environment()
    scheme = next((scheme for scheme in (urlsplit(url).scheme, "all") if proxies.get(scheme)), "")
    return "" if not scheme or _goes_around(url, proxies) else _variable(scheme)


def unsaved_proxies(url: str) -> list[str]:
    """The variables to save before calls to ``url`` can use the proxy of the Windows settings; [] if it has none.

    Also [] when a variable already decides about ``url``. All missing ones are named, not only the one for ``url``,
    because other Python programs stop looking at the Windows settings as soon as one variable exists.
    """
    proxies = getproxies_environment()
    scheme = urlsplit(url).scheme
    windows = getattr(urllib.request, "getproxies_registry", dict)()  # exists only on Windows
    if not windows.get(scheme) or proxies.get(scheme) or proxies.get("all") or _goes_around(url, proxies):
        return []
    return [_variable(name) for name in ("http", "https") if windows.get(name) and not proxies.get(name)]


def _goes_around(url: str, proxies: dict[str, str]) -> bool:
    """Whether ``url`` is on this computer or an exception in NO_PROXY."""
    if _is_local(url):
        return True
    parts = urlsplit(url)
    hosts = ["." + (parts.hostname or ""), "." + parts.netloc]  # an entry may name the port too
    names = [entry.strip().lstrip(".") for entry in proxies.get("no", "").lower().split(",")]
    return any(name == "*" or (name and any(host.endswith("." + name) for host in hosts)) for name in names)


def _is_local(url: str) -> bool:
    host = urlsplit(url).hostname or ""
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return host == "localhost"


def _variable(scheme: str) -> str:
    return "%s_PROXY" % scheme.upper()


def _broken_proxy_setting() -> str:
    """Which of the proxy settings makes httpx fail, found by trying each alone."""
    proxies = getproxies_environment()
    for scheme in ("http", "https", "all"):
        address = proxies.get(scheme)
        if address:
            try:
                httpx.AsyncHTTPTransport(proxy=address if "://" in address else "http://" + address)
            except ImportError, ValueError, httpx.InvalidURL:
                return _variable(scheme)
    return "NO_PROXY"
