"""The browser tests' page servers reuse their connections (tests/keepalive_page_server.KeepAliveHandler).

Found 12-02 (b153 FULL gate): ten tests/unit/test_avatar_center.py tests errored with Playwright's
net::ERR_NO_BUFFER_SPACE, and Windows logged Tcpip event 4231 at the same minute: the host had run out of
ephemeral TCP ports. The page servers were SimpleHTTPRequestHandler on its default HTTP/1.0, which closes
after every response. Measured: one load of index.html took 102 connections for 102 requests, and the
loaded page then polls /api/* endpoints a static server does not have, about five a second, each 404 on a
new connection (even on HTTP/1.1 the standard 404 adds "Connection: close"). Every one of those sits in
TIME_WAIT for two minutes, and a FULL suite loads the page hundreds of times.

Held here:
  * a real page, loaded and left polling, opens a handful of connections, not one per request;
  * a 404 for a clean GET keeps the connection; a malformed request still closes it;
  * every test page server that serves the whole Friday page uses KeepAliveHandler, so a new one cannot regress.
"""
from __future__ import annotations

import ast
import functools
import pathlib
import socket
import socketserver
import threading
import time
import warnings

import pytest

from tests.keepalive_page_server import KeepAliveHandler
from tests.unit import avatar_center_page

REPO = pathlib.Path(__file__).resolve().parents[2]
#: Chromium keeps at most 6 connections per host; a few more covers a preconnect or a retry.
MAX_CONNECTIONS = 12
#: How long the loaded page is left polling its /api/* endpoints (404 here) before counting.
POLL_S = 5.0


class _CountingServer(socketserver.ThreadingTCPServer):
    daemon_threads = True

    def __init__(self, *a, **k):
        self.accepted = 0
        super().__init__(*a, **k)

    def process_request(self, request, client_address):
        self.accepted += 1
        super().process_request(request, client_address)


def _serve(handler):
    httpd = _CountingServer(("127.0.0.1", 0), functools.partial(handler, directory=str(REPO)))
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    return httpd


def test_a_loaded_page_left_polling_reuses_a_few_connections():
    sync_api = pytest.importorskip("playwright.sync_api", reason="playwright is not installed")
    counted = []

    class _Counting(avatar_center_page._Handler):
        def handle_one_request(self):
            super().handle_one_request()
            if self.raw_requestline:
                counted.append(self.raw_requestline)

    httpd = _serve(_Counting)
    try:
        with sync_api.sync_playwright() as pw:
            try:
                b = pw.chromium.launch(args=["--use-gl=angle", "--use-angle=swiftshader",
                                             "--enable-unsafe-swiftshader"])
            except Exception as exc:                            # pragma: no cover
                pytest.skip("no chromium for playwright: %s" % exc)
            try:
                page = b.new_page()
                page.goto("http://127.0.0.1:%d/index.html" % httpd.server_address[1], wait_until="load",
                          timeout=120000)
                time.sleep(POLL_S)
            finally:
                b.close()
    finally:
        httpd.shutdown()
        httpd.server_close()
    # The page really loaded and polled through this server, so a low count means reuse, not a short page.
    assert len(counted) > 30, "the page made only %d requests: not the whole Friday page" % len(counted)
    assert httpd.accepted <= MAX_CONNECTIONS, (
        "%d connections for %d requests: the page server closes connections it could keep"
        % (httpd.accepted, len(counted)))


def _exchange(port, payload: bytes, reads: int) -> list:
    """Send `payload` on one connection; return each response's status line, or 'closed'."""
    out = []
    with socket.create_connection(("127.0.0.1", port), timeout=5) as s:
        s.sendall(payload)
        f = s.makefile("rb")
        for _ in range(reads):
            status = f.readline()
            if not status:
                out.append("closed")
                break
            length = 0
            while True:
                line = f.readline()
                if line in (b"\r\n", b"\n", b""):
                    break
                if line.lower().startswith(b"content-length:"):
                    length = int(line.split(b":", 1)[1])
            f.read(length)
            out.append(status.decode().strip())
    return out


def test_a_404_keeps_the_connection_and_any_other_error_closes_it():
    httpd = _serve(KeepAliveHandler)
    try:
        port = httpd.server_address[1]
        two = (b"GET /api/processes HTTP/1.1\r\nHost: x\r\n\r\n"
               b"GET /api/tasks HTTP/1.1\r\nHost: x\r\n\r\n")
        def codes(got):
            return [g if g == "closed" else g.split()[1] for g in got]

        assert codes(_exchange(port, two, 2)) == ["404", "404"]
        # Any other error (here a method the server does not have, whose body it would not read) is
        # answered and then closed, as the standard handler does.
        other = b"BREW /index.html HTTP/1.1\r\nHost: x\r\n\r\nGET /index.html HTTP/1.1\r\nHost: x\r\n\r\n"
        assert codes(_exchange(port, other, 2)) == ["501", "closed"]
    finally:
        httpd.shutdown()
        httpd.server_close()


def _whole_page_handler_classes():
    """(file, class) for every request-handler class in a tests/ file that serves the whole Friday page."""
    out = []
    for path in sorted((REPO / "tests").rglob("*.py")):
        if path.name == "keepalive_page_server.py":
            continue
        src = path.read_text(encoding="utf-8-sig", errors="replace")   # some test files start with a BOM
        if not ("index.html" in src or "app.html" in src):
            continue
        with warnings.catch_warnings():   # another file's escape-sequence warning is not this test's business
            warnings.simplefilter("ignore", SyntaxWarning)
            tree = ast.parse(src)
        for node in ast.walk(tree):
            if isinstance(node, ast.ClassDef):
                bases = {b.attr if isinstance(b, ast.Attribute) else getattr(b, "id", None) for b in node.bases}
                if bases & {"SimpleHTTPRequestHandler", "KeepAliveHandler"}:
                    out.append((path, node, bases))
    return out


def test_every_whole_page_server_in_the_tests_keeps_connections_alive():
    handlers = _whole_page_handler_classes()
    assert len(handlers) >= 20, "found only %d page servers: the scan is looking in the wrong place" % len(handlers)
    old = ["%s:%d %s" % (p.relative_to(REPO).as_posix(), n.lineno, n.name) for p, n, bases in handlers
           if "SimpleHTTPRequestHandler" in bases]
    assert not old, ("these page servers close after every response; subclass "
                     "tests.keepalive_page_server.KeepAliveHandler instead:\n" + "\n".join(old))
