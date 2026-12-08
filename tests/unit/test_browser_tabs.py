"""NS-20.2-2: Friday's browser lists its open tabs.

Before: a link that opened a new tab moved Friday onto it, and nothing could say which tabs were open, what each
one was, or which one Friday was on. Now browser_tabs lists them (number, title, address, and which one is
Friday's current tab). It only reads, so it is classed like browser_read. A tab's title is written by the page's
author, so the list is wrapped in the same untrusted-data markers as a page read.

Local pages on 127.0.0.1 in headless Chromium with a throwaway profile; nothing reaches the internet.
"""
from __future__ import annotations

import os
import re
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

# browser_session imports Playwright only inside the function that starts a browser, so these load without it.
from agent_friday.governance import action_gate
from agent_friday.services import approvals, browser_session as bs, taint

pytest.importorskip("playwright.sync_api")

PAGES = {
    "/start": """<!doctype html><html><head><title>Harbour timetable</title></head><body>
<p>Ferries</p><a href="/other" target="_blank">Winter sailings</a></body></html>""",
    "/other": "<!doctype html><title>Winter sailings</title><p>Second tab</p>",
}


class _Handler(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def do_GET(self):
        body = PAGES.get(self.path.split("?")[0])
        data = (body or "not found").encode("utf-8")
        self.send_response(200 if body else 404)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)


@pytest.fixture(scope="module")
def server():
    httpd = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{httpd.server_address[1]}"
    httpd.shutdown()


@pytest.fixture(scope="module")
def home(tmp_path_factory):
    h = tmp_path_factory.mktemp("friday-home")
    old = os.environ.get("FRIDAY_HOME")
    os.environ["FRIDAY_HOME"] = str(h)
    yield h
    if old is None:
        os.environ.pop("FRIDAY_HOME", None)
    else:
        os.environ["FRIDAY_HOME"] = old


@pytest.fixture()
def sess(home, tmp_path, monkeypatch):
    monkeypatch.setattr(approvals, "APPROVALS_FILE", tmp_path / "approvals.json")
    monkeypatch.setattr(approvals, "FRIDAY_DIR", tmp_path)
    monkeypatch.setattr(approvals, "_notify_pending", lambda rec: None)
    monkeypatch.setattr(bs, "_notify", lambda *a, **k: None)
    taint.reset()
    s = bs.BrowserSession(headless=True, allow_local=True)
    bs.use_session(s)
    yield s
    bs.use_session(None)          # shuts the session down
    taint.reset()


def _tab_lines(text: str) -> list:
    return [ln for ln in text.splitlines() if re.match(r"\[\d+\] ", ln)]


def _second_tab(sess, url: str) -> None:
    """A page opening a new tab, as a target=_blank link or window.open does: the context gains a page and
    Friday moves onto it (BrowserSession._on_page)."""
    def go():
        page = sess._ctx.new_page()
        page.goto(url, wait_until="domcontentloaded")
    sess.call(go)


def test_with_no_browser_open_it_says_so(home, monkeypatch):
    monkeypatch.setattr(bs, "_SESSION", None)
    assert "not open" in bs.tool_tabs()


def test_it_lists_every_open_tab_and_marks_the_current_one(sess, server):
    bs.tool_open(server + "/start")
    _second_tab(sess, server + "/other")
    tabs = bs.tool_tabs()
    assert tabs.startswith(bs.UNTRUSTED_OPEN) and tabs.rstrip().endswith(bs.UNTRUSTED_CLOSE)
    lines = _tab_lines(tabs)
    assert len(lines) == 2, tabs
    first, second = lines
    assert "Harbour timetable" in first and server + "/start" in first and "current" not in first
    assert "Winter sailings" in second and server + "/other" in second and "(current)" in second
    rows = sess.call(sess.op_tabs)
    assert [r["current"] for r in rows] == [False, True]
    assert [r["index"] for r in rows] == [1, 2]
    # Friday's own "[Friday] " title marker is not the page's title.
    assert [r["title"] for r in rows] == ["Harbour timetable", "Winter sailings"]


def test_a_closed_tab_leaves_the_list(sess, server):
    bs.tool_open(server + "/start")
    _second_tab(sess, server + "/other")
    sess.call(lambda: sess._page.close())
    rows = sess.call(sess.op_tabs)
    assert [r["title"] for r in rows] == ["Harbour timetable"]


def test_browser_tabs_is_a_governed_read():
    import agent_friday.services.agent as agent
    from agent_friday.services import crew_profiles
    assert "browser_tabs" in agent.CLAUDE_TOOL_HANDLERS
    assert agent.TOOL_RINGS["browser_tabs"] == agent.TOOL_RINGS["browser_read"]
    assert any(t.get("name") == "browser_tabs" for t in agent.CLAUDE_TOOLS)
    assert action_gate.known("browser_tabs")
    assert action_gate.classify("browser_tabs", {})[0] == action_gate.INTERNAL
    assert "browser_tabs" in crew_profiles.BROWSER_TOOLS
    assert "browser_tabs" in taint.TOOL_ROLES
