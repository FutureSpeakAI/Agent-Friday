"""What the broker sends a device is text the phone's own checks accept, in words a person reads (vc88 frames, 11-29).

PHONE-CHATS's Pixel vc88 frames: a workspace view drew nothing ("Your PC sent a view this phone won't draw (V8)"), a
Knowledge page's SOURCES showed raw Gmail message ids, and "Recently changed" showed raw ISO times that wrap. These tests
hold, on the PC where the text is made:
* a bare domain the phone refuses (friday-phone core A2uiProfile.PHONE_URL: a name with a common top-level part, or an
  sms: or content: address) never reaches a device: a domain becomes its name, and a row still holding a URL is dropped;
* every time the broker sends is friendly words (relative near now, a short date further away), never raw ISO;
* a source whose link label is only an opaque id reads as words.
Synthetic data only.
"""
import re
import unicodedata
from datetime import datetime, timedelta, timezone

import pytest

from agent_friday.services import a2ui_broker as broker
from agent_friday.services import a2ui_workspaces as aws
from agent_friday.tv_gateway import ws_blocks, ws_code, ws_knowledge

NOW = datetime(2026, 11, 29, 15, 0, 0, tzinfo=timezone.utc)
#: friday-phone core/src/main/java/ai/futurespeak/friday/a2ui/A2uiProfile.java PHONE_URL, verbatim in Python form.
PHONE_URL = re.compile(r"(?<![\w])(?:(?:sms|content)\s*:|[a-z0-9-]+\.(?:com|org|net|io|ai|dev|app|co|me|xyz|ru|cn|info|biz|gov|edu|tv|us|uk)(?![\w]))",
                       re.I)


def phone_refuses(text: str) -> bool:
    """The phone's own test: PHONE_URL on the text and on its NFKC form (A2uiProfile.hasUrl)."""
    return bool(PHONE_URL.search(text) or PHONE_URL.search(unicodedata.normalize("NFKC", text)))


def iso(delta: timedelta) -> str:
    return (NOW + delta).strftime("%Y-%m-%dT%H:%M:%SZ")


@pytest.fixture(autouse=True)
def clock(monkeypatch):
    monkeypatch.setattr(broker, "_now", lambda: NOW)


def page(title, when, line="notes"):
    return {"ref": "page:notes/x.md", "title": title, "line": line, "when": when}


def repo(name, detail):
    return {"ref": "repo:" + name.replace(".", "-"), "kind": "repo", "title": name, "line": detail, "when": None,
            "state": "clean", "thumb": None, "lives_on": "pc", "sensitivity": "personal", "taint": None}


def strings(value):
    if isinstance(value, str):
        yield value
    elif isinstance(value, dict):
        for v in value.values():
            yield from strings(v)
    elif isinstance(value, list):
        for v in value:
            yield from strings(v)


def rows_doc(ws, section):
    path = "/%s/%s" % (ws, section)
    return aws._surface([{"id": "root", "component": "record_table", "rows": {"@path": path}, "columns": ["title"]}],
                        {"b": {"path": path, "query": "ws.rows", "params": {"ws": ws, "section": section, "limit": 20}}})


# ── V8: the phone's stricter URL rule ──────────────────────────────────────

def test_a_bare_domain_becomes_its_name_and_nothing_the_phone_refuses_is_sent(monkeypatch):
    monkeypatch.setattr(ws_code, "pages", lambda s: [repo("garden", "outlet sample.com · main"),
                                                     repo("sample-site.ai", "deploy at sample-site.co.uk"),
                                                     repo("kite", "plain words")])
    got = broker.resolve(rows_doc("code", "repos"), sensitivity="personal")
    rows = got["data"]["code"]["repos"]
    assert [r["title"] for r in rows] == ["garden", "sample-site", "kite"]
    assert rows[0]["detail"] == "outlet sample · main" and rows[1]["detail"] == "deploy at sample-site"
    assert not [s for s in strings(got["data"]) if phone_refuses(s)]


# The critic's probes (#1182 round 1): kept by the PC, refused by the phone, because the phone also checks the NFKC form.
COMPAT = ["ｅｖｉｌ．ｃｏｍ", "evil．com", "ｓｍｓ: 555", "sms：555",
          "content：//x", "evil․com", "ⓔⓥⓘⓛ.com", "evil.ⓒⓞⓜ"]


@pytest.mark.parametrize("text", COMPAT)
def test_compatibility_forms_the_phone_reads_as_a_url_never_reach_it(monkeypatch, text):
    monkeypatch.setattr(ws_code, "pages", lambda s: [repo("garden", "outlet " + text), repo("kite", "plain")])
    got = broker.resolve(rows_doc("code", "repos"), sensitivity="personal")
    assert not [s for s in strings(got["data"]) if phone_refuses(s)], text
    assert "kite" in [r["title"] for r in got["data"]["code"]["repos"]], "the clean row is still sent"


def test_the_last_gate_refuses_every_form_the_phone_refuses():
    # the gate holds on its own, whatever the rewrite before it does
    assert all(broker.device_refuses(t) for t in COMPAT)
    assert not broker.device_refuses("plain words and a version 1.2")


def test_a_fullwidth_domain_is_written_as_its_name_not_dropped(monkeypatch):
    monkeypatch.setattr(ws_code, "pages", lambda s: [repo("garden", "outlet ｅｖｉｌ．ｃｏｍ")])
    (row,) = broker.resolve(rows_doc("code", "repos"), sensitivity="personal")["data"]["code"]["repos"]
    assert row["detail"] == "outlet evil"


def test_a_domain_with_a_path_is_still_dropped_not_rewritten(monkeypatch):
    monkeypatch.setattr(ws_code, "pages", lambda s: [repo("garden", "see x.ai/blog"), repo("kite", "plain")])
    got = broker.resolve(rows_doc("code", "repos"), sensitivity="personal")
    assert [r["title"] for r in got["data"]["code"]["repos"]] == ["kite"]
    assert got["dropped"] == 1


def test_an_sms_or_content_address_drops_its_row(monkeypatch):
    monkeypatch.setattr(ws_code, "pages", lambda s: [repo("garden", "text sms:5550100"), repo("kite", "content://x/y"),
                                                     repo("pine", "fine")])
    got = broker.resolve(rows_doc("code", "repos"), sensitivity="personal")
    assert [r["title"] for r in got["data"]["code"]["repos"]] == ["pine"]
    assert got["dropped"] == 2


def test_the_designed_knowledge_view_is_cleaned_the_same_way(monkeypatch):
    monkeypatch.setattr(ws_knowledge, "pages", lambda s: [page("Notes from sample.com", iso(-timedelta(hours=3)))])
    got = broker.resolve(aws.builtin("knowledge"), sensitivity="personal")
    assert got["data"]["knowledge"]["recent"][0]["title"] == "Notes from sample"
    assert not [s for s in strings(got["data"]) if phone_refuses(s)]


# ── times in words ─────────────────────────────────────────────────────────

@pytest.mark.parametrize("value,words", [
    (iso(-timedelta(seconds=20)), "just now"),
    (iso(-timedelta(minutes=5)), "5 min ago"),
    (iso(-timedelta(hours=3)), "3 h ago"),
    (iso(-timedelta(hours=30)), "yesterday"),
    (iso(-timedelta(days=4)), "4 days ago"),
    (iso(-timedelta(days=40)), "Oct 20"),
    (iso(-timedelta(days=400)), "Oct 25, 2025"),
    (iso(timedelta(minutes=40)), "in 40 min"),
    (iso(timedelta(hours=5)), "in 5 h"),
    (iso(timedelta(hours=30)), "tomorrow"),
    (iso(timedelta(hours=46)), "in 2 days"),
    (iso(-timedelta(hours=46)), "2 days ago"),
    (iso(timedelta(days=3)), "in 3 days"),
    ("2026-11-29", "today"),
    ("2026-11-28", "yesterday"),
    ("2026-11-30", "tomorrow"),
    ("2026-11-25", "4 days ago"),
    ("2026-11-18", "Nov 18"),
    ("2026-11-29T10:00:00+05:00", "10 h ago"),
    ("next tuesday", ""),
    ("", ""),
    (None, ""),
])
def test_a_time_is_sent_as_words(value, words):
    assert broker.when_words(value) == words


def test_a_day_away_is_counted_by_the_calendar(monkeypatch):
    late = datetime(2026, 11, 29, 22, 0, 0, tzinfo=timezone.utc)
    monkeypatch.setattr(broker, "_now", lambda: late)
    monkeypatch.setattr(broker, "_tz", lambda: timezone.utc)
    assert broker.when_words((late + timedelta(hours=28)).strftime("%Y-%m-%dT%H:%M:%SZ")) == "in 2 days"
    assert broker.when_words((late + timedelta(hours=5)).strftime("%Y-%m-%dT%H:%M:%SZ")) == "in 5 h"
    assert broker.when_words((late - timedelta(hours=47)).strftime("%Y-%m-%dT%H:%M:%SZ")) == "2 days ago"


def test_recently_changed_and_every_row_carry_words_never_iso(monkeypatch):
    monkeypatch.setattr(ws_knowledge, "pages", lambda s: [page("garden", iso(-timedelta(hours=3))),
                                                          page("kite", "2026-11-28T09:00:00Z")])
    got = broker.resolve(aws.builtin("knowledge"), sensitivity="personal")
    assert [r["when"] for r in got["data"]["knowledge"]["recent"]] == ["3 h ago", "yesterday"]
    raw_iso = re.compile(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}")
    assert not [s for s in strings(got["data"]) if raw_iso.search(s)]


def test_a_generated_rows_time_is_words(monkeypatch):
    r = repo("garden", "main")
    r["when"] = iso(-timedelta(minutes=5))
    monkeypatch.setattr(ws_code, "pages", lambda s: [r])
    (row,) = broker.resolve(rows_doc("code", "repos"), sensitivity="personal")["data"]["code"]["repos"]
    assert row["when"] == "5 min ago"


# ── sources read as words ──────────────────────────────────────────────────

def test_a_source_labelled_only_by_an_opaque_id_reads_as_words():
    md = ("See [Gmail 18c2f3a4b5c6d7e8](https://mail.google.com/mail/#inbox/18c2f3a4b5c6d7e8) and "
          "[a1b2c3d4e5f60718293a](https://example.test/doc/a1b2c3d4e5f60718293a) and "
          "[Quarterly plan](https://example.test/plan).")
    titles = [s["title"] for s in ws_blocks.parse(md).sources]
    assert titles == ["Email", "Link", "Quarterly plan"]
    assert not any(re.search(r"[0-9a-f]{12,}", t) for t in titles)
