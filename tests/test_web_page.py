"""Tests for the control page in a real headless browser. Skipped when Edge or Chrome is not installed."""

from __future__ import annotations

import copy
import json
import os
import queue
import shutil
import subprocess
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, cast

import llmswitch

PAGE = Path(llmswitch.__file__).parent / "web" / "index.html"
MODELS = ("nemotron", "inkling", "minimax")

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

    def __init__(self) -> None:
        super().__init__(("127.0.0.1", 0), PageHandler)
        self.status = copy.deepcopy(STATUS)
        self.result: queue.Queue[dict[str, Any]] = queue.Queue()
        page = PAGE.read_text(encoding="utf-8")
        self.page = page.replace("const POLL_MS = 2000;", "const POLL_MS = 50;").replace("</body>", DRIVER + "</body>")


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


@unittest.skipUnless(BROWSER, "needs Edge or Chrome")
class RoleCardTest(unittest.TestCase):
    def run_page(self) -> dict[str, Any]:
        server = PageServer()
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(thread.join)
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        folder = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)  # the browser lets go of it slowly
        self.addCleanup(folder.cleanup)
        command = [
            str(BROWSER),
            "--headless=new",
            "--disable-gpu",
            "--no-first-run",
            "--disable-extensions",
            "--disable-background-networking",
            "--host-resolver-rules=MAP * ~NOTFOUND , EXCLUDE 127.0.0.1",  # nothing leaves this computer
            "--user-data-dir=%s" % folder.name,
            "--remote-debugging-port=0",  # without it headless mode ends as soon as the page has loaded
            "http://127.0.0.1:%d/" % server.server_address[1],
        ]
        browser = subprocess.Popen(command, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        try:
            return server.result.get(timeout=60)
        except queue.Empty:
            self.fail("the page did not finish")
        finally:
            browser.kill()
            browser.wait()

    def test_card_shows_the_real_model_unless_its_list_is_open(self) -> None:
        # Every step keeps the focus on the select, as a browser does after a choice.
        self.assertEqual(
            self.run_page(),
            {
                "chosen": ["inkling", True],
                "changed outside after a choice": ["nemotron", True],
                "same model chosen again": ["inkling", True],
                "changed outside while the list is open": ["inkling", True],
                "list closed without a choice": ["minimax", True],
            },
        )


if __name__ == "__main__":
    unittest.main()
