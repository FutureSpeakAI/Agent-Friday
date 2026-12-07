"""D1 (Stephen 12-07, Dispatch 11:58): typed tool routing gets a shadow position, and the switch is the owner's.

`chat_tool_routing` is model | shadow | laya, narrowest first:
- shadow routes the owner's typed line, logs her pick, and acts on nothing. After the model's own turn, one row
  records her pick beside the tools the model actually called (runtime/laya2/chat_shadow.jsonl; never the text).
  That is the evidence for the go-live bars (specs/LAYA_SHADOW_TO_LIVE_2026-12-07.md, G1-G7);
- turning it up (model -> shadow -> laya) takes the owner's press on Friday's own page and leaves a signed record
  (services/guarded_settings), the laya_safe_writes rule. A file edit, a script or a model's tool cannot turn it up;
- turning it down is always allowed, from anywhere: L2's one-step off.

Credit: the "escalate-only router with a first-class off switch" framing comes from a LinkedIn post about the "Jev"
router. No code was taken.
"""
from __future__ import annotations

import json
import pathlib
import re

import pytest

from agent_friday.services import chat_tool_routing as ctr
from agent_friday.services import guarded_settings as gs
from agent_friday.services import laya_router as lr

REPO = pathlib.Path(__file__).resolve().parents[2]
HELD = ["query_calendar", "check_email", "search_email", "search_web"]
SHADOW = {"chat_tool_routing": "shadow"}


@pytest.fixture
def owner_chose(monkeypatch):
    """The owner's press is recorded as `laya`: only the word in the settings file is under test."""
    monkeypatch.setattr(gs, "owner_choice", lambda key, block=False: "laya")
    monkeypatch.setattr(gs, "follow_file", lambda *a, **k: None)


@pytest.fixture
def home(tmp_path, monkeypatch):
    import agent_friday.core as core
    monkeypatch.setattr(core, "FRIDAY_DIR", tmp_path)
    monkeypatch.setattr(lr, "log_path", lambda: tmp_path / "runtime" / "laya2" / "router.jsonl")
    monkeypatch.setattr(lr, "warm", lambda: None)
    return tmp_path


def _route(decision="tool", tool="query_calendar", conf=0.95, layer="rule", question=""):
    return lr.Route(decision, tool=tool, args={}, confidence=conf, layer=layer, label="checking your calendar",
                    candidates=[(tool, conf), ("check_email", 0.2)], question=question)


def _shadow(route, *, local=True, off_record=False, seen=None):
    def fn(*a, **k):
        if seen is not None:
            seen.append(k)
        return route
    return ctr.decide("what's on my calendar today?", {}, settings=SHADOW, held=HELD, local=local,
                      trusted=True, route_fn=fn, off_record=off_record)


def _rows(home):
    p = home / "runtime" / "laya2" / ctr.SHADOW_LOG
    return [json.loads(x) for x in p.read_text(encoding="utf-8").splitlines()] if p.exists() else []


# ── the setting ──────────────────────────────────────────────────────────────

@pytest.mark.parametrize("value,want", [("laya", "laya"), ("shadow", "shadow"), (" Shadow ", "shadow"),
                                        ("model", "model"), ("", "model"), (None, "model"), ("on", "model"),
                                        (True, "model")])
def test_the_setting_reads_three_words_strictly(owner_chose, value, want):
    assert ctr.mode({"chat_tool_routing": value}) == want
    assert ctr.enabled({"chat_tool_routing": value}) is (want == "laya")
    assert ctr.active({"chat_tool_routing": value}) is (want in ("laya", "shadow"))


def test_shadow_is_a_validated_choice_and_still_off_by_default():
    from agent_friday import core
    from agent_friday.routes import core_routes
    assert core.DEFAULT_SETTINGS["chat_tool_routing"] == ""
    assert set(core_routes._VOICE_ENUMS["chat_tool_routing"]) == {"laya", "shadow", "model"}
    assert gs.GUARDED["chat_tool_routing"] == ("model", "shadow", "laya")


# ── only the owner's press turns it up ───────────────────────────────────────

@pytest.fixture
def settings_file(tmp_path, monkeypatch):
    import agent_friday.core as core
    monkeypatch.setattr(core, "SETTINGS_FILE", tmp_path / "settings.json")
    monkeypatch.setattr(core, "FRIDAY_DIR", tmp_path)
    from agent_friday.governance import proof_of_integrity as poi
    nonce, anchor = {}, {}
    monkeypatch.setattr(gs, "_dir", lambda: tmp_path / "runtime" / "guarded_settings")
    monkeypatch.setattr(gs, "_load_nonce", lambda: nonce.get("n"))
    monkeypatch.setattr(gs, "_store_nonce", lambda n: nonce.__setitem__("n", n))
    monkeypatch.setattr(gs, "_anchor_get", lambda key: anchor.get(key))
    monkeypatch.setattr(gs, "_anchor_set", lambda key, n: anchor.__setitem__(key, n))
    monkeypatch.setattr(poi, "get_governance_key", lambda: b"k" * 32)
    gs.invalidate()
    gs._FORCE_OFF.clear()
    core._invalidate_settings_cache()
    yield core
    core._invalidate_settings_cache()
    gs.invalidate()
    gs._FORCE_OFF.clear()


def test_only_the_owners_press_turns_it_up_and_anyone_turns_it_down(settings_file):
    core = settings_file
    for wider in ("shadow", "laya"):          # a script, a model's tool or a stale whole-settings dict
        assert core._save_settings({"chat_tool_routing": wider})["chat_tool_routing"] != wider
    out = core._save_settings({"chat_tool_routing": "laya", "laya_tool_head": "shadow"})
    assert out["laya_tool_head"] == "shadow", "the rest of that write is kept"
    assert core._save_settings({"chat_tool_routing": "shadow"},
                               owner_chat_routing_change=True)["chat_tool_routing"] == "shadow"
    assert ctr.mode(core._load_settings()) == "shadow"
    assert core._save_settings({"chat_tool_routing": "model"})["chat_tool_routing"] == "model"   # L2: one step off
    assert ctr.mode(core._load_settings()) == "model"
    core._save_settings({"chat_tool_routing": "shadow"}, owner_chat_routing_change=True)
    assert core._save_settings({"chat_tool_routing": "sure"},
                               owner_chat_routing_change=True)["chat_tool_routing"] == "shadow"   # junk dropped


def test_a_file_edited_wider_with_no_press_reads_as_the_model(settings_file):
    core = settings_file
    core.SETTINGS_FILE.write_text(json.dumps({"chat_tool_routing": "laya"}), encoding="utf-8")
    core._invalidate_settings_cache()
    assert ctr.mode(core._load_settings()) == "model"


# ── two owner-only switches share one record file (GOVERNANCE-2 critic, #1252 @ 8eca0faf7) ──────────────────

def test_pressing_one_switch_up_keeps_the_others_record(settings_file):
    assert gs.record_owner_choice("laya_safe_writes", "on")
    assert gs.record_owner_choice("chat_tool_routing", "shadow")
    gs.invalidate()
    assert gs.owner_choice("laya_safe_writes", block=True) == "on"
    assert gs.owner_choice("chat_tool_routing", block=True) == "shadow"


def test_narrowing_one_switch_leaves_the_other_alone(settings_file):
    gs.record_owner_choice("laya_safe_writes", "on")
    gs.record_owner_choice("chat_tool_routing", "shadow")
    assert gs.narrow_record("laya_safe_writes", "off")
    gs.invalidate()
    assert gs.owner_choice("laya_safe_writes", block=True) == "off"
    assert gs.owner_choice("chat_tool_routing", block=True) == "shadow"
    assert gs.narrow_record("chat_tool_routing", "model")
    gs.invalidate()
    assert gs.owner_choice("chat_tool_routing", block=True) == "model"


def test_removing_one_record_removes_only_its_own_key(settings_file):
    gs.record_owner_choice("laya_safe_writes", "on")
    gs.record_owner_choice("chat_tool_routing", "shadow")
    assert gs._remove_record("laya_safe_writes")
    gs.invalidate()
    assert gs.owner_choice("laya_safe_writes", block=True) == "off"
    assert gs.owner_choice("chat_tool_routing", block=True) == "shadow"
    assert gs._remove_record("chat_tool_routing")
    assert not gs._record_path().exists(), "the file goes when no record is left in it"


def test_a_press_that_cannot_be_recorded_turns_off_only_its_own_key(settings_file, monkeypatch):
    gs.record_owner_choice("laya_safe_writes", "on")

    def boom(n):
        raise OSError("disk full")
    monkeypatch.setattr(gs, "_store_nonce", boom)
    assert gs.record_owner_choice("chat_tool_routing", "shadow") is False
    gs.invalidate()
    assert gs.owner_choice("chat_tool_routing", block=True) == "model"
    assert gs.owner_choice("laya_safe_writes", block=True) == "on"


def test_an_old_pair_put_back_still_reads_off_for_every_key(settings_file):
    gs.record_owner_choice("laya_safe_writes", "on")
    gs.record_owner_choice("chat_tool_routing", "laya")
    old_record, old_nonce = gs._record_path().read_text(encoding="utf-8"), gs._load_nonce()
    gs.narrow_record("laya_safe_writes", "off")
    gs.narrow_record("chat_tool_routing", "model")
    gs._record_path().write_text(old_record, encoding="utf-8")        # the whole pair, as it was
    gs._store_nonce(old_nonce)
    gs.invalidate()
    assert gs.owner_choice("laya_safe_writes", block=True) == "off"
    assert gs.owner_choice("chat_tool_routing", block=True) == "model"


def test_a_whole_file_write_cannot_turn_it_up():
    assert gs.clamp({"chat_tool_routing": "laya"}, {"chat_tool_routing": "shadow"})["chat_tool_routing"] == "shadow"
    assert gs.clamp({"chat_tool_routing": "shadow"}, {})["chat_tool_routing"] == "model"
    assert gs.clamp({"chat_tool_routing": "model"}, {"chat_tool_routing": "laya"})["chat_tool_routing"] == "model"


def _post(monkeypatch, body, *, click):
    from flask import Flask
    from agent_friday.routes import core_routes as cr
    from agent_friday.services import screen_click
    saved = {}
    monkeypatch.setattr(cr, "_save_settings", lambda data, **kw: saved.update(data=data, kw=kw) or dict(data))
    monkeypatch.setattr(screen_click, "screen_session", lambda req: click)
    with Flask(__name__).test_request_context("/api/settings", method="POST", json=body):
        resp = cr.api_settings()
    resp, status = (resp if isinstance(resp, tuple) else (resp, 200))
    return status, saved


def test_the_settings_route_takes_the_owner_action_only_with_a_press(monkeypatch):
    body = {"owner_action": "chat_tool_routing", "settings": {"chat_tool_routing": "shadow"}}
    status, saved = _post(monkeypatch, body, click=True)
    assert status == 200 and saved["kw"]["owner_chat_routing_change"] is True
    status, saved = _post(monkeypatch, body, click=False)
    assert status == 403 and not saved
    status, saved = _post(monkeypatch, {"settings": {"chat_tool_routing": "shadow"}}, click=True)
    assert status == 200 and saved["kw"]["owner_chat_routing_change"] is False


# ── shadow: route, log, act on nothing ───────────────────────────────────────

def test_shadow_routes_and_logs_but_runs_nothing(home, owner_chose):
    seen, ran = [], []
    t = _shadow(_route(), seen=seen)
    assert t.action == "shadow" and t.would == "run"
    assert seen and seen[0]["log"] is True
    assert ctr.run(t, session_ctx={}, run_tool=lambda n, a: ran.append(n)) is None and ran == []


def test_off_the_record_shadow_neither_logs_the_route_nor_the_outcome(home, owner_chose):
    seen = []
    t = _shadow(_route(), off_record=True, seen=seen)
    assert seen[0]["log"] is False
    ctr.record_shadow(t, [{"name": "query_calendar"}])
    assert _rows(home) == []


def test_the_outcome_row_puts_her_pick_beside_what_the_model_called(home, owner_chose):
    ctr.record_shadow(_shadow(_route()), [{"name": "query_calendar", "input": {"day": "today"}}])
    ctr.record_shadow(_shadow(_route()), [])
    ctr.record_shadow(_shadow(_route("ask", tool=None, conf=0.4, question="Mail or calendar?")), [{"name": "check_email"}])
    rows = _rows(home)
    assert [(r["would"], r["tool"], r["model_tools"], r["agree"]) for r in rows] == [
        ("run", "query_calendar", ["query_calendar"], True),
        ("run", "query_calendar", [], False),
        ("ask", None, ["check_email"], None)]
    for r in rows:
        assert r["surface"] == "chat" and r["seat"] == "local"
        assert not {"text", "text_sha", "input", "args"} & set(r)
    assert "today" not in json.dumps(rows)


def test_a_cloud_seat_shadow_would_run_only_what_the_fast_path_would(home, owner_chose):
    assert _shadow(_route(conf=0.95), local=False).would == "run"
    assert _shadow(_route(conf=0.7), local=False).would == "model"
    assert _shadow(_route(conf=0.95, layer="resolver"), local=False).would == "model"


# ── the chat turn and the page ───────────────────────────────────────────────

def test_the_chat_turn_routes_in_shadow_and_records_after_the_models_own_turn():
    src = (REPO / "src" / "agent_friday" / "routes" / "chat.py").read_text(encoding="utf-8")
    block = src[src.index("# ── Laya routes the tool"):src.index("# ── Dispatch. ──")]
    assert "_ctr.active(settings)" in block and "_ctr.enabled(settings)" not in block
    after = src[src.index("# ── Dispatch. ──"):]
    after = after[:after.index("# ── FR-2")]
    assert re.search(r"_laya_tr\.action == 'shadow'.*?_ctr\.record_shadow\(_laya_tr, tool_trace\)", after, re.S)


def test_both_pages_offer_shadow_and_send_the_owner_action():
    for name in ("index.html", "ui_parts/app.html"):
        src = (REPO / name).read_text(encoding="utf-8")
        assert "owner_action: 'chat_tool_routing'" in src, name
        panel = src[src.index("function LayaReflexPanel("):src.index("// End instant answers panel")]
        assert "pickTool('shadow'" in panel and "Laya watches (shadow)" in panel, name
        assert "save({chat_tool_routing" not in panel, name + ": a plain save cannot turn it up"
