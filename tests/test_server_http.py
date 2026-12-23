import asyncio
import contextlib
import io
import json
import os
import runpy
import socket
import ssl
import subprocess
import sys
import unittest
import urllib.request
import warnings
from unittest import mock

from llmswitch import __version__, daemon, exchange, server
from llmswitch.relay import new_client
from llmswitch.router import told_context
from tests.fakes.fake_model_server import Call, answer_ok
from tests.server_helpers import KEY, KEY_ENV, NAMES, RelayCase, chat


def free_port() -> int:
    with socket.create_server(("127.0.0.1", 0)) as free:
        return free.getsockname()[1]


class TestHttp(RelayCase):
    async def test_unknown_paths_404_without_upstream_call(self):
        await self.start_relay()
        for path in (
            "/hermes/api/tags",
            "/hermes/version",
            "/hermes/v1/props",
            "/hermes/v1/models/",
            "/other/v1/models",
            "/claude/v1/chat/completions",
            "/v1/chat/completions",
        ):
            for method in ("GET", "POST"):
                with self.subTest(path=path, method=method):
                    response = await self.client.request(method, path)
                    self.assertEqual(response.status_code, 404)
                    self.assertRegex(response.json()["error"]["message"], "[가-힣]")
        self.assertEqual(self.upstream.calls, [])

    async def test_requests_from_web_pages_are_refused(self):
        await self.start_relay()
        for status, headers in (
            (403, {"origin": "http://evil.test"}),
            (403, {"host": "evil.test"}),
            (403, {"host": "127.0.0.1.evil.test:8791"}),
            (415, {"content-type": "text/plain"}),
            (415, {"content-type": ""}),
            (200, {"host": "localhost:8791"}),
            (200, {"host": "[::1]:8791"}),
            (200, {"content-type": "application/json; charset=utf-8"}),
        ):
            with self.subTest(headers=headers):
                self.upstream.calls.clear()
                headers = {"content-type": "application/json", **headers}
                content = json.dumps(chat("lead"))
                response = await self.client.post("/omp/v1/chat/completions", content=content, headers=headers)
                self.assertEqual(response.status_code, status)
                self.assertEqual(len(self.upstream.calls), 1 if status == 200 else 0)
        self.assertEqual((await self.client.get("/health", headers={"host": "evil.test"})).status_code, 403)
        response = await self.client.get("/omp/v1/models", headers={"origin": "http://evil.test"})
        self.assertEqual(response.status_code, 403)

    async def test_bad_bodies(self):
        await self.start_relay()
        headers = {"content-type": "application/json"}
        for content in (b"", b"{", b"[]", b'"x"', b"\xff", b"{}", b'{"model": 5}', b"[" * 200_000):
            with self.subTest(content=content[:20]):
                response = await self.client.post("/omo/v1/chat/completions", content=content, headers=headers)
                self.assertEqual(response.status_code, 400)
                self.assertRegex(response.json()["error"]["message"], "[가-힣]")
        self.assertEqual((await self.client.get("/omo/v1/chat/completions")).status_code, 405)

    async def test_body_size_limit(self):
        self.assertEqual(exchange.MAX_BODY, 64 * 2**20)
        await self.start_relay()
        text = "1" * 3_000_000  # digits: the scan for Korean letters skips them quickly
        await self.post(chat("lead", text))
        self.assertEqual(self.upstream.calls[0].body["messages"][0]["content"], text)
        with mock.patch.object(exchange, "MAX_BODY", 1000):
            response = await self.post(chat("lead", "x" * 2000))
        self.assertEqual(response.status_code, 413)

    async def test_models_lists_every_name(self):
        await self.start_relay()
        for tool in ("hermes", "omo", "opencode", "omp"):
            entries = (await self.client.get("/%s/v1/models" % tool)).json()["data"]
            self.assertEqual([entry["id"] for entry in entries], NAMES)
            for entry in entries:
                self.assertEqual(entry["context_length"], told_context(self.relay.cfg, entry["id"]))
                self.assertEqual(entry["max_model_len"], entry["context_length"])

    async def test_models_tell_the_length_of_each_name(self):
        await self.start_relay()
        text = self.cfg_path.read_text(encoding="utf-8")
        self.cfg_path.write_text(
            text.replace('"org/gemma"', '"org/gemma"\ncontext = 131072'), encoding="utf-8", newline="\n"
        )
        for path in ("/omo/v1/models", "/claude/v1/models"):
            entries = (await self.client.get(path)).json()["data"]
            lengths = {entry["id"]: entry["context_length"] for entry in entries}
            long, short = (262144 - 1000) * 95 // 100, (131072 - 1000) * 95 // 100
            self.assertEqual(lengths, dict.fromkeys(NAMES, long) | {"quick": short, "gemma": short})

    async def test_health(self):
        await self.start_relay()
        expected = {
            "app": "llmswitch",
            "version": __version__,
            "pid": os.getpid(),
            "config_path": str(self.cfg_path),
        }
        self.assertEqual((await self.client.get("/health")).json(), expected)

    async def test_record_fields(self):
        await self.start_relay()
        await self.post(chat("build"), tool="hermes")
        record = await self.record()
        expected = {
            "tool": "hermes",
            "requested": "build",
            "role": "build",
            "model": "nemotron",
            "upstream_model": "org/nemotron",
            "fallback_from": None,
            "status": 200,
            "error": "",
            "out_tokens": 2,
        }
        self.assertEqual({key: record[key] for key in expected}, expected)
        self.assertEqual(self.relay.records.by_role(3600)["build"], 1)
        self.assertIsNotNone(self.relay.health.median_first_ms("nemotron"))

    async def test_internal_mistake_is_reported_without_details(self):
        await self.start_relay()
        with (
            mock.patch("llmswitch.exchange.resolve", side_effect=KeyError("message text")),
            self.assertLogs("llmswitch", "ERROR") as logs,
        ):
            response = await self.post(chat("lead"))
        self.assertEqual(response.status_code, 500)
        self.assertNotIn("message text", response.text + "".join(logs.output))
        self.assertIn("KeyError", logs.output[0])


class TestConfigReload(RelayCase):
    async def test_bad_config_keeps_previous(self):
        await self.start_relay()
        self.cfg_path.write_text("[models.nemotron\nmodel_id = ", encoding="utf-8")
        self.assertEqual((await self.post(chat("lead"))).status_code, 200)
        self.assertRegex(self.relay.config_problems[0], "번째 줄")
        self.cfg_path.unlink()
        self.assertEqual((await self.post(chat("lead"))).status_code, 200)
        self.assertRegex(self.relay.config_problems[0], "설정 파일이 없습니다")
        self.write_config()
        self.assertEqual((await self.post(chat("lead"))).status_code, 200)
        self.assertEqual(self.relay.config_problems, [])

    async def test_saved_config_applies_to_the_next_request(self):
        await self.start_relay(parallel=3)
        text = self.cfg_path.read_text("utf-8")
        text = text.replace('model_id = "org/gemma"', 'model_id = "org/gemma-next"')
        text = text.replace("parallel = 3\nlead_extra = 2", "parallel = 7\nlead_extra = 0")
        text += '\n[models.extra]\nmodel_id = "org/extra"\n'
        self.cfg_path.write_text(text, encoding="utf-8")
        await self.post(chat("gemma"))
        await self.post(chat("extra"))
        self.assertEqual(self.upstream.models_called(), ["gemma-next", "extra"])
        self.assertEqual({pool["limit"] for pool in self.relay.limiter.snapshot().values()}, {7})
        self.assertEqual(self.relay.limiter.lead_extra, 0)
        self.assertEqual(self.relay.state.parallel["extra"], 7)


class TestSecrets(RelayCase):
    async def test_key_and_text_never_logged(self):
        secret_text = "아무도 보면 안 되는 문장"

        async def answer(call: Call) -> None:
            if call.model == "gemma":
                text = "bad key %s for: %s" % (call.headers["authorization"], call.body["messages"][-1]["content"])
                return await call.reply(call.body.get("seed", 500), {"error": {"message": text}})
            await call.text("secret answer")

        self.upstream.answer = answer
        await self.start_relay()
        with self.assertLogs("llmswitch") as logged:
            for body in (
                chat("lead", secret_text + " LLMSWITCH-TEST-0a1b LLMSWITCH-TEST-c0ffee"),
                chat("gemma", secret_text, seed=400),
                chat("gemma", secret_text, seed=401),
                chat("gemma", secret_text, seed=500),
            ):
                self.assertNotIn(KEY, (await self.post(body)).text)
        self.assertEqual(len(logged.output), 1)  # gemma also refuses to translate the first question
        self.assertNotIn(KEY, logged.output[0])
        self.assertNotIn(secret_text, logged.output[0])
        await self.stop_relay()
        logs = [path.read_text("utf-8") for path in self.home.rglob("*.jsonl")]
        self.assertEqual(len("".join(logs).splitlines()), 4)
        recent = self.relay.records.recent(10)
        for text in (*logs, json.dumps(recent, ensure_ascii=False)):
            self.assertNotIn(KEY, text)
            self.assertNotIn(secret_text, text)
            self.assertNotIn("secret answer", text)
        self.assertEqual([record["canary"] for record in recent], ["", "", "", "LLMSWITCH-TEST-c0ffee"])

    async def test_rejected_key_names_the_variable_and_is_not_retried(self):
        async def answer(call: Call) -> None:
            await call.reply(call.body["seed"], {"error": {"message": "who are you"}})

        self.upstream.answer = answer
        await self.start_relay()
        for status in (401, 403):
            for stream in (True, False):
                with self.subTest(status=status, stream=stream):
                    self.upstream.calls.clear()
                    response = await self.post(chat("lead", stream=stream, seed=status))
                    self.assertEqual(response.status_code, status)
                    self.assertIn(KEY_ENV, response.json()["error"]["message"])
                    self.assertIn("who are you", response.json()["error"]["message"])
                    self.assertEqual(len(self.upstream.calls), 1)
                    self.assertIn(KEY_ENV, (await self.record())["error"])

    async def test_missing_or_unusable_key(self):
        await self.start_relay(key_env="LLMSWITCH_TEST_UNSET")
        for value in ("", "키를 여기에", "two\nlines"):
            with self.subTest(value=value), mock.patch.dict(os.environ, {"LLMSWITCH_TEST_UNSET": value}):
                message = (await self.post(chat("lead"))).json()["error"]["message"]
                self.assertIn("LLMSWITCH_TEST_UNSET", message)
                self.assertRegex(message, "[가-힣]")
                if value:
                    self.assertNotIn(value, message)
                self.assertEqual((await self.record())["status"], 401)
        self.assertEqual(self.upstream.calls, [])

    async def test_server_without_a_key(self):
        await self.start_relay(key_env="")
        self.assertEqual((await self.post(chat("lead"))).status_code, 200)
        self.assertNotIn("authorization", self.upstream.calls[0].headers)

        async def answer(call: Call) -> None:
            await call.reply(401, {"error": {"message": "key needed"}})

        self.upstream.answer = answer
        self.assertIn("api_key_env", (await self.post(chat("lead"))).json()["error"]["message"])

    async def test_tool_credentials_stay_here(self):
        await self.start_relay()
        await self.post(chat("lead"), headers={"authorization": "Bearer local", "x-api-key": "k", "cookie": "a=b"})
        headers = self.upstream.calls[0].headers
        self.assertEqual(headers["authorization"], "Bearer " + KEY)
        self.assertNotIn("x-api-key", headers)
        self.assertNotIn("cookie", headers)

    async def test_upstream_cookies_are_not_kept(self):
        async def answer(call: Call) -> None:
            await call.start({"set-cookie": "route=server1"})
            await call.chunk(b'data: {"choices": [{"delta": {"content": "x"}}]}\n\n')
            await call.end()

        self.upstream.answer = answer
        await self.start_relay()
        self.assertNotIn("set-cookie", (await self.post(chat("lead"))).headers)
        await self.post(chat("lead"))
        self.assertNotIn("cookie", self.upstream.calls[1].headers)  # it would pin every request to one server


class TestCompanyProxy(RelayCase):
    async def test_it_is_used(self):
        proxy = self.upstream.base_url.removesuffix("/v1")
        with mock.patch.dict(os.environ, {"HTTP_PROXY": proxy, "NO_PROXY": ""}):
            await self.start_relay(base_url="http://models.company.test/v1")
        self.assertEqual((await self.post(chat("lead"))).status_code, 200)
        self.assertEqual(self.upstream.calls[0].path, "http://models.company.test/v1/chat/completions")

    async def test_loopback_server_bypasses_it(self):
        dead = "http://127.0.0.1:9"
        with mock.patch.dict(os.environ, {"HTTP_PROXY": dead, "ALL_PROXY": dead, "NO_PROXY": ""}):
            await self.start_relay()
        self.upstream.answer = answer_ok
        self.assertEqual((await self.post(chat("lead"))).status_code, 200)

    async def path_seen_by_upstream(self, **variables: str) -> str:
        """Ask a model server inside the company while Windows has a proxy. A proxy would see a full URL as path."""
        address = self.upstream.base_url.removeprefix("http://").removesuffix("/v1")
        kept = {name: value for name, value in os.environ.items() if not name.lower().endswith("_proxy")}
        proxy = {"http": "http://" + address, "https": "http://" + address}
        look_up = socket.getaddrinfo

        def company_dns(host, *args, **kwargs):
            return look_up("127.0.0.1" if host in ("llm.corp", b"llm.corp") else host, *args, **kwargs)

        with (
            mock.patch.dict(os.environ, {**kept, **variables}, clear=True),
            mock.patch.object(urllib.request, "getproxies_registry", lambda: proxy, create=True),
            mock.patch.object(socket, "getaddrinfo", company_dns),
        ):
            await self.start_relay(base_url="http://llm.corp:%s/v1" % address.rpartition(":")[2])
            self.assertEqual((await self.post(chat("lead"))).status_code, 200)
        return self.upstream.calls[0].path

    async def test_windows_proxy_setting_is_not_used(self):
        # Its exception list for servers inside the company would be lost.
        self.assertEqual(await self.path_seen_by_upstream(), "/v1/chat/completions")

    async def test_no_proxy_excepts_a_company_server(self):
        path = await self.path_seen_by_upstream(HTTP_PROXY="http://127.0.0.1:9", NO_PROXY="localhost,.corp")
        self.assertEqual(path, "/v1/chat/completions")

    async def test_company_certificates_work_without_a_proxy(self):
        kept = {name: value for name, value in os.environ.items() if not name.lower().endswith("_proxy")}
        with (
            mock.patch.dict(os.environ, {**kept, "SSL_CERT_FILE": "company.pem"}, clear=True),
            mock.patch("ssl.create_default_context", return_value=ssl.create_default_context()) as made,
        ):
            await new_client().aclose()
        self.assertTrue(made.call_args_list)
        for call in made.call_args_list:
            self.assertEqual(call.kwargs.get("cafile"), "company.pem")


class TestMain(RelayCase):
    async def test_wrong_config_is_explained(self):
        # python -m llmswitch.server in this process: a new one would only import everything again
        argv = ["llmswitch.server", "--config", str(self.home / "none.toml")]
        with (
            mock.patch.object(sys, "argv", argv),
            contextlib.redirect_stderr(io.StringIO()) as stderr,
            warnings.catch_warnings(),
            self.assertRaises(SystemExit) as caught,
        ):
            warnings.simplefilter("ignore", RuntimeWarning)  # the module is known already
            runpy.run_module("llmswitch.server", run_name="__main__")
        self.assertEqual(caught.exception.code, 2)
        self.assertIn("설정 파일이 없습니다", stderr.getvalue())
        self.assertNotIn("Traceback", stderr.getvalue())

    def test_binds_loopback_only(self):
        self.write_config()
        with mock.patch("llmswitch.server.uvicorn.Server", autospec=True) as made:
            made.return_value.started = True
            self.assertEqual(server.main(["--config", str(self.cfg_path)]), 0)
        config = made.call_args.args[0]
        self.assertEqual((config.host, config.port, config.access_log), ("127.0.0.1", 8791, False))

    async def test_runs_as_a_program_and_ctrl_c_stops_it_quietly(self):
        self.write_config()
        # Three programs that do not depend on each other run at the same time: each one imports everything.
        ctrl_c, started = await asyncio.gather(self.press_ctrl_c(), self.run_and_start_twice(), return_exceptions=True)
        if isinstance(ctrl_c, BaseException):
            raise ctrl_c
        if isinstance(started, BaseException):
            raise started
        status, second = started
        with self.subTest("ctrl_c"):
            self.assertEqual(ctrl_c, (0, ""))
        with self.subTest("start"):
            self.assertEqual(status, (__version__, str(self.cfg_path)))
        with self.subTest("port taken"):
            self.assertEqual(second.returncode, 1)
            self.assertIn("포트 %d" % self.taken, second.stderr)

    async def press_ctrl_c(self):
        code = """
import sys, threading, time, _thread
from llmswitch import daemon
from llmswitch.server import main
port = int(sys.argv[1])
daemon.CONNECT_TIMEOUT_S = 0.05  # a relay that is not yet up is not worth 0.5 s
def press():
    while daemon.read_health(port) is None:
        time.sleep(0.02)
    _thread.interrupt_main()
threading.Thread(target=press, daemon=True).start()
sys.exit(main(sys.argv[2:], port=port))
"""
        command = [sys.executable, "-X", "utf8", "-c", code, str(free_port()), "--config", str(self.cfg_path)]
        run = await asyncio.to_thread(subprocess.run, command, capture_output=True, encoding="utf-8", timeout=60)
        return run.returncode, run.stderr

    async def run_and_start_twice(self):
        port = free_port()
        code = "import sys; from llmswitch.server import main; sys.exit(main(sys.argv[2:], port=int(sys.argv[1])))"
        command = [sys.executable, "-X", "utf8", "-c", code, str(port), "--config", str(self.cfg_path)]
        self.enterContext(mock.patch.object(daemon, "CONNECT_TIMEOUT_S", 0.05))  # a closed port costs 0.5 s
        # A port that is taken needs no relay on it: any listener makes the second program fail at once.
        try:
            with socket.create_server(("127.0.0.1", 0)) as holder:
                self.taken = holder.getsockname()[1]
                taken_command = [*command[:5], str(self.taken), *command[6:]]
                second = asyncio.to_thread(
                    subprocess.run, taken_command, capture_output=True, encoding="utf-8", timeout=60
                )
                started = asyncio.to_thread(daemon.start, self.cfg_path, port=port, command=command)
                # Wait for both calls, so that a failing one cannot leave the other one running.
                second, status = await asyncio.gather(second, started, return_exceptions=True)
            if isinstance(second, BaseException):
                raise second
            if isinstance(status, BaseException):
                raise status
            return (status.version, status.config_path), second
        finally:
            await asyncio.to_thread(daemon.stop, port=port)


if __name__ == "__main__":
    unittest.main()
