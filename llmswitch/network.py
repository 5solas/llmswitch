"""The way to a model server: the proxy and certificate settings of this computer.

A proxy counts only when an environment variable names it, as in the relay. Python would also take the one from the
Windows settings, but without the exceptions listed there, and only until any proxy variable is set, even NO_PROXY.

Only names of environment variables leave this module. A proxy address may hold a password.
"""

from __future__ import annotations

import ipaddress
import os
import urllib.request
from typing import Any
from urllib.parse import urlsplit
from urllib.request import getproxies_environment

import httpx

from llmswitch.config import Provider


class UnusableSetting(httpx.TransportError):
    """``setting`` holds something no client can be made with. Raised by the first request."""

    def __init__(self, setting: str) -> None:
        super().__init__("%s cannot be used" % setting)
        self.setting = setting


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
