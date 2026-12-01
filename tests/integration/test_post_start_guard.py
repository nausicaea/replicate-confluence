"""post-start against an instance without the test instance marker: no write request (rule 3)."""

from __future__ import annotations

import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

import pytest

from replicate_confluence import cli


def test_post_start_refuses_instance_without_marker(monkeypatch: pytest.MonkeyPatch) -> None:
    """post-start sends only GET /status and GET /login.action, then stops."""
    methods: list[tuple[str, str]] = []

    class Handler(BaseHTTPRequestHandler):
        """Mock production instance (no marker)."""

        def log_message(self, *args: Any) -> None:
            """Do not log."""

        def reply(self, body: str, ctype: str = "application/json") -> None:
            """Send the body."""
            b = body.encode()
            self.send_response(200)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(b)))
            self.end_headers()
            self.wfile.write(b)

        def do_GET(self) -> None:
            """Handle GET."""
            methods.append(("GET", self.path))
            if self.path == "/status":
                return self.reply('{"state":"RUNNING"}')
            if self.path == "/login.action":
                return self.reply("<html><body>PRODUCTION</body></html>", "text/html")
            self.reply("{}")

        def do_PUT(self) -> None:
            """Handle PUT."""
            methods.append(("PUT", self.path))
            self.reply("{}")

        def do_POST(self) -> None:
            """Handle POST."""
            methods.append(("POST", self.path))
            self.reply("{}")

    srv = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    monkeypatch.setenv("CONFLUENCE_TOKEN", "t")
    monkeypatch.delenv("NTFY_TOPIC", raising=False)
    try:
        with pytest.raises(SystemExit, match="test instance marker"):
            cli.main(["post-start", "--execute", "--yes", f"http://127.0.0.1:{srv.server_port}"])
    finally:
        srv.shutdown()
    assert methods == [("GET", "/status"), ("GET", "/login.action")], methods
