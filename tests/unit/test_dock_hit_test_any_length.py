"""Whatever the length of the dock, a dock button is hit where it is drawn.

The dock raises each button's icon, label and dot toward the viewer, and
Chromium hit-tests those raised layers through the dock's shared perspective
rather than the perspective of the button they belong to. So a raised icon took
clicks some way off where it was drawn: over the button to its left, by more
the further it sat from the dock's centre. On the shipped dock, at rest, a
third of News's width went to the icon of Messages, and the centre of News
missed that stretch by a few pixels. With Draft, Content and Studio retired the
row moved and the centre of News landed in it, so a click aimed at News by its
box (which is how Playwright aims, and how anything that measures before it
moves aims) reached Messages, and the two tests that open News failed.

The flat button is a plain 2D transform, which hit-tests where it is drawn, and
it holds everything drawn in it; the raised layers are drawing, not targets.
This checks the real page with the registry as shipped and shortened: at rest,
every point across every button hits that button, and a click on News opens
News.

Since the desktop redesign the dock is drawn only when window.FridayShell is
absent (index.html: `!window.FridayShell && ...dock`), which is the page's
fallback when static/friday_shell.js does not load; otherwise the sidebar takes
its place. The dock tests therefore serve an empty friday_shell.js to reach the
dock, and a last test checks that the sidebar, as shipped, opens News too.
"""
from __future__ import annotations

import functools
import json
import pathlib
import re
import socketserver
import threading

import pytest
from tests.keepalive_page_server import KeepAliveHandler

REPO = pathlib.Path(__file__).resolve().parents[2]
REGISTRY = REPO / "static" / "workspace_registry.js"

#: Workspaces taken out of the registry, as a registry change would: none (as
#: shipped), the three the Media workspace retires, and a much shorter dock.
#: One already gone (on a branch that retired it) is skipped, so the test runs
#: on any registry.
DOCKS = {
    "shipped": (),
    "media": ("draft", "content", "studio"),
    "short": ("draft", "content", "studio", "family", "health", "finance", "career", "futurespeak"),
}


def _registry_without(ids):
    # An entry is removed whole, by its braces: it holds nested objects (the
    # workspace's `boundary`), so "up to the first ]}" is not its end.
    text = REGISTRY.read_text(encoding="utf-8")
    for wid in ids:
        m = re.search(r'\n    \{"id": "%s",' % re.escape(wid), text)
        if not m:
            continue
        i, depth = text.index("{", m.start()), 0
        while True:
            depth += {"{": 1, "}": -1}.get(text[i], 0)
            i += 1
            if depth == 0:
                break
        if text[i:i + 1] == ",":
            i += 1
        text = text[:m.start()] + text[i:]
    return re.sub(r"\},\n  \]", "}\n  ]", text)


class _Handler(KeepAliveHandler):
    def log_message(self, *a):
        pass


@pytest.fixture(scope="module")
def browser():
    sync_api = pytest.importorskip("playwright.sync_api", reason="playwright is not installed")
    httpd = socketserver.ThreadingTCPServer(("127.0.0.1", 0), functools.partial(_Handler, directory=str(REPO)))
    httpd.daemon_threads = True
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    try:
        with sync_api.sync_playwright() as pw:
            try:
                b = pw.chromium.launch()
            except Exception as exc:                           # pragma: no cover
                pytest.skip("no chromium for playwright: %s" % exc)
            yield b, "http://127.0.0.1:%d" % httpd.server_address[1]
            b.close()
    finally:
        httpd.shutdown()
        httpd.server_close()


def _desktop(browser, retired, shell=False):
    b, base = browser
    ctx = b.new_context(viewport={"width": 1600, "height": 1000})
    page = ctx.new_page()
    errors = []
    page.on("pageerror", lambda e: errors.append(str(e)))
    registry = _registry_without(retired)
    page.route(re.compile(r".*/static/workspace_registry\.js(\?.*)?$"), lambda r: r.fulfill(
        status=200, content_type="application/javascript", body=registry))
    if not shell:
        # No FridayShell: the page falls back to the dock (see the docstring).
        page.route(re.compile(r".*/static/friday_shell\.js(\?.*)?$"), lambda r: r.fulfill(
            status=200, content_type="application/javascript", body="/* no shell: the dock fallback */"))
    page.route("**/api/desktop/events**", lambda r: r.fulfill(status=204, body=""))
    page.route("**/api/**", lambda r: r.fulfill(status=200, content_type="application/json",
                                                body=json.dumps({"status": "ok"})))
    page.route("**/api/settings", lambda r: r.fulfill(status=200, content_type="application/json",
                                                     body=json.dumps({"status": "ok", "settings": {}})))
    page.goto(base + "/index.html", wait_until="domcontentloaded")
    page.wait_for_selector('[data-testid="shell-sidebar"] [data-workspace="news"]' if shell
                           else '.dock-btn[data-ws="news"]', timeout=60000)
    assert page.evaluate("!!window.FridayShell") == shell
    page.evaluate("document.fonts.ready")
    page.wait_for_timeout(1000)
    return ctx, page, errors


# Every point across each button's row, at rest (the pointer has not moved, so
# nothing is magnified): which button does it hit?
_SCAN = """() => {
  const bs = Array.from(document.querySelectorAll('.dock-btn'));
  return bs.map(b => {
    const r = b.getBoundingClientRect(), y = r.top + r.height / 2, wrong = [];
    for (let x = Math.ceil(r.left) + 1; x < r.right - 1; x++) {
      const e = document.elementFromPoint(x, y), got = e && e.closest ? e.closest('.dock-btn') : null;
      if (got !== b) wrong.push(x + ':' + (got ? got.dataset.ws : (e ? e.tagName : 'nothing')));
    }
    return [b.dataset.ws, wrong.length, wrong.slice(0, 3)];
  });
}"""


@pytest.mark.parametrize("dock", sorted(DOCKS))
def test_every_point_of_every_dock_button_hits_that_button(browser, dock):
    ctx, page, errors = _desktop(browser, DOCKS[dock])
    try:
        rows = page.evaluate(_SCAN)
        assert len(rows) >= 8, rows
        wrong = ["%s: %d points hit something else, e.g. %s" % (w, n, ", ".join(eg)) for w, n, eg in rows if n]
        assert not wrong, "dock %r, at rest:\n  %s" % (dock, "\n  ".join(wrong))
        assert not errors, errors
    finally:
        ctx.close()


@pytest.mark.parametrize("dock", sorted(DOCKS))
def test_a_click_on_news_opens_news(browser, dock):
    ctx, page, errors = _desktop(browser, DOCKS[dock])
    try:
        page.click('.dock-btn[data-ws="news"]', timeout=10000)
        page.wait_for_selector('[data-fwin-max="news"]', timeout=10000)
        assert not errors, errors
    finally:
        ctx.close()


@pytest.mark.parametrize("dock", sorted(DOCKS))
def test_a_click_on_news_in_the_sidebar_opens_news(browser, dock):
    """The shipped page (FridayShell loaded) draws the sidebar, not the dock."""
    ctx, page, errors = _desktop(browser, DOCKS[dock], shell=True)
    try:
        assert page.locator(".dock-btn").count() == 0, "the dock is drawn beside the sidebar"
        page.click('[data-testid="shell-sidebar"] [data-workspace="news"]', timeout=10000)
        page.wait_for_selector('[data-fwin-max="news"]', timeout=10000)
        assert not errors, errors
    finally:
        ctx.close()
