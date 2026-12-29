"""The control page and its addresses, on a real loopback port."""

from __future__ import annotations

import asyncio
import json
import re
import subprocess
import threading
import time
import unittest
from pathlib import Path
from typing import Any
from unittest import mock

from llmswitch import control, records
from llmswitch.config import data_dir, load_config
from llmswitch.install import drift
from llmswitch.install.drift import Drift
from llmswitch.records import Record
from llmswitch.state import State
from tests.fakes.fake_model_server import Call, answer_ok
from tests.server_helpers import KEY, RelayCase, chat, wait_until
from tests.test_web_page import BROWSER

WRITE = {"X-LLMSwitch": "1"}
CONTRACT = Path(__file__).resolve().parent.parent / "docs" / "contracts.md"


def shape(value: Any) -> Any:
    """The key names, for lists those of the first entry."""
    if isinstance(value, dict):
        return {key: shape(item) for key, item in value.items()}
    return [shape(value[0])] if isinstance(value, list) and value and isinstance(value[0], dict) else None


class ControlCase(RelayCase):
    """The tools of this computer are never looked at: ``self.drift`` is what would be found."""

    async def asyncSetUp(self) -> None:
        await super().asyncSetUp()
        self.drift = Drift([], [])
        self.looks: list[str] = []
        self.enterContext(mock.patch.object(control.drift, "look", self.look))

    def look(self, cfg: Any) -> Drift:
        self.looks.append(threading.current_thread().name)
        return self.drift

    async def status(self) -> dict[str, Any]:
        response = await self.client.get("/api/status")
        self.assertEqual(response.status_code, 200)
        return response.json()

    async def write(self, address: str, **values: Any) -> dict[str, Any]:
        response = await self.client.post("/api/" + address, json=values, headers=WRITE)
        self.assertEqual(response.status_code, 200, response.text)
        return response.json()

    async def refused(self, name: str, values: Any, status: int = 400) -> str:
        response = await self.client.post("/api/" + name, json=values, headers=WRITE)
        self.assertEqual(response.status_code, status, response.text)
        self.assertEqual(list(response.json()), ["error"])
        self.assertRegex(response.json()["error"], "[가-힣]")
        return response.json()["error"]


class TestAccess(ControlCase):
    async def test_page_is_served(self) -> None:
        await self.start_relay()
        response = await self.client.get("/")
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.headers["content-type"].startswith("text/html"))
        self.assertIn("/api/status", response.text)
        self.assertIn("frame-ancestors 'none'", response.headers["content-security-policy"])

    async def test_other_hosts_are_refused_everywhere(self) -> None:
        await self.start_relay()
        for path in ("/", "/api/status", "/api/translations"):
            with self.subTest(path=path):
                response = await self.client.get(path, headers={"host": "evil.test"})
                self.assertEqual(response.status_code, 403)
        values = {"role": "lead", "model": "inkling"}
        response = await self.client.post("/api/roles", json=values, headers={**WRITE, "host": "evil.test"})
        self.assertEqual(response.status_code, 403)
        self.assertEqual(self.relay.state.roles["lead"], "nemotron")

    async def test_writes_need_the_header(self) -> None:
        await self.start_relay()
        for name in ("roles", "preset", "limit", "translation", "measure"):
            for headers in ({}, {"X-LLMSwitch": "0"}):
                with self.subTest(name=name, headers=headers):
                    values = {"role": "lead", "model": "inkling", "name": "inkling", "parallel": 3, "on": False}
                    response = await self.client.post("/api/" + name, json=values, headers=headers)
                    self.assertEqual(response.status_code, 403)
                    self.assertRegex(response.json()["error"], "[가-힣]")
        self.assertEqual(self.relay.state.roles["lead"], "nemotron")
        self.assertEqual(self.relay.state.parallel["inkling"], 24)
        self.assertEqual(self.upstream.calls, [])
        self.assertEqual((await self.client.get("/api/roles")).status_code, 405)

    async def test_body_is_limited(self) -> None:
        await self.start_relay()
        await self.refused("roles", {"role": "lead", "model": "inkling", "more": "x" * 64 * 1024}, 413)
        self.assertEqual(self.relay.state.roles["lead"], "nemotron")


class TestSwitching(ControlCase):
    async def test_role_change_is_saved_and_survives_a_restart(self) -> None:
        await self.start_relay()
        status = await self.write("roles", role="lead", model="inkling")
        self.assertEqual(status["roles"]["lead"], "inkling")
        self.assertTrue(status["preset_modified"])
        await self.post(chat("lead"))
        self.assertEqual(self.upstream.models_called(), ["inkling"])
        saved = json.loads((data_dir() / "state.json").read_text(encoding="utf-8"))
        self.assertEqual(saved["roles"], {"lead": "inkling"})
        await self.stop_relay()
        await self.start_relay()
        self.assertEqual((await self.status())["roles"]["lead"], "inkling")

    async def test_preset_limit_and_translation(self) -> None:
        await self.start_relay()
        status = await self.write("preset", name="inkling")
        self.assertEqual((status["preset"], status["preset_modified"]), ("inkling", False))
        self.assertEqual(status["roles"]["lead"], "inkling")
        status = await self.write("limit", model="gemma", parallel=3)
        self.assertEqual({model["name"]: model["parallel"] for model in status["models"]}["gemma"], 3)
        self.assertEqual(self.relay.limiter.snapshot()["gemma"]["limit"], 3)
        status = await self.write("translation", model="nemotron", on=False)
        self.assertFalse(status["models"][0]["translate"])
        again = State.load(data_dir() / "state.json", load_config(self.cfg_path))
        self.assertEqual((again.preset, again.parallel["gemma"]), ("inkling", 3))
        self.assertFalse(again.translate["nemotron"])

    async def test_mistakes_are_explained_and_change_nothing(self) -> None:
        await self.start_relay()
        before = await self.status()
        for name, values, word in (
            ("roles", {"role": "lead", "model": "llama"}, "nemotron"),
            ("roles", {"role": "boss", "model": "gemma"}, "review"),
            ("roles", {"role": "lead"}, "model"),
            ("roles", {"role": ["lead"], "model": "gemma"}, "role"),
            ("preset", {"name": "fast"}, "inkling"),
            ("limit", {"model": "gemma", "parallel": 0}, "512"),
            ("limit", {"model": "gemma", "parallel": "3"}, "512"),
            ("limit", {"model": "gemma", "parallel": True}, "512"),
            ("translation", {"model": "gemma", "on": True}, "번역"),
            ("translation", {"model": "nemotron", "on": "off"}, "on"),
            ("preset", ["inkling"], ""),
        ):
            with self.subTest(name=name, values=values):
                self.assertIn(word, await self.refused(name, values))
        response = await self.client.post("/api/preset", content=b"\xff{", headers=WRITE)
        self.assertEqual(response.status_code, 400)
        after = await self.status()
        for key in ("roles", "preset", "models"):
            self.assertEqual(after[key], before[key])

    async def test_model_added_to_the_config_can_be_chosen_at_once(self) -> None:
        await self.start_relay()
        text = self.cfg_path.read_text(encoding="utf-8")
        text += '[models.new]\nmodel_id = "org/new"\ncontext = 1000000\noutput = 1000\n'
        self.cfg_path.write_text(text, encoding="utf-8")
        status = await self.write("roles", role="build", model="new")
        self.assertEqual(status["roles"]["build"], "new")


class TestStatus(ControlCase):
    def cut(self, limit: int, output: int, model: str = "nemotron") -> None:
        rec = Record(ts=time.time(), model=model, cut=True, tools=True, limit=limit, output=output)
        self.relay.records.add(rec)

    def lengths(self, context: int, **outputs: int) -> None:
        """Rewrites the lengths of the models in config.toml."""
        text = self.cfg_path.read_text(encoding="utf-8")
        for name, output in outputs.items():
            head, mark, rest = text.partition("[models.%s]\n" % name)
            body, table, tail = rest.partition("\n[")
            body = re.sub(r"^(context|output) = .*\n?", "", body, flags=re.MULTILINE)
            text = head + mark + "context = %d\noutput = %d\n" % (context, output) + body + table + tail
        self.cfg_path.write_text(text, encoding="utf-8")

    async def test_cut_answers_name_the_lines_to_change(self) -> None:
        await self.start_relay()
        self.assertEqual((await self.status())["warnings"], [])
        self.lengths(1048576, nemotron=16384, inkling=16384)
        for model in ("nemotron", "nemotron", "gone"):  # "gone" was taken out of config.toml since
            self.cut(16384, 16384, model)
        (warning,) = (await self.status())["warnings"]
        # The tools are told the shortest answer of all models of a role, so one line alone would change nothing.
        for wanted in ("2건", "[models.nemotron]", "[models.inkling]", "output = 65536", "llm check", "llm install"):
            self.assertIn(wanted, warning)

    async def test_cut_answers_from_before_the_change_are_not_held_against_it(self) -> None:
        await self.start_relay()
        self.cut(16384, 16384)
        self.lengths(1048576, nemotron=65536, inkling=65536)
        self.assertEqual((await self.status())["warnings"], [])

    async def test_cut_answer_is_not_made_longer_than_the_context_allows(self) -> None:
        await self.start_relay()
        self.lengths(262144, nemotron=65536, inkling=65536)
        self.cut(65536, 65536)
        (warning,) = (await self.status())["warnings"]
        self.assertIn("작게 나누", warning)
        self.assertNotIn("output =", warning)

    async def test_cut_answer_that_the_tool_itself_kept_short(self) -> None:
        await self.start_relay()
        self.lengths(1048576, nemotron=65536, inkling=65536)
        self.cut(32000, 65536)
        (warning,) = (await self.status())["warnings"]
        for wanted in ("32000", "65536", "llm install"):
            self.assertIn(wanted, warning)
        self.assertNotIn("output =", warning)
        self.lengths(1048576, nemotron=65536, inkling=16384)  # why the tool was told so little
        (warning,) = (await self.status())["warnings"]
        self.assertIn("[models.inkling]", warning)
        self.assertNotIn("[models.nemotron]", warning)
        self.assertIn("output = 65536", warning)

    async def test_cut_answer_without_a_limit_was_cut_by_the_server(self) -> None:
        await self.start_relay()
        self.lengths(1048576, nemotron=65536, inkling=65536)
        self.cut(0, 65536)
        (warning,) = (await self.status())["warnings"]
        self.assertIn("서버 담당자", warning)
        self.assertNotIn("llm install", warning)

    async def test_role_with_a_model_that_takes_less_than_the_tools_expect(self) -> None:
        await self.start_relay()
        self.assertEqual((await self.status())["short_roles"], {})
        text = self.cfg_path.read_text(encoding="utf-8")
        text += '[models.small]\nmodel_id = "org/small"\ncontext = 65536\n'
        self.cfg_path.write_text(text, encoding="utf-8")
        status = await self.write("roles", role="build", model="small")
        self.assertEqual(list(status["short_roles"]), ["build"])
        self.assertIn("small", status["short_roles"]["build"])
        self.assertIn("46694", status["short_roles"]["build"])  # (65536 - 16384) * 95 %
        self.assertIn(status["short_roles"]["build"], status["warnings"])
        self.assertIn("대신 답하고", status["short_roles"]["build"])
        status = await self.write("roles", role="review", model="small")
        self.assertNotIn("대신 답하고", status["short_roles"]["review"])

    async def test_only_what_a_tool_can_send_is_listed_as_seen_or_not(self) -> None:
        await self.start_relay()
        seen = {(entry["tool"], entry["role"]) for entry in (await self.status())["seen"]}
        self.assertIn(("omo", "compact"), seen)
        self.assertNotIn(("claude", "compact"), seen)
        self.assertNotIn(("claude", "review"), seen)

    async def test_has_every_field_of_the_contract(self) -> None:
        block = re.search(r"`GET /api/status`:\n```json\n(.*?)```", CONTRACT.read_text(encoding="utf-8"), re.DOTALL)
        assert block is not None
        wanted = shape(json.loads(block[1]))
        self.drift = Drift([{"tool": "omo", "item": "agents.build.model", "ok": True}], [])
        await self.start_relay()
        await self.post(chat("lead"))
        await self.record()
        found = shape(await self.status())
        for key in ("roles", "short_roles", "presets", "roles_last_hour"):  # their keys are names of the config
            found[key] = wanted[key] = None
        self.assertEqual(found, wanted)

    async def test_numbers_of_models_and_unused_roles(self) -> None:
        await self.start_relay()
        before = time.time()
        await self.post(chat("build"), tool="omp")
        await self.record()
        status = await self.status()
        self.assertEqual(status["roles_last_hour"], {"lead": 0, "build": 1, "quick": 0, "review": 0, "compact": 0})
        models = {model["name"]: model for model in status["models"]}
        self.assertEqual(list(models), ["nemotron", "gemma", "inkling"])
        self.assertIsInstance(models["nemotron"]["median_first_ms"], int)
        self.assertIsNone(models["gemma"]["median_first_ms"])
        self.assertIsNone(models["nemotron"]["tokens_per_s"])  # two tokens say nothing
        self.relay.health.record_speed("gemma", 1000, 7.0, time.monotonic())
        self.assertEqual((await self.status())["models"][1]["tokens_per_s"], 142.9)
        self.assertEqual([models[name]["can_translate"] for name in models], [True, False, True])
        self.assertEqual(models["nemotron"]["model_id"], "org/nemotron")
        self.assertEqual(models["nemotron"]["provider"], "fake")
        seen = {(entry["tool"], entry["role"]): entry["last_ts"] for entry in status["seen"]}
        self.assertGreaterEqual(seen.pop(("omp", "build")), before - 1)
        self.assertEqual(set(seen.values()), {None})
        self.assertIn(("hermes", "review"), seen)
        self.assertNotIn(("claude", "review"), seen)  # Claude Code has no name for it
        self.assertEqual(status["recent"][0]["tool"], "omp")

    async def test_running_and_waiting(self) -> None:
        async def slow(call: Call) -> None:
            await release.wait()
            await answer_ok(call)

        release = asyncio.Event()
        self.upstream.answer = slow
        await self.start_relay(parallel=2)
        requests = [asyncio.create_task(self.post(chat("build"))) for _ in range(3)]
        await wait_until(lambda: self.slots_used() == 3)
        model = (await self.status())["models"][0]
        self.assertEqual((model["running"], model["waiting"]), (2, 1))
        release.set()
        await asyncio.gather(*requests)

    async def test_recent_is_newest_first_and_at_most_100(self) -> None:
        await self.start_relay()
        for number in range(120):
            self.relay.records.add(Record(ts=time.time(), id=str(number), tool="omo", role="lead"))
        recent = (await self.status())["recent"]
        self.assertEqual([entry["id"] for entry in recent], [str(number) for number in range(119, 19, -1)])

    async def test_path_stays_confirmed_when_its_record_is_gone(self) -> None:
        self.enterContext(mock.patch.object(records, "KEEP_RECENT", 10))  # 20 newer records push it out
        await self.start_relay()
        self.relay.records.add(Record(ts=5.0, tool="omo", role="review"))
        await self.status()
        for _ in range(20):
            self.relay.records.add(Record(ts=6.0, tool="omo", role="lead"))
        seen = {(entry["tool"], entry["role"]): entry["last_ts"] for entry in (await self.status())["seen"]}
        self.assertEqual((seen["omo", "review"], seen["omo", "lead"]), (5.0, 6.0))

    async def test_path_is_confirmed_while_nobody_looks_at_the_page(self) -> None:
        self.enterContext(mock.patch.object(records, "KEEP_RECENT", 10))
        await self.start_relay()
        self.relay.records.add(Record(ts=5.0, tool="omo", role="review"))
        for _ in range(20):
            self.relay.records.add(Record(ts=6.0, tool="omo", role="lead"))
        self.relay.records.add(Record(ts=4.0, tool="omo", role="lead"))  # arrived earlier, took longer
        seen = {(entry["tool"], entry["role"]): entry["last_ts"] for entry in (await self.status())["seen"]}
        self.assertEqual((seen["omo", "review"], seen["omo", "lead"]), (5.0, 6.0))

    async def test_slow_model_in_a_role_suggests_the_preset_that_avoids_it(self) -> None:
        self.assertEqual(control.SLOW_MS, 8000)
        await self.start_relay()
        for _ in range(10):
            self.relay.health.record("inkling", True, 8001, time.monotonic())
        status = await self.status()
        self.assertEqual([model["slow"] for model in status["models"]], [False, False, True])
        self.assertIsNone(status["suggested_preset"])  # it only reviews
        self.relay.state.use_preset("inkling")
        self.assertEqual((await self.status())["suggested_preset"], "nemotron")
        self.assertEqual(self.relay.state.preset, "inkling")  # never switched by itself
        status = await self.write("preset", name="nemotron")
        self.assertIsNone(status["suggested_preset"])
        self.assertEqual(status["warnings"], [])

    async def test_suggestion_is_the_nearest_preset_without_a_failing_model(self) -> None:
        roles = {"lead": "a", "build": "b", "quick": "c", "review": "a", "compact": "slow"}
        presets = {
            "far": {"lead": "b", "build": "c", "quick": "a", "review": "c", "compact": "c"},
            "near": {"lead": "a", "build": "b", "quick": "c", "review": "a", "compact": "a"},
        }
        self.assertEqual(control.suggested_preset(presets, roles, {"slow"}, set()), "near")
        presets["near"]["review"] = "down"
        self.assertEqual(control.suggested_preset(presets, roles, {"slow"}, {"down"}), "far")
        self.assertIsNone(control.suggested_preset(presets, roles, set(), {"a"}))

    async def test_a_slow_reviewer_is_no_reason_to_leave_a_preset(self) -> None:
        """Nobody stands in for it, and the presets without it have a reviewer that overlooks more."""
        roles = {"lead": "a", "build": "a", "quick": "a", "review": "slow", "compact": "a"}
        presets = {"it": roles, "slow": {**roles, "lead": "slow"}, "without": {**roles, "review": "a"}}
        self.assertIsNone(control.suggested_preset(presets, roles, {"slow"}, set()))
        self.assertEqual(control.suggested_preset(presets, presets["slow"], {"slow"}, set()), "it")
        self.assertEqual(control.suggested_preset(presets, presets["slow"], {"slow"}, {"slow"}), "without")

    async def test_translations_show_the_pairs(self) -> None:
        await self.start_relay()
        self.relay.pairs.add(tool="omo", model="nemotron", source="고쳐 줘 \ud800", english="Fix it")
        response = await self.client.get("/api/translations")
        pairs = response.json()["pairs"]
        self.assertEqual((pairs[0]["source"], pairs[0]["english"]), ("고쳐 줘 ?", "Fix it"))


class TestWarnings(ControlCase):
    async def test_quiet_when_all_is_well(self) -> None:
        await self.start_relay()
        await self.post(chat("lead"))
        await self.record()
        self.assertEqual((await self.status())["warnings"], [])

    async def test_config_problem(self) -> None:
        await self.start_relay()
        self.cfg_path.write_text("provider = ", encoding="utf-8")
        status = await self.status()
        self.assertEqual(len(status["config_problems"]), 1)
        self.assertEqual(status["warnings"], status["config_problems"])
        self.write_config()
        self.assertEqual((await self.status())["warnings"], [])

    async def test_failed_translation_and_korean_left(self) -> None:
        await self.start_relay()
        now = time.time()
        for record in (
            Record(ts=now, input="failed", hangul_left=True),
            Record(ts=now, input="failed"),
            Record(ts=now, input="hangul-left", hangul_left=True),
            Record(ts=now, input="translated", answer="failed"),
            Record(ts=now - 4000, input="failed"),
        ):
            self.relay.records.add(record)
        failed, left, answer = (await self.status())["warnings"]
        self.assertIn("2건", failed)
        self.assertIn("llm check", failed)
        self.assertIn("1건", left)
        self.assertIn("한국어", left)
        self.assertIn("1건", answer)

    async def test_drift_is_found_off_the_event_loop_and_kept(self) -> None:
        self.drift = Drift([{"tool": "omo", "item": "model", "ok": False}], ["omo 경고"])
        await self.start_relay()
        statuses = await asyncio.gather(*(self.status() for _ in range(5)))
        for status in statuses:
            self.assertEqual(status["routes"], self.drift.routes)
            self.assertIn("omo 경고", status["warnings"])
        self.assertEqual(len(self.looks), 1)
        self.assertNotIn(threading.main_thread().name, self.looks)
        self.write_config(parallel=5)  # a saved config counts at once
        await self.status()
        self.assertEqual(len(self.looks), 2)
        with mock.patch.object(control, "LOOK_S", 0):
            await self.status()
        self.assertEqual(len(self.looks), 3)

    async def test_status_survives_a_failing_look(self) -> None:
        await self.start_relay()
        with (
            mock.patch.object(drift, "look", side_effect=RuntimeError("secret text")),
            self.assertLogs("llmswitch.control") as logs,
        ):
            status = await self.status()
        self.assertEqual(status["routes"], [])
        (warning,) = status["warnings"]  # an empty page would look healthy
        self.assertIn("도구 설정", warning)
        self.assertIn("llm check", warning)
        self.assertNotIn("secret text", warning + "\n".join(logs.output))


class TestMeasure(ControlCase):
    async def test_asks_every_model_at_once_and_keeps_the_times(self) -> None:
        async def together(call: Call) -> None:
            arrived.append(call.model)
            await wait_until(lambda: len(arrived) == 3)
            await answer_ok(call)

        arrived: list[str] = []
        self.upstream.answer = together
        await self.start_relay()
        status = await self.write("measure")
        self.assertEqual(sorted(arrived), ["gemma", "inkling", "nemotron"])
        for model in status["models"]:
            self.assertIsInstance(model["median_first_ms"], int)
        self.assertEqual(status["recent"], [])
        for call in self.upstream.calls:
            self.assertEqual(call.headers["authorization"], "Bearer " + KEY)
            self.assertLessEqual(call.body["max_tokens"], 64)

    async def test_a_measurement_counts_more_than_what_was_slow_hours_ago(self) -> None:
        await self.start_relay()
        for _ in range(10):
            self.relay.health.record("inkling", True, 60000, time.monotonic() - 3601)
        status = await self.write("measure")
        inkling = next(model for model in status["models"] if model["name"] == "inkling")
        self.assertLess(inkling["median_first_ms"], 30000)
        self.assertFalse(inkling["slow"])

    async def test_names_the_model_that_did_not_answer(self) -> None:
        async def answer(call: Call) -> None:
            if call.model == "inkling":
                return await call.reply(500, {"error": "key %s" % KEY})
            await answer_ok(call)

        self.upstream.answer = answer
        await self.start_relay()
        error = await self.refused("measure", {}, 502)
        self.assertIn("inkling", error)
        self.assertNotIn("gemma", error)
        self.assertNotIn(KEY, error)
        first = {model["name"]: model["median_first_ms"] for model in (await self.status())["models"]}
        self.assertIsNone(first["inkling"])
        self.assertIsNotNone(first["gemma"])

    async def test_missing_key_is_named_without_a_call(self) -> None:
        await self.start_relay(key_env="LLMSWITCH_NO_SUCH_KEY")
        self.assertIn("LLMSWITCH_NO_SUCH_KEY", await self.refused("measure", {}, 502))
        self.assertEqual(self.upstream.calls, [])


# Appended to the real page: uses each kind of control once, as a person would.
DRIVER = """<script>
(async () => {
  const until = async (check) => { while (!check()) await new Promise((done) => setTimeout(done, 20)); };
  const $ = (selector) => document.querySelector(selector);
  const done = (text) => until(() => document.getElementById("done").textContent.includes(text));
  await until(() => $("#role-build"));
  $("#role-build").value = "inkling";
  $("#role-build").dispatchEvent(new Event("change", { bubbles: true }));
  await done("build");
  const limit = $("#models input[type=number]");
  limit.value = "7";
  limit.dispatchEvent(new Event("input", { bubbles: true }));
  limit.form.requestSubmit();
  await done("7");
  $("#models input[type=checkbox]").click();
  await done("껐습니다");
  $("#measure").click();
  await done("쟀습니다");
  await until(() => $("#models").textContent.includes("초"));
  [...document.querySelectorAll("#presets button")].find((b) => b.textContent.startsWith("inkling")).click();
})();
</script></body>"""


@unittest.skipUnless(BROWSER, "needs Edge or Chrome")
class TestPageWithRealAddresses(ControlCase):
    async def test_every_control_of_the_page_works(self) -> None:
        page = self.home / "page.html"
        page.write_text(control.PAGE.read_text(encoding="utf-8").replace("</body>", DRIVER), encoding="utf-8")
        await self.start_relay()
        command = [
            str(BROWSER),
            "--headless=new",
            "--disable-gpu",
            "--no-first-run",
            "--disable-extensions",
            "--disable-background-networking",
            "--host-resolver-rules=MAP * ~NOTFOUND , EXCLUDE 127.0.0.1",  # nothing leaves this computer
            "--user-data-dir=%s" % (self.home / "browser"),
            "--remote-debugging-port=0",  # without it headless mode ends as soon as the page has loaded
            str(self.client.base_url),
        ]
        with mock.patch.object(control, "PAGE", page):
            browser = subprocess.Popen(command, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            try:
                await wait_until(lambda: self.relay.state.preset == "inkling", 60)
            finally:
                browser.kill()
                browser.wait()
        state = self.relay.state
        self.assertEqual((state.parallel["nemotron"], state.translate["nemotron"]), (7, False))
        self.assertFalse(state.modified(self.relay.cfg))
        self.assertEqual(sorted(self.upstream.models_called()), ["gemma", "inkling", "nemotron"])


if __name__ == "__main__":
    unittest.main()
