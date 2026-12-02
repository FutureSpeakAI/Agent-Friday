"""The browser tests' static page server, with its connections kept alive.

SimpleHTTPRequestHandler speaks HTTP/1.0 by default and closes after every response, and even on HTTP/1.1
its 404 (send_error) adds "Connection: close". The Friday page fetches about a hundred files when it loads
and then polls /api/* endpoints a static server does not have (about five a second), so every page a test
loaded used a new connection per request, each held in TIME_WAIT for two minutes. Over a FULL suite that
used up the host's ephemeral ports (b153, 12-02: Windows Tcpip event 4231, Playwright
net::ERR_NO_BUFFER_SPACE). Held by tests/unit/test_page_servers_keep_connections_alive.py.
"""
from __future__ import annotations

import http.server
from http import HTTPStatus


class KeepAliveHandler(http.server.SimpleHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def send_error(self, code, message=None, explain=None):
        # A 404 for a GET or HEAD that parsed cleanly leaves nothing unread on the connection, so answer it
        # and keep the connection. Anything else (a bad request line, an unsupported method with a body
        # we did not read) closes, as the standard handler does.
        if code == HTTPStatus.NOT_FOUND and self.command in ("GET", "HEAD") and not self.close_connection:
            body = b"not found"
            self.send_response(code, message)
            self.send_header("Content-Type", "text/plain")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            if self.command == "GET":
                self.wfile.write(body)
            return
        super().send_error(code, message, explain)

    def log_message(self, *_args):
        pass
