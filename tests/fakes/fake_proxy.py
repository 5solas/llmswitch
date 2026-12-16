"""A fake company proxy on loopback that answers every request itself, whatever server it was meant for."""

from __future__ import annotations

import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any


class FakeProxy:
    def __init__(self, status: int) -> None:
        self.status = status
        self.requests: list[str] = []  # "GET http://host/path" or "CONNECT host:443"

    def __enter__(self) -> FakeProxy:
        owner = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, format: str, *args: Any) -> None:
                return

            def refuse(self) -> None:
                owner.requests.append("%s %s" % (self.command, self.path))
                self.rfile.read(int(self.headers.get("Content-Length", 0)))
                page = b"<html>blocked</html>"
                self.send_response(owner.status)
                self.send_header("Content-Type", "text/html")
                self.send_header("Content-Length", str(len(page)))
                self.end_headers()
                self.wfile.write(page)

            do_GET = do_POST = do_CONNECT = refuse

        self._server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = "http://user:proxy-password@127.0.0.1:%d" % self._server.server_address[1]
        threading.Thread(target=self._server.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True).start()
        return self

    def __exit__(self, *_: object) -> None:
        self._server.shutdown()
        self._server.server_close()
