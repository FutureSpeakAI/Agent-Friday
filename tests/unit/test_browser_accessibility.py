"""NS-20.2-8: Friday's browser exposes the page's accessibility tree.

browser_accessibility returns the page as the browser's own accessibility tree (role, name, value, nesting), the
structure a screen reader gets, so Friday can work a page its numbered element list describes poorly. It reads
only. It never shows a password: Chromium's tree carries a password as bullets, and the tool shows only
"(filled)". A payment or identity-number value is masked as browser_read masks it, and the text a field echoes
of its own value is not repeated. Playwright's aria_snapshot() is not used: it prints filled passwords and card
numbers in clear. The tree is the page author's text, so it is wrapped in the untrusted-data markers.

Local pages on 127.0.0.1 in headless Chromium with a throwaway profile; nothing reaches the internet.
"""
from __future__ import annotations

import os
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

# browser_session imports Playwright only inside the function that starts a browser, so these load without it.
from agent_friday.governance import action_gate
from agent_friday.services import approvals, browser_session as bs, taint

pytest.importorskip("playwright.sync_api")

SECRET_PW = "pw-SECRET-4471"
CARD = "4111111111114242"

PAGES = {
    "/form": """<!doctype html><html><head><title>Ferry booking</title></head><body>
<main><h1>Book a crossing</h1>
<nav aria-label="Steps"><ul><li>Route</li><li>Payment</li></ul></nav>
<form>
  <label>Full name <input name="full_name"></label>
  <label>Password <input type="password" name="pw"></label>
  <label>Card number <input name="card" autocomplete="cc-number"></label>
  <button>Continue</button>
</form></main></body></html>""",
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


def _filled(sess, server):
    bs.tool_open(server + "/form")

    def fill():
        sess._page.fill("input[name=full_name]", "Ada Example")
        sess._page.fill("input[name=pw]", SECRET_PW)      # the owner types this, in the test as in life
        sess._page.fill("input[name=card]", CARD)
    sess.call(fill)
    return bs.tool_accessibility()


def test_with_no_browser_open_it_says_so(home, monkeypatch):
    monkeypatch.setattr(bs, "_SESSION", None)
    assert "not open" in bs.tool_accessibility()


def test_it_gives_the_tree_with_roles_names_and_nesting(sess, server):
    out = _filled(sess, server)
    assert out.startswith(bs.UNTRUSTED_OPEN) and out.rstrip().endswith(bs.UNTRUSTED_CLOSE)
    assert 'heading "Book a crossing"' in out
    assert 'navigation "Steps"' in out
    assert 'button "Continue"' in out
    assert 'textbox "Full name": "Ada Example"' in out
    lines = out.splitlines()
    nav = next(ln for ln in lines if 'navigation "Steps"' in ln)
    item = next(ln for ln in lines if "listitem" in ln)
    assert len(item) - len(item.lstrip()) > len(nav) - len(nav.lstrip()), out     # nested under the nav


def test_a_password_is_only_ever_filled_and_a_card_number_is_masked(sess, server):
    out = _filled(sess, server)
    assert SECRET_PW not in out
    assert "•" * 4 + SECRET_PW[-4:] not in out and "•" * len(SECRET_PW) not in out
    pw = next(ln for ln in out.splitlines() if 'textbox "Password"' in ln)
    assert "(filled)" in pw
    assert CARD not in out and CARD[:8] not in out
    card = next(ln for ln in out.splitlines() if 'textbox "Card number"' in ln)
    assert "•••• 4242" in card
    # A field's own value is not echoed again as page text.
    assert out.count("Ada Example") == 1


def test_browser_accessibility_is_a_governed_read():
    import agent_friday.services.agent as agent
    from agent_friday.services import crew_profiles
    assert "browser_accessibility" in agent.CLAUDE_TOOL_HANDLERS
    assert agent.TOOL_RINGS["browser_accessibility"] == agent.TOOL_RINGS["browser_read"]
    assert any(t.get("name") == "browser_accessibility" for t in agent.CLAUDE_TOOLS)
    assert action_gate.known("browser_accessibility")
    assert action_gate.classify("browser_accessibility", {})[0] == action_gate.INTERNAL
    assert "browser_accessibility" in crew_profiles.BROWSER_TOOLS
    assert "browser_accessibility" in taint.TOOL_ROLES
