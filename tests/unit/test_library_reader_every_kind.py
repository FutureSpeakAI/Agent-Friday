"""The Library Reader opens every kind of document it lists, not only PDFs (VIEWERS V1, 2026-12-06).

Live b172: pressing Open on a Markdown, text or JSON document showed "no page image for this document" and no text,
because the Reader treated every document opened without a chosen paragraph as a PDF (library_reader.js
`isPdf = b ? b.page_image : !!doc`). The raw file was fetched and never shown.

Each test opens a document the way the owner does (All documents -> double-click its row) in a real browser on the
served page, with the Library's reads stood in, and checks what is on screen. The Reader's rule stays: a document
is shown as text, nothing in it runs or loads a remote resource, and links stay text.
"""
import functools
import io
import json
import pathlib
import socketserver
import struct
import threading
import wave

import pytest
from tests.keepalive_page_server import KeepAliveHandler

REPO = pathlib.Path(__file__).resolve().parents[2]
INDEX = REPO / "index.html"

MD = ("# Planting notes\n\nWater the **tomatoes** at dawn.\n\n"
      "[a link](https://example.invalid/x) and ![remote](https://example.invalid/i.png)\n\n"
      "<script>window.__pwned = 1</script><img src=x onerror=\"window.__pwned = 2\">\n")
JSON_TEXT = json.dumps({"alpha": 1, "beta": [2, 3]}, indent=2)
DOCX_TITLE = "Quarterly letter"


def _wav() -> bytes:
    buf = io.BytesIO()
    with wave.open(buf, "wb") as w:
        w.setnchannels(1); w.setsampwidth(2); w.setframerate(8000)
        w.writeframes(struct.pack("<h", 0) * 4000)          # half a second of silence
    return buf.getvalue()


DOCS = {
    1: {"title": "Planting notes", "kind": "markdown", "ext": "md", "body": MD.encode(), "type": "text/plain; charset=utf-8"},
    2: {"title": "settings dump", "kind": "code", "ext": "json", "body": JSON_TEXT.encode(), "type": "text/plain; charset=utf-8"},
    3: {"title": "Morning memo", "kind": "media", "ext": "wav", "body": _wav(), "type": "audio/wav"},
    4: {"title": DOCX_TITLE, "kind": "docx", "ext": "docx", "body": b"PK\x03\x04", "type": "application/octet-stream"},
}


def _detail(n):
    d = DOCS[n]
    return {"id": "d:%d" % n, "title": d["title"], "kind": d["kind"], "ext": d["ext"], "pages": None, "shelf": "open",
            "size": len(d["body"]), "indexed_at": 0, "ocr_pages": 0, "cloud_grant": False, "cited_in": 0,
            "has_page_images": d["kind"] == "pdf", "folder": "Notes"}


STATUS = {"status": "ok", "counts": {"indexed": len(DOCS), "queued": 0, "failed": 0, "skipped": 0, "total": len(DOCS)},
          "scopes": [], "failures": [], "skipped": [], "reading": 0, "paused": False, "waiting_because": None,
          "vault": {"documents": 0, "unlocked": False}, "index_encrypted": False, "index_key_protection": "",
          "empty": False, "kg_learn": "off", "tracked": {"on": False}}
TREE = {"status": "ok", "truncated": False, "locked": 0, "nodes": [
    {"id": "d:%d" % n, "kind": "document", "title": d["title"], "ext": d["ext"], "pages": None, "parent": None,
     "shelf": "open", "size": len(d["body"]), "year": None, "ocr": False, "indexed_at": 0} for n, d in DOCS.items()]}


class _Handler(KeepAliveHandler):
    def do_GET(self):                                          # noqa: N802
        if self.path.split("?")[0] == "/index.html":
            body = INDEX.read_bytes()
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return
        super().do_GET()

    def log_message(self, *a):
        pass


@pytest.fixture(scope="module")
def page():
    sync_api = pytest.importorskip("playwright.sync_api", reason="playwright is not installed")
    httpd = socketserver.ThreadingTCPServer(("127.0.0.1", 0), functools.partial(_Handler, directory=str(REPO)))
    httpd.daemon_threads = True
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    url = "http://127.0.0.1:%d/index.html" % httpd.server_address[1]
    asked = []
    try:
        with sync_api.sync_playwright() as pw:
            try:
                browser = pw.chromium.launch(args=["--use-gl=angle", "--use-angle=swiftshader",
                                                   "--enable-unsafe-swiftshader", "--autoplay-policy=no-user-gesture-required"])
            except Exception as exc:                           # pragma: no cover
                pytest.skip("no chromium for playwright: %s" % exc)
            pg = browser.new_page(viewport={"width": 1440, "height": 900})
            pg.route("**/api/settings**", lambda r: r.fulfill(
                status=200, content_type="application/json", body='{"status":"ok","settings":{}}'))

            def ok(body):
                return lambda route: route.fulfill(status=200, content_type="application/json", body=json.dumps(body))

            def library(route):
                path = route.request.url.split("/api/library/", 1)[1].split("?")[0]
                asked.append(path)
                head, _, rest = path.partition("/")
                if head == "status":
                    return ok(STATUS)(route)
                if head == "tree":
                    return ok(TREE)(route)
                if head == "document" and rest.isdigit() and int(rest) in DOCS:
                    return ok({"status": "ok", "document": _detail(int(rest))})(route)
                if head == "raw" and rest.isdigit() and int(rest) in DOCS:
                    d = DOCS[int(rest)]
                    return route.fulfill(status=200, content_type=d["type"], body=d["body"])
                return route.fulfill(status=404, content_type="application/json",
                                     body='{"status":"denied","error":"no page image for this document"}')

            pg.route("**/api/library/**", library)
            pg.route("**/example.invalid/**", lambda r: (asked.append("REMOTE " + r.request.url), r.abort()))
            pg.goto(url, wait_until="domcontentloaded")
            pg.wait_for_function("() => typeof window.fridayOpenWorkspace === 'function'", timeout=60000)
            pg.evaluate("() => window.fridayOpenWorkspace({ workspace: 'library' })")
            pg.get_by_role("navigation", name="Library").get_by_text("All documents", exact=True).click(timeout=30000)
            pg.asked = asked
            yield pg
            browser.close()
    finally:
        httpd.shutdown()


def _open(page, title):
    back = page.get_by_role("button", name="Back to the Library")
    if back.count() and back.first.is_visible():
        back.first.click()
    page.get_by_role("navigation", name="Library").get_by_text("All documents", exact=True).click()
    page.locator("tr, [role=row]").filter(has_text=title).first.dblclick(timeout=10000)
    return page.locator(".lr-root")


def test_markdown_opens_as_formatted_text_that_cannot_run_or_reach_out(page):
    reader = _open(page, "Planting notes")
    reader.get_by_role("heading", name="Planting notes").wait_for(timeout=10000)
    assert reader.locator("strong", has_text="tomatoes").count() == 1
    assert "no page image" not in reader.inner_text()
    page.wait_for_timeout(300)
    assert page.evaluate("window.__pwned") is None, "a script or handler in the document ran"
    assert reader.locator("script, img, iframe, a[href]").count() == 0, "the document kept something live"
    assert "a link" in reader.inner_text(), "a link's words should stay, as text"
    assert not [a for a in page.asked if a.startswith("REMOTE")], page.asked
    assert not [a for a in page.asked if a.startswith("page/1/")], "asked for a PDF page image of a Markdown file"


def test_json_opens_as_its_text(page):
    reader = _open(page, "settings dump")
    reader.locator("pre").filter(has_text='"alpha": 1').wait_for(timeout=10000)
    assert "no page image" not in reader.inner_text()
    assert not [a for a in page.asked if a.startswith("page/2/")]


def test_a_recording_opens_in_a_player_that_loads(page):
    reader = _open(page, "Morning memo")
    audio = reader.locator("audio")
    audio.wait_for(timeout=10000)
    page.wait_for_function("() => { const a = document.querySelector('.lr-root audio');"
                           " return a && a.src.startsWith('blob:') && a.readyState >= 1 && isFinite(a.duration); }",
                           timeout=10000)
    assert audio.evaluate("a => a.paused"), "a recording should wait for the owner to press play"
    assert not [a for a in page.asked if a.startswith("page/3/")]


def test_a_kind_without_a_viewer_says_so_plainly(page):
    reader = _open(page, DOCX_TITLE)
    reader.get_by_text("opens in its own app", exact=False).wait_for(timeout=10000)
    assert "no page image" not in reader.inner_text()
    assert not [a for a in page.asked if a.startswith("page/4/")]
