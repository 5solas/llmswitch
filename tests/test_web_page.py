"""Tests for the control page in a real headless browser. Skipped when Edge or Chrome is not installed."""

from __future__ import annotations

import copy
import json
import os
import queue
import re
import shutil
import subprocess
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, cast

import llmswitch
from llmswitch.config import ROLES

PAGE = Path(llmswitch.__file__).parent / "web" / "index.html"
MODELS = ("nemotron", "inkling", "minimax", "gemma")

# Runs inside the page after its own script. Each step reports what the lead card shows.
DRIVER = """
<script>
(async () => {
  const seen = {};
  let count = 0;
  const until = async (check, what) => {
    for (const end = performance.now() + 10000; !check(); await new Promise((done) => setTimeout(done, 20))) {
      if (performance.now() > end) throw new Error("no " + what);
    }
  };
  const lead = () => document.getElementById("role-lead");
  // What `llm set lead <model>` does: the page learns of it only by polling.
  const outside = async (model) => {
    await fetch("/outside", { method: "POST", body: JSON.stringify({ model, count: ++count }) });
    await until(() => lead().closest(".role").textContent.includes(`최근 1시간 ${count}건`), "poll");
  };
  const note = (step) => { seen[step] = [lead().value, document.activeElement === lead()]; };
  // Only real input opens the list, which a page cannot produce, so the answer of the browser is replaced.
  const list = (open) => { lead().matches = (selector) => selector === ":open" && open; };
  const choose = async (model) => {
    lead().focus();
    lead().value = model;
    lead().dispatchEvent(new Event("change", { bubbles: true }));
    await until(() => document.getElementById("done").textContent.includes(model), "answer to the choice");
  };
  try {
    await until(lead, "page");
    seen.offered = [...lead().options].map((option) => option.value);
    await choose("inkling"); note("chosen");
    await outside("nemotron"); note("changed outside after a choice");
    await choose("inkling"); note("same model chosen again");
    list(true);
    await outside("minimax"); note("changed outside while the list is open");
    list(false);
    await outside("minimax"); note("list closed without a choice");
  } catch (error) { seen.error = String(error); }
  fetch("/result", { method: "POST", body: JSON.stringify(seen) });
})();
</script>
"""


# Keys of a closed select change its value at every press in Edge and Chrome; a choice with the mouse comes once.
KEYS_DRIVER = """
<script>
(async () => {
  const seen = {};
  const until = async (check, what) => {
    for (const end = performance.now() + 10000; !check(); await new Promise((done) => setTimeout(done, 20))) {
      if (performance.now() > end) throw new Error("no " + what);
    }
  };
  const pause = (ms) => new Promise((done) => setTimeout(done, ms));
  const lead = () => document.getElementById("role-lead");
  const done = () => document.getElementById("done").textContent;
  const press = (key) => lead().dispatchEvent(new KeyboardEvent("keydown", { key, bubbles: true }));
  // What the browser does with an arrow key on a closed select: the value moves and `change` fires at once.
  const arrow = (model) => { press("ArrowDown"); lead().value = model; lead().dispatchEvent(new Event("change", { bubbles: true })); };
  try {
    await until(lead, "page");
    lead().focus();
    arrow("inkling"); arrow("minimax");
    await pause(150);  // the page polls every 20 ms and must neither send nor undo the choice
    seen.passing = [lead().value, done() === ""];
    press("Enter");
    await until(() => done().includes("minimax"), "answer to Enter");
    seen.enter = [lead().value];
    // In Edge the default action of Enter on a closed list is to open it.
    const enter = () => {
      const event = new KeyboardEvent("keydown", { key: "Enter", bubbles: true, cancelable: true });
      lead().dispatchEvent(event);
      return event.defaultPrevented;
    };
    const nothingToConfirm = enter();
    arrow("nemotron");
    const confirming = enter();
    await until(() => done().includes("nemotron"), "answer to the second Enter");
    seen.opens = [!nothingToConfirm, !confirming];
    arrow("inkling");
    await pause(100);
    lead().blur();
    await until(() => done().includes("inkling"), "answer to blur");
    seen.blur = [lead().value];
    lead().focus();
    lead().dispatchEvent(new MouseEvent("pointerdown", { bubbles: true }));
    lead().value = "nemotron";
    lead().dispatchEvent(new Event("change", { bubbles: true }));
    await until(() => done().includes("nemotron"), "answer to the mouse");
    seen.mouse = [lead().value];
  } catch (error) { seen.error = String(error); }
  fetch("/result", { method: "POST", body: JSON.stringify(seen) });
})();
</script>
"""

# An arrow key on the closed list first, then the list is opened by a key and something is chosen in it, or not.
# The two halves run in two pages side by side; each starts as a fresh page does, with the role at nemotron.
OPEN_KEYS_DRIVER = """
<script>
(async () => {
  const seen = {};
  const until = async (check, what) => {
    for (const end = performance.now() + 10000; !check(); await new Promise((done) => setTimeout(done, 20))) {
      if (performance.now() > end) throw new Error("no " + what);
    }
  };
  const pause = (ms) => new Promise((done) => setTimeout(done, ms));
  const lead = () => document.getElementById("role-lead");
  const done = () => document.getElementById("done").textContent;
  const list = (open) => { lead().matches = (selector) => selector === ":open" && open; };
  const press = (key, more) => lead().dispatchEvent(new KeyboardEvent("keydown", { key, bubbles: true, ...more }));
  const pick = (model) => { lead().value = model; lead().dispatchEvent(new Event("change", { bubbles: true })); };
  const openers = {
    Space: () => press(" "),
    F4: () => press("F4"),
    "Alt+Down": () => press("ArrowDown", { altKey: true }),
    "Alt+Up": () => press("ArrowUp", { altKey: true }),
  };
  const PHASE = "PHASE";
  const ways = Object.entries(openers);
  const mouse = () => lead().dispatchEvent(new MouseEvent("pointerdown", { bubbles: true }));
  let step = "page";
  try {
    await until(lead, "page");
    lead().focus();
    if (PHASE === "choice") for (const [index, [name, open]] of ways.entries()) {
      step = name + ", then a choice";
      const model = index % 2 ? "nemotron" : "minimax";
      press("ArrowDown"); pick("inkling");
      open(); list(true);
      await pause(100);
      if (done().includes("inkling")) throw new Error("sent while the list was open");
      pick(model); list(false);
      await until(() => done().includes(model), "answer");
    }
    if (PHASE === "no choice") for (const [index, [name, open]] of [...ways, ["mouse", mouse]].entries()) {
      step = name + ", then no choice";
      const model = index % 2 ? "nemotron" : "inkling";
      press("ArrowDown"); pick(model);
      open(); list(true);
      await pause(100);
      if (done().includes(model)) throw new Error("sent while the list was open");
      list(false);
      await until(() => done().includes(model), "answer");
    }
    seen.focus = document.activeElement === lead();
  } catch (error) { seen.error = `${step}: ${error}`; }
  fetch("/result", { method: "POST", body: JSON.stringify(seen) });
})();
</script>
"""

RECENT = {
    "ts": 1.0,
    "id": "a",
    "tool": "omo",
    "requested": "build",
    "role": "build",
    "model": "nemotron",
    "upstream_model": "",
    "fallback_from": None,
    "status": 200,
    "error": "",
    "wait_ms": 0,
    "first_ms": 10,
    "total_ms": 20,
    "out_tokens": 1,
    "cut": False,
    "input": "translated",
    "answer": "",
    "hangul_left": False,
    "skipped": 0,
    "history_uncached": 0,
}

# The page is read, not driven: the result is the text of what it shows.
READ_DRIVER = """
<script>
(async () => {
  const seen = {};
  const until = async (check, what) => {
    for (const end = performance.now() + 10000; !check(); await new Promise((done) => setTimeout(done, 20))) {
      if (performance.now() > end) throw new Error("no " + what);
    }
  };
  try {
    await until(() => document.querySelectorAll("#recent tr").length === 4, "rows");
    seen.rows = [...document.querySelectorAll("#recent tr")].map((row) => row.textContent);
    await until(() => document.querySelector(".switch input:disabled"), "disabled switch");
    const input = document.querySelector(".switch input:disabled");
    seen.switch = input.closest("td, tr").textContent + "|" + (input.getAttribute("aria-description") || "");
  } catch (error) { seen.error = String(error); }
  fetch("/result", { method: "POST", body: JSON.stringify(seen) });
})();
</script>
"""

STATUS: dict[str, Any] = {
    "version": "0.1.0",
    "pid": 1,
    "started_ts": 0.0,
    "config_path": "",
    "config_problems": [],
    "roles": {"lead": "nemotron"},
    "preset": "nemotron",
    "preset_modified": False,
    "presets": {"nemotron": {"lead": "nemotron"}},
    "models": [
        {
            "name": name,
            "model_id": "",
            "provider": "deepinfra",
            "roles": ["quick"] if name == "gemma" else list(ROLES),
            "thinking": "high",
            "context": 262144,
            "translate": True,
            "can_translate": True,
            "parallel": 24,
            "running": 0,
            "waiting": 0,
            "cooling": False,
            "median_first_ms": None,
            "slow": False,
            "tokens_per_s": None,
        }
        for name in MODELS
    ],
    "roles_last_hour": {"lead": 0},
    "suggested_preset": None,
    "warnings": [],
    "routes": [],
    "seen": [],
    "recent": [],
}


def find_browser() -> str | None:
    for variable in ("PROGRAMFILES(X86)", "PROGRAMFILES"):
        for part in ("Microsoft/Edge/Application/msedge.exe", "Google/Chrome/Application/chrome.exe"):
            path = Path(os.environ.get(variable, "")) / part
            if path.is_absolute() and path.is_file():
                return str(path)
    names = ("google-chrome", "chromium", "chromium-browser", "microsoft-edge")
    return next((found for name in names if (found := shutil.which(name))), None)


class PageServer(ThreadingHTTPServer):
    """Serves the real page with DRIVER added, a status that can be changed, and collects the result."""

    daemon_threads = True

    def __init__(self, driver: str, status: dict[str, Any]) -> None:
        super().__init__(("127.0.0.1", 0), PageHandler)
        self.status = copy.deepcopy(status)
        self.result: queue.Queue[dict[str, Any]] = queue.Queue()
        self.writes: list[str] = []  # the models of the role changes the page sent
        page = PAGE.read_text(encoding="utf-8")
        self.page = page.replace("const POLL_MS = 2000;", "const POLL_MS = 20;").replace("</body>", driver + "</body>")


class PageHandler(BaseHTTPRequestHandler):
    @property
    def page_server(self) -> PageServer:
        return cast(PageServer, self.server)

    def do_GET(self) -> None:
        if self.path == "/":
            self.answer(self.page_server.page, "text/html; charset=utf-8")
        else:
            self.answer(json.dumps(self.page_server.status), "application/json")

    def do_POST(self) -> None:
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        if self.path == "/result":
            self.page_server.result.put(body)
        else:
            self.page_server.status["roles"] = {"lead": body["model"]}
            if self.path == "/api/roles":
                self.page_server.writes.append(body["model"])
            if self.path == "/outside":
                self.page_server.status["roles_last_hour"] = {"lead": body["count"]}
        self.answer(json.dumps(self.page_server.status), "application/json")

    def answer(self, text: str, kind: str) -> None:
        data = text.encode()
        self.send_response(200)
        self.send_header("Content-Type", kind)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def log_message(self, format: str, *args: object) -> None:
        pass


BROWSER = find_browser()


class Page:
    """A browser on a server of its own. It starts at once, so that the pages run side by side."""

    def __init__(self, driver: str, status: dict[str, Any] = STATUS) -> None:
        self.server = PageServer(driver, status)
        self.thread = threading.Thread(target=self.server.serve_forever, args=(0.01,), daemon=True)
        self.thread.start()
        self.folder = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)  # the browser lets go of it slowly
        command = [
            str(BROWSER),
            "--headless=new",
            "--disable-gpu",
            "--no-first-run",
            "--disable-extensions",
            "--disable-background-networking",
            "--host-resolver-rules=MAP * ~NOTFOUND , EXCLUDE 127.0.0.1",  # nothing leaves this computer
            "--user-data-dir=%s" % self.folder.name,
            "--remote-debugging-port=0",  # without it headless mode ends as soon as the page has loaded
            "http://127.0.0.1:%d/" % self.server.server_address[1],
        ]
        self.browser = subprocess.Popen(command, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

    def result(self) -> dict[str, Any]:
        try:
            return self.server.result.get(timeout=60)
        except queue.Empty:
            raise AssertionError("the page did not finish") from None

    def close(self) -> None:
        self.browser.kill()  # a second time does no harm
        self.browser.wait()
        self.server.shutdown()
        self.thread.join()
        self.server.server_close()
        self.folder.cleanup()


@unittest.skipUnless(BROWSER, "needs Edge or Chrome")
class WordsTest(unittest.TestCase):
    def test_every_role_and_every_kind_of_input_has_korean_words(self) -> None:
        text = PAGE.read_text(encoding="utf-8")
        for role in ROLES:
            self.assertRegex(text, r'\n  %s: \["[^"]*[가-힣]' % role)
        contract = (Path(__file__).resolve().parent.parent / "docs" / "contracts.md").read_text(encoding="utf-8")
        kinds = re.search(r"`Record\.input` values: `([^`]+)`", contract)
        assert kinds is not None
        for kind in kinds[1].split():
            self.assertRegex(text, r'"%s": "[^"]*[가-힣]' % kind)


class RoleCardTest(unittest.TestCase):
    pages: dict[str, Page]

    @classmethod
    def setUpClass(cls) -> None:
        recent = copy.deepcopy(STATUS)
        recent["models"][0]["can_translate"] = False
        recent["recent"] = [
            {**RECENT, "skipped": 2, "history_uncached": 3, "answer": "corrected"},
            {**RECENT, "answer": "korean", "cut": True},
            {**RECENT, "answer": "failed"},
            {**RECENT, "answer": "not-checked"},
        ]
        cls.pages = {}
        cls.addClassCleanup(cls.close_pages)
        for name, driver, status in (
            ("card", DRIVER, STATUS),
            ("keys", KEYS_DRIVER, STATUS),
            ("choice", OPEN_KEYS_DRIVER.replace('"PHASE"', '"choice"'), STATUS),
            ("no_choice", OPEN_KEYS_DRIVER.replace('"PHASE"', '"no choice"'), STATUS),
            ("recent", READ_DRIVER, recent),
        ):
            cls.pages[name] = Page(driver, status)

    @classmethod
    def close_pages(cls) -> None:
        for page in cls.pages.values():  # all of them let go at the same time
            page.browser.kill()
        for page in cls.pages.values():
            page.close()

    def test_card_shows_the_real_model_unless_its_list_is_open(self) -> None:
        # Every step keeps the focus on the select, as a browser does after a choice.
        self.assertEqual(
            self.pages["card"].result(),
            {
                "offered": ["nemotron", "inkling", "minimax"],  # gemma only has "quick"
                "chosen": ["inkling", True],
                "changed outside after a choice": ["nemotron", True],
                "same model chosen again": ["inkling", True],
                "changed outside while the list is open": ["inkling", True],
                "list closed without a choice": ["minimax", True],
            },
        )

    def test_keys_apply_on_enter_or_blur_and_the_mouse_at_once(self) -> None:
        result = self.pages["keys"].result()
        self.assertEqual(
            result,
            {
                "passing": ["minimax", True],
                "enter": ["minimax"],
                "opens": [True, False],
                "blur": ["inkling"],
                "mouse": ["nemotron"],
            },
        )
        self.assertEqual(self.pages["keys"].server.writes, ["minimax", "nemotron", "inkling", "nemotron"])

    def test_a_list_opened_after_an_arrow_key_applies_when_it_closes(self) -> None:
        chosen, kept = self.pages["choice"], self.pages["no_choice"]
        self.assertEqual(chosen.result(), {"focus": True})
        self.assertEqual(kept.result(), {"focus": True})
        self.assertEqual(chosen.server.writes, ["minimax", "nemotron"] * 2)
        self.assertEqual(kept.server.writes, ["inkling", "nemotron"] * 2 + ["inkling"])

    def test_recent_list_explains_skipped_history_and_answer(self) -> None:
        result = self.pages["recent"].result()
        self.assertNotIn("error", result)
        first, korean, failed, unchecked = result["rows"]
        self.assertIn("2곳", first)
        self.assertIn("답이 최대 길이에서 잘림", korean)
        self.assertNotIn("잘림", first)
        self.assertIn("3", first)
        self.assertIn("고쳐", first)
        self.assertIn("한국어로 답함", korean)
        self.assertNotIn("곳", korean)
        self.assertIn("고치지 못함", failed)
        self.assertIn("확인하지 않음", unchecked)
        for row in result["rows"]:
            for raw in ("corrected", "korean", "failed", "not-checked", "history", "skipped"):
                self.assertNotIn(raw, row)
        self.assertIn("번역을 맡", result["switch"])


if __name__ == "__main__":
    unittest.main()
