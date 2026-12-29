"""Everything the running relay shares between requests."""

from __future__ import annotations

import asyncio
import time
from collections.abc import Generator
from contextlib import contextmanager
from http.cookiejar import DefaultCookiePolicy
from pathlib import Path
from urllib.request import getproxies_environment

import httpx

from llmswitch.anthropic.support import MessagesSupport
from llmswitch.config import data_dir, load_config
from llmswitch.errors import ConfigError
from llmswitch.health import Health
from llmswitch.limiter import Limiter
from llmswitch.network import shared_client
from llmswitch.records import Pairs, Records
from llmswitch.state import State
from llmswitch.translation import Translation

CONNECT_S = 10.0
SILENCE_S = 600.0  # a started answer that stays silent this long is given up; a dead connection would hold its slot
CLEANUP_S = 2.0
KEEP_OPEN_S = 3.0  # servers often close idle connections after 5 s; reusing one at that moment fails


def new_client() -> httpx.AsyncClient:
    """The client for all model servers. It follows HTTP_PROXY, HTTPS_PROXY and NO_PROXY, but not for this computer."""
    client = shared_client(
        # Only the limiter decides how many requests run. A smaller pool would make them wait unseen.
        limits=httpx.Limits(max_connections=None, max_keepalive_connections=None, keepalive_expiry=KEEP_OPEN_S),
        timeout=httpx.Timeout(None, connect=CONNECT_S, read=SILENCE_S),
        # Without such variables httpx would take the proxy from the Windows settings but ignore the exceptions listed
        # there, and so send requests for servers inside the company to the proxy.
        trust_env=bool(getproxies_environment()),
        verify=httpx.create_ssl_context(),  # SSL_CERT_FILE counts in any case
        mounts={"all://localhost": None, "all://127.0.0.1": None, "all://[::1]": None},
    )
    # A load balancer's cookie would send every request to the same server behind it.
    client.cookies.jar.set_policy(DefaultCookiePolicy(allowed_domains=[]))
    return client


class Relay:
    """Use from one event loop only. Its attributes are named in docs/contracts.md."""

    def __init__(self, cfg_path: Path, state: State, client: httpx.AsyncClient | None = None) -> None:
        self.cfg_path = Path(cfg_path)
        self.cfg = state.cfg
        self.config_problems: list[str] = []  # Korean; why the file on disk is not in use
        self.state = state
        self._changed = asyncio.Event()  # a new one after every change
        state.changed = self._note_change
        self.health = Health()
        self.limiter = Limiter(dict(state.parallel), self.cfg.lead_extra)
        self.records = Records(data_dir() / "logs")
        self.pairs = Pairs()
        self.client = client or new_client()
        self._own_client = client is None
        self.translation = Translation(self.client)
        self.translation.start_cleaning()
        self.messages_support = MessagesSupport(self.client)
        self._running = 0
        self._loaded: tuple[int, int] | None = None  # which version of the file is in use
        self.reload_if_changed()

    def reload_if_changed(self) -> None:
        """Follow config.toml. While it is wrong, the previous values stay in use."""
        version = self._version()
        if version is not None and version == self._loaded:
            self.config_problems = []
            return
        try:
            cfg = load_config(self.cfg_path)
        except ConfigError as exc:
            self.config_problems = exc.problems  # read again next time: it may only have been locked by an editor
            return
        self.config_problems = []
        self._loaded = version
        self.cfg = cfg
        self.state.reconcile(cfg)
        self.messages_support.keep(spec.provider for spec in cfg.models.values())
        self.limiter.lead_extra = cfg.lead_extra
        for model, limit in self.state.parallel.items():
            self.limiter.set_limit(model, limit)

    def _version(self) -> tuple[int, int] | None:
        try:
            info = self.cfg_path.stat()
        except OSError:
            return None
        return info.st_mtime_ns, info.st_size

    def _note_change(self) -> None:
        changed, self._changed = self._changed, asyncio.Event()
        changed.set()

    async def role_moves(self, role: str, model: str) -> None:
        """Returns once ``role`` belongs to another model than ``model``."""
        while self.state.roles[role] == model:
            await self._changed.wait()

    @contextmanager
    def busy(self) -> Generator[None]:
        """Held while one request is being served."""
        self._running += 1
        try:
            yield
        finally:
            self._running -= 1

    async def aclose(self) -> None:
        """Call after running requests were cancelled; their last records are still written."""
        end = time.monotonic() + CLEANUP_S
        while self._running and time.monotonic() < end:
            await asyncio.sleep(0.01)
        self.messages_support.stop()
        if self._own_client:
            await self.client.aclose()
        self.translation.close()
        self.records.close()
