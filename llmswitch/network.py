"""The way to a model server: the proxy and certificate settings of this computer.

Only names of environment variables leave this module. A proxy address may hold a password.
"""

from __future__ import annotations

import ipaddress
import os
from urllib.parse import urlsplit
from urllib.request import getproxies

import httpx

from llmswitch.config import Provider

WINDOWS_PROXY = "Windows 프록시 설정"  # stands in for a variable when the proxy comes from the Windows settings


class UnusableSetting(httpx.TransportError):
    """``setting`` holds something no client can be made with. Raised by the first request."""

    def __init__(self, setting: str) -> None:
        super().__init__("%s cannot be used" % setting)
        self.setting = setting


class _Unusable(httpx.AsyncBaseTransport):
    def __init__(self, setting: str) -> None:
        self._setting = setting

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        raise UnusableSetting(self._setting)


def open_client(provider: Provider) -> httpx.AsyncClient:
    """A client for one provider. The computer's proxy settings apply, but never to a server on this computer.

    With settings httpx cannot use, every request fails with ``UnusableSetting``, like a failed connection.
    """
    url = provider.base_url
    try:
        # trust_env=False would also drop SSL_CERT_FILE, which a local https server may need.
        verify = httpx.create_ssl_context() if url.startswith("https") else True
        return httpx.AsyncClient(verify=verify, trust_env=not _is_local(url), timeout=None)
    except OSError:  # the certificates are the only file it reads
        setting = "SSL_CERT_FILE" if os.environ.get("SSL_CERT_FILE") else "SSL_CERT_DIR"
    except ImportError, ValueError, httpx.InvalidURL:
        setting = _broken_proxy_setting()
    return httpx.AsyncClient(transport=_Unusable(setting), trust_env=False)


def proxy_setting(url: str) -> str:
    """The environment variable whose proxy calls to ``url`` go through, or "" when they go straight there."""
    parts = urlsplit(url)
    proxies = getproxies()
    scheme = next((scheme for scheme in (parts.scheme, "all") if proxies.get(scheme)), "")
    if not scheme or _is_local(url):
        return ""
    hosts = ["." + (parts.hostname or ""), "." + parts.netloc]  # an entry may name the port too
    for entry in proxies.get("no", "").lower().split(","):
        name = entry.strip().lstrip(".")
        if name == "*" or (name and any(host.endswith("." + name) for host in hosts)):
            return ""
    return _variable(scheme)


def _is_local(url: str) -> bool:
    host = urlsplit(url).hostname or ""
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return host == "localhost"


def _variable(scheme: str) -> str:
    name = "%s_PROXY" % scheme.upper()
    return name if os.environ.get(name) or os.environ.get(name.lower()) else WINDOWS_PROXY


def _broken_proxy_setting() -> str:
    """Which of the proxy settings makes httpx fail, found by trying each alone."""
    proxies = getproxies()
    for scheme in ("http", "https", "all"):
        address = proxies.get(scheme)
        if address:
            try:
                httpx.AsyncHTTPTransport(proxy=address if "://" in address else "http://" + address)
            except ImportError, ValueError, httpx.InvalidURL:
                return _variable(scheme)
    return "NO_PROXY"
