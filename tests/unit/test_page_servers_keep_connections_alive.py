"""The browser tests' page servers reuse their connections (HTTP/1.1 keep-alive).

Found 12-02 (b153 FULL gate): ten tests/unit/test_avatar_center.py tests errored with Playwright's
net::ERR_NO_BUFFER_SPACE, and Windows logged Tcpip event 4231 at the same minute: the host had run out of
ephemeral TCP ports. The page servers were SimpleHTTPRequestHandler on its default HTTP/1.0, which closes
the connection after every response. Loading index.html fetches every script, style and module, each on a
new connection that then sits in TIME_WAIT for two minutes (measured: about 400 per page load). A FULL suite
loads the page hundreds of times. With keep-alive the browser reuses its few connections.

Held here:
  * a real page load through the avatar tests' own handler opens a handful of connections, not hundreds;
  * every test page server that serves the whole Friday page speaks HTTP/1.1, so a new one cannot regress.
"""
from __future__ import annotations

import ast
import functools
import pathlib
import socketserver
import threading

import pytest

from tests.unit import avatar_center_page

REPO = pathlib.Path(__file__).resolve().parents[2]
#: Chromium keeps at most 6 connections per host; a few more covers a preconnect or a retry.
MAX_CONNECTIONS_PER_PAGE_LOAD = 12


class _CountingServer(socketserver.ThreadingTCPServer):
    daemon_threads = True

    def __init__(self, *a, **k):
        self.accepted = 0
        super().__init__(*a, **k)

    def process_request(self, request, client_address):
        self.accepted += 1
        super().process_request(request, client_address)


def test_a_page_load_reuses_a_few_connections():
    sync_api = pytest.importorskip("playwright.sync_api", reason="playwright is not installed")
    counted = []

    class _Counting(avatar_center_page._Handler):
        def handle_one_request(self):
            super().handle_one_request()
            if self.raw_requestline:
                counted.append(self.raw_requestline)

    httpd = _CountingServer(("127.0.0.1", 0), functools.partial(_Counting, directory=str(REPO)))
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    try:
        with sync_api.sync_playwright() as pw:
            try:
                b = pw.chromium.launch(args=["--use-gl=angle", "--use-angle=swiftshader",
                                             "--enable-unsafe-swiftshader"])
            except Exception as exc:                            # pragma: no cover
                pytest.skip("no chromium for playwright: %s" % exc)
            try:
                page = b.new_page()
                page.route("**/api/**", lambda r: r.fulfill(status=200, content_type="application/json", body="{}"))
                page.goto("http://127.0.0.1:%d/index.html" % httpd.server_address[1], wait_until="load",
                          timeout=120000)
            finally:
                b.close()
    finally:
        httpd.shutdown()
        httpd.server_close()
    # The page really loaded its parts through this server, so a low count means reuse, not a short page.
    assert len(counted) > 30, "the page fetched only %d files: not the whole Friday page" % len(counted)
    assert httpd.accepted <= MAX_CONNECTIONS_PER_PAGE_LOAD, (
        "%d connections for %d requests: the page server closes after every response (HTTP/1.0)"
        % (httpd.accepted, len(counted)))


def _page_server_handlers():
    """(file, class) for every SimpleHTTPRequestHandler subclass in tests/ whose file serves the whole page."""
    out = []
    for path in sorted((REPO / "tests").rglob("*.py")):
        src = path.read_text(encoding="utf-8", errors="replace")
        if "SimpleHTTPRequestHandler" not in src or not ("index.html" in src or "app.html" in src):
            continue
        for node in ast.walk(ast.parse(src)):
            if isinstance(node, ast.ClassDef) and any(
                    (isinstance(b, ast.Attribute) and b.attr == "SimpleHTTPRequestHandler")
                    or (isinstance(b, ast.Name) and b.id == "SimpleHTTPRequestHandler") for b in node.bases):
                out.append((path, node))
    return out


def _declares_http11(node: ast.ClassDef) -> bool:
    for stmt in node.body:
        if isinstance(stmt, ast.Assign) and any(isinstance(t, ast.Name) and t.id == "protocol_version"
                                                for t in stmt.targets):
            return isinstance(stmt.value, ast.Constant) and stmt.value.value == "HTTP/1.1"
    return False


def test_every_whole_page_server_in_the_tests_keeps_connections_alive():
    handlers = _page_server_handlers()
    assert len(handlers) >= 20, "found only %d page servers: the scan is looking in the wrong place" % len(handlers)
    old = ["%s:%d %s" % (p.relative_to(REPO).as_posix(), n.lineno, n.name) for p, n in handlers
           if not _declares_http11(n)]
    assert not old, "these page servers still close after every response (set protocol_version = 'HTTP/1.1'):\n" \
                    + "\n".join(old)
