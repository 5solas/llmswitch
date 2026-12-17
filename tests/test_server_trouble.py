"""Tests for trouble on the way to the model server: proxies, certificates and unusable environment variables."""

from __future__ import annotations

import os
import re
import socket
import unittest
import urllib.request
from typing import Any
from unittest.mock import patch

import httpx

from llmswitch import probe, relay
from llmswitch.check import compare_models, format_findings
from llmswitch.config import Provider, load_config
from llmswitch.contracts import Finding
from llmswitch.network import UnusableSetting, shared_client
from tests.fakes.fake_provider import CERTIFICATE
from tests.fakes.fake_proxy import FakeProxy
from tests.test_check import CONFIG, FAIL, KEY, KEY_ENV, OK, CheckCase, healthy, number

HOST = "llm.corp.example"
ADDRESS = "http://%s:8000/v1" % HOST
OUTSIDE = "api.outside.example"
SETTINGS = ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "NO_PROXY", "SSL_CERT_FILE", "SSL_CERT_DIR")
UNASKED = {4, 5, 6, 7, 8, 9, 13}


class NetworkCase(CheckCase):
    def computer(self, windows: str = "", **settings: str) -> dict[str, str]:
        """Gives this process exactly these network settings, and returns them as the environment of a check.

        ``windows`` is the proxy address in the Windows settings.
        """
        proxies = {"http": windows, "https": windows} if windows else {}
        registry = patch.object(urllib.request, "getproxies_registry", lambda: dict(proxies), create=True)
        registry.start()
        self.addCleanup(registry.stop)
        names = {name for setting in SETTINGS for name in (setting, setting.lower())}
        kept = {name: value for name, value in os.environ.items() if name not in names}
        patcher = patch.dict(os.environ, kept | settings, clear=True)
        patcher.start()
        self.addCleanup(patcher.stop)
        return {KEY_ENV: KEY} | settings

    def connection(self, env: dict[str, str]) -> Finding:
        """The finding about the connection; what depends on it stays unknown, and no proxy address is shown."""
        findings = self.run_checks(env=env)
        self.assertNotIn("proxy-password", format_findings(findings))
        self.assertEqual({number(f) for f in findings if f.status == "확인 못 함"}, UNASKED)
        (finding,) = (f for f in findings if f.status == FAIL)
        self.assertEqual(number(finding), 3)
        return finding


class TestUnusableSettings(NetworkCase):
    def test_proxy_address_httpx_cannot_use(self) -> None:
        self.write(CONFIG % {"url": ADDRESS})
        for name, value in (
            ("ALL_PROXY", "socks5://user:proxy-password@127.0.0.1:9"),
            ("HTTP_PROXY", "socks4://127.0.0.1:9"),
            ("HTTPS_PROXY", "http://user:proxy-password@proxy:port"),
        ):
            with self.subTest(name=name):
                env = self.computer(**{name: value})
                finding = self.connection(env)
                self.assertIn(name, finding.detail)
                self.assertIn('\n  setx %s "http://' % name, finding.fix)
                self.assertIn("SetEnvironmentVariable('%s'" % name, finding.fix)
                self.assertIn("\n  llm stop\n  llm start", finding.fix)
                models = compare_models(load_config(self.path), env=env)
                self.assertEqual([f.status for f in models], [FAIL])
                self.assertIn(name, models[0].detail)

    def test_unreadable_entry_in_no_proxy(self) -> None:
        self.write(CONFIG % {"url": ADDRESS})
        env = self.computer(HTTP_PROXY="http://127.0.0.1:9", NO_PROXY=".corp.example,[::1],a:b:c,10.0.0.0/8")
        finding = self.connection(env)
        self.assertIn("NO_PROXY", finding.detail)
        self.assertIn('\n  setx NO_PROXY ".corp.example,::1,10.0.0.0/8,127.0.0.1,localhost"', finding.fix)
        self.computer(HTTP_PROXY="http://127.0.0.1:9", NO_PROXY=".corp.example,::1,10.0.0.0/8,127.0.0.1,localhost")
        self.assertEqual(probe.proxy_setting(ADDRESS), "")

    def test_missing_certificate_file(self) -> None:
        self.write(CONFIG % {"url": ADDRESS})
        finding = self.connection(self.computer(SSL_CERT_FILE=str(self.path.with_name("missing.pem"))))
        self.assertIn("SSL_CERT_FILE", finding.detail)
        self.assertIn("\n  setx SSL_CERT_FILE ", finding.fix)


class TestProxyInTheWay(NetworkCase):
    def behind(self, proxy: FakeProxy, url: str, **more: str) -> Finding:
        self.write(CONFIG % {"url": url})
        return self.connection(self.computer(HTTP_PROXY=proxy.url, HTTPS_PROXY=proxy.url, **more))

    def test_refusal_that_may_come_from_the_proxy(self) -> None:
        for status in (403, 502, 503, 504, 200):  # 200: a page of the proxy in place of the model list
            with self.subTest(status=status), FakeProxy(status) as proxy:
                finding = self.behind(proxy, ADDRESS, NO_PROXY="10.0.0.1,localhost")
                self.assertEqual(proxy.requests, ["GET %s/models" % ADDRESS])
                self.assertIn("HTTP_PROXY", finding.detail)
                self.assertNotIn("키를 받아 주지", finding.detail)
                first, _, other = finding.fix.partition("회사 밖 서버이거나")
                self.assertIn('\n  setx NO_PROXY "10.0.0.1,localhost,%s,127.0.0.1"' % HOST, first)
                self.assertIn("\n  llm stop\n  llm start", first)
                self.assertNotIn(KEY_ENV, first)
                self.assertNotIn("base_url", first)
                self.assertEqual("setx %s" % KEY_ENV in other, status == 403)

    def test_proxy_that_wants_a_sign_in(self) -> None:
        for url, setting in ((ADDRESS, "HTTP_PROXY"), ("https://%s/v1" % HOST, "HTTPS_PROXY")):
            with self.subTest(url=url), FakeProxy(407) as proxy:
                finding = self.behind(proxy, url)
                self.assertEqual(len(proxy.requests), 1)
                self.assertEqual(probe.proxy_setting(url), setting)
                self.assertIn("407", finding.detail)
                self.assertIn("프록시", finding.detail)
                self.assertIn("%s,127.0.0.1,localhost" % HOST, finding.fix)
                self.assertIn("네트워크 담당자", finding.fix)
                self.assertNotIn("base_url", finding.fix)
                self.assertNotIn(KEY_ENV, finding.fix)

    def test_proxy_that_does_not_open_the_way_to_an_https_server(self) -> None:
        with FakeProxy(403) as proxy:
            finding = self.behind(proxy, "https://%s/v1" % HOST)
        self.assertEqual(proxy.requests, ["CONNECT %s:443" % HOST])
        self.assertIn("403", finding.detail)
        self.assertNotIn(KEY_ENV, finding.fix)

    def test_proxy_that_is_gone(self) -> None:
        self.write(CONFIG % {"url": ADDRESS})
        # 0.0.0.0 fails at once with the same httpx.ConnectError; a closed port on 127.0.0.1 takes Windows 2 s.
        finding = self.connection(self.computer(HTTP_PROXY="http://0.0.0.0:9"))
        self.assertIn("HTTP_PROXY", finding.detail)
        self.assertIn('setx NO_PROXY "%s' % HOST, finding.fix)

    def test_only_one_no_proxy_command_is_to_be_run(self) -> None:
        self.write(CONFIG % {"url": ADDRESS})
        with FakeProxy(403) as proxy:
            findings = self.run_checks(env=self.computer(HTTP_PROXY=proxy.url))
        (exception,) = (f for f in findings if number(f) == 12)
        self.assertIn("3번", exception.fix)  # the second setx would undo the first

    def test_wrong_key_behind_a_proxy_is_still_a_wrong_key(self) -> None:
        with FakeProxy(401) as proxy:
            finding = self.behind(proxy, ADDRESS)
        self.assertIn("setx %s" % KEY_ENV, finding.fix)
        self.assertNotIn("NO_PROXY", finding.fix)

    def test_which_proxy_setting_applies(self) -> None:
        for expected, settings in (
            ("HTTP_PROXY", {"HTTP_PROXY": "p:1", "ALL_PROXY": "p:2"}),
            ("ALL_PROXY", {"ALL_PROXY": "p:1", "HTTPS_PROXY": "p:2", "NO_PROXY": "other.example, corp"}),
            ("", {"HTTPS_PROXY": "p:1"}),
            ("", {"HTTP_PROXY": "p:1", "NO_PROXY": "a, .corp.example"}),
            ("", {"HTTP_PROXY": "p:1", "NO_PROXY": HOST + ":8000"}),
            ("", {"HTTP_PROXY": "p:1", "NO_PROXY": "a, *"}),
        ):
            with self.subTest(settings=settings):
                self.computer(**settings)
                self.assertEqual(probe.proxy_setting(ADDRESS), expected)
                self.assertEqual(probe.proxy_setting("http://127.0.0.1:8000/v1"), "")


class TestWindowsProxy(NetworkCase):
    """The relay uses a proxy only when a variable names it, so the check must not follow the Windows settings."""

    def setUp(self) -> None:
        super().setUp()
        look_up = socket.getaddrinfo

        def company_dns(host: Any, *args: Any, **kwargs: Any) -> Any:
            name = host.decode() if isinstance(host, bytes) else host
            if name == OUTSIDE:
                raise socket.gaierror("only the proxy can reach it")
            return look_up("127.0.0.1" if name == HOST else name, *args, **kwargs)

        patcher = patch.object(socket, "getaddrinfo", company_dns)
        patcher.start()
        self.addCleanup(patcher.stop)

    def two_servers(self) -> None:
        """nemotron and gemma run on a server inside the company, inkling on one that only the proxy can reach."""
        self.serve(healthy())
        self.edit("//127.0.0.1:", "//%s:" % HOST)
        self.edit("[models.nemotron]", '[providers.outside]\nbase_url = "https://%s/v1"\n\n[models.nemotron]' % OUTSIDE)
        self.edit("[models.inkling]\n", '[models.inkling]\nprovider = "outside"\n')

    def connections(self, env: dict[str, str]) -> dict[str, Finding]:
        findings = self.run_checks(env=env)
        self.assertNotIn("proxy-password", format_findings(findings))
        return {f.title.rpartition(": ")[2]: f for f in findings if number(f) == 3}

    def test_advice_for_one_server_keeps_the_other_one_working(self) -> None:
        self.two_servers()
        with FakeProxy(502) as proxy:
            before = self.connections(self.computer(windows=proxy.url))
            self.assertEqual(proxy.requests, [])
            self.assertEqual({name: f.status for name, f in before.items()}, {"company": OK, "outside": FAIL})
            self.assertIn("Windows", before["outside"].detail)
            saved = dict(re.findall(r'^  setx (\w+) "(.+)"$', before["outside"].fix, re.MULTILINE))
            self.assertEqual(
                saved,
                {
                    "HTTP_PROXY": "http://프록시주소:포트",
                    "HTTPS_PROXY": "http://프록시주소:포트",
                    "NO_PROXY": "%s,127.0.0.1,localhost" % HOST,
                },
            )
            self.assertIn("\n  llm stop\n  llm start", before["outside"].fix)

            values = {name: value.replace("http://프록시주소:포트", proxy.url) for name, value in saved.items()}
            after = self.connections(self.computer(windows=proxy.url, **values))
            self.assertEqual(after["company"].status, OK)
            self.assertEqual(set(proxy.requests), {"CONNECT %s:443" % OUTSIDE})

    def test_a_server_that_goes_around_an_unusable_proxy_works(self) -> None:
        self.serve(healthy())
        self.edit("//127.0.0.1:", "//%s:" % HOST)
        socks, around = "socks5://user:proxy-password@127.0.0.1:9", ".corp.example,127.0.0.1,localhost"
        self.assert_fine(self.run_checks(env=self.computer(ALL_PROXY=socks, NO_PROXY=around)))

    def test_model_list_command_gives_the_same_advice(self) -> None:
        self.two_servers()
        env = self.computer(windows="http://127.0.0.1:9", NO_PROXY=".corp.example")
        (finding,) = (f for f in compare_models(load_config(self.path), env=env) if f.status == FAIL)
        self.assertIn('\n  setx HTTPS_PROXY "', finding.fix)
        self.assertIn('\n  setx NO_PROXY ".corp.example,%s,127.0.0.1,localhost"' % HOST, finding.fix)

    def test_no_proxy_alone_is_never_advised_without_a_proxy_variable(self) -> None:
        for windows in ("http://127.0.0.1:9", "socks4://127.0.0.1:9", "http://proxy:port"):
            with self.subTest(windows=windows):
                self.write(CONFIG % {"url": "http://%s/v1" % OUTSIDE})
                finding = self.connection(self.computer(windows=windows))
                self.assertEqual("setx NO_PROXY" in finding.fix, "setx HTTP_PROXY" in finding.fix)
                self.assertIn("VPN", finding.fix)

    def test_only_missing_variables_are_advised(self) -> None:
        self.write(CONFIG % {"url": "https://%s/v1" % OUTSIDE})
        finding = self.connection(self.computer(windows="http://127.0.0.1:9", HTTP_PROXY="http://127.0.0.1:9"))
        self.assertIn('\n  setx HTTPS_PROXY "', finding.fix)
        self.assertNotIn("setx HTTP_PROXY", finding.fix)

    def test_server_that_is_an_exception_or_without_windows_proxy(self) -> None:
        self.write(CONFIG % {"url": "https://%s/v1" % OUTSIDE})
        for settings in ({"windows": "http://127.0.0.1:9", "NO_PROXY": "outside.example"}, {}):
            with self.subTest(settings=settings):
                finding = self.connection(self.computer(**settings))
                self.assertNotIn("프록시", finding.detail + finding.fix)


class TestCertificates(NetworkCase):
    def test_untrusted_certificate_and_the_advised_file(self) -> None:
        provider = healthy()
        provider.tls = True
        self.serve(provider)
        finding = self.connection(self.computer())
        self.assertIn("인증서", finding.detail)
        self.assertIn("\n  setx SSL_CERT_FILE ", finding.fix)
        self.assertNotIn("VPN", finding.fix)
        self.assert_fine(self.run_checks(env=self.computer(SSL_CERT_FILE=str(CERTIFICATE))))


class TestClient(unittest.IsolatedAsyncioTestCase):
    async def test_the_relay_starts_with_a_proxy_it_cannot_use(self) -> None:
        for name in ("ALL_PROXY", "HTTP_PROXY"):
            settings = dict.fromkeys(("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "NO_PROXY"), "")
            settings[name] = "socks5://user:proxy-password@127.0.0.1:9"
            with self.subTest(name=name), healthy() as provider, patch.dict(os.environ, settings):
                async with relay.new_client() as client:
                    self.assertEqual(client.timeout.read, relay.SILENCE_S)
                    headers = {"Authorization": "Bearer %s" % KEY}
                    answer = await client.get(provider.base_url + "/models", headers=headers)
                    self.assertEqual(answer.status_code, 200)
                    with self.assertRaises(UnusableSetting) as caught:
                        await client.get(ADDRESS + "/models")
                self.assertIn(name, str(caught.exception))
                self.assertNotIn("proxy-password", str(caught.exception))

    async def test_the_shared_client_outlives_a_proxy_it_cannot_use(self) -> None:
        """Only the servers behind that proxy are out of reach. The options are like those of the relay's own client."""
        options: dict[str, Any] = {
            "limits": httpx.Limits(max_connections=None),
            "timeout": httpx.Timeout(None, connect=5),
            "trust_env": True,
            "verify": httpx.create_ssl_context(),
            "mounts": {"all://127.0.0.1": None},
        }
        for name, value, no_proxy in (
            ("ALL_PROXY", "socks5://user:proxy-password@127.0.0.1:9", ""),
            ("NO_PROXY", "a:b:c", "a:b:c"),
        ):
            settings = {"HTTP_PROXY": "", "HTTPS_PROXY": "", name: value, "NO_PROXY": no_proxy}
            with self.subTest(name=name), healthy() as provider, patch.dict(os.environ, settings):
                async with shared_client(**options) as client:
                    self.assertEqual(client.timeout.connect, 5)
                    headers = {"Authorization": "Bearer %s" % KEY}
                    answer = await client.get(provider.base_url + "/models", headers=headers)
                    self.assertEqual(answer.status_code, 200)
                    with self.assertRaises(httpx.TransportError) as caught:
                        await client.get(ADDRESS + "/models")
                self.assertIn(name, str(caught.exception))
                self.assertNotIn("proxy-password", str(caught.exception))

    async def test_the_shared_client_is_an_ordinary_one_otherwise(self) -> None:
        with (
            FakeProxy(403) as proxy,
            patch.dict(os.environ, {"HTTP_PROXY": proxy.url, "ALL_PROXY": "", "NO_PROXY": ""}),
        ):
            async with shared_client(trust_env=True) as client:
                self.assertEqual((await client.get(ADDRESS + "/models")).status_code, 403)
        self.assertEqual(proxy.requests, ["GET %s/models" % ADDRESS])

    async def test_error_names_the_variable_but_never_its_value(self) -> None:
        with patch.dict(os.environ, {"ALL_PROXY": "socks5://user:proxy-password@127.0.0.1:9", "NO_PROXY": ""}):
            found = await probe.list_models(Provider("company", ADDRESS), "")
        self.assertEqual((found.problem, found.setting), ("setting", "ALL_PROXY"))
        self.assertNotIn("proxy-password", repr(found))


if __name__ == "__main__":
    unittest.main()
