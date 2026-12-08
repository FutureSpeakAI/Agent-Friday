"""Laya's one-step off (L2): one press on Settings > Laya turns down everything she acts on. All synthetic.

What she acts on goes to its narrowest: spoken and typed tool routing to the model, safe writes, the trained tool
head and the live-call reflex off, the confidence bars to shadow. What can only add caution is kept: the approval
check's second opinion (it can add a check, never approve one), learning from corrections (it can only make her
more careful) and confidence scoring (it never changes a decision).

It is the owner's press on Friday's own page: never a tool, so never a model turn. Each press leaves a receipt
(runtime/laya2/off_switch.jsonl: when, by what, the settings before and after; never any text). Turning a job
back on is that job's own control, with its own owner check.
"""
from __future__ import annotations

import json

import pytest
from flask import Flask, g

from agent_friday.services import laya_router as lr
from agent_friday.services import laya_settings as lset

try:
    from agent_friday.services import laya_status as ls
except ImportError:          # never expected on this branch; kept so a missing module fails, not skips
    ls = None

ON = {"voice_tool_routing": "laya", "chat_tool_routing": "laya", "laya_safe_writes": "on",
      "laya_tool_head": "on", "voice_live_reflex": "on", "laya_personal_learning": True}


@pytest.fixture
def home(tmp_path, monkeypatch):
    monkeypatch.setattr("agent_friday.core.FRIDAY_DIR", tmp_path)
    monkeypatch.setattr(lr, "log_path", lambda: tmp_path / "runtime" / "laya2" / "router.jsonl")
    return tmp_path


@pytest.fixture
def saved(home, monkeypatch):
    """settings.json as a dict: _load_settings reads it, _save_settings merges a partial write into it."""
    state = {"settings": dict(ON), "writes": [], "bars": {"mode": "act", "bars": {"query_calendar": 0.7}},
             "bar_calls": []}

    def _save(data, **kw):
        state["writes"].append((dict(data), kw))
        state["settings"].update(data)
        return state["settings"]
    monkeypatch.setattr("agent_friday.core._load_settings", lambda: dict(state["settings"]))
    monkeypatch.setattr("agent_friday.core._save_settings", _save)
    monkeypatch.setattr(lset, "load_bars", lambda: json.loads(json.dumps(state["bars"])))

    def _set_bars(new_bars=None, mode=None, *, actor="owner", may_loosen=True):
        state["bar_calls"].append({"bars": new_bars, "mode": mode, "actor": actor, "may_loosen": may_loosen})
        if mode:
            state["bars"]["mode"] = mode
        return {"ok": True}
    monkeypatch.setattr(lset, "set_bars", _set_bars)
    return state


# ── what it turns down, and what it keeps ────────────────────────────────────

def test_one_press_turns_down_everything_she_acts_on(saved):
    rec = ls.turn_off(by="press")
    s = saved["settings"]
    assert (s["voice_tool_routing"], s["chat_tool_routing"], s["laya_safe_writes"], s["laya_tool_head"],
            s["voice_live_reflex"]) == ("model", "model", "off", "off", "off")
    assert saved["bars"]["mode"] == "shadow"
    assert rec["after"]["bars_mode"] == "shadow" and rec["before"]["bars_mode"] == "act"


def test_it_keeps_what_can_only_add_caution(saved):
    rec = ls.turn_off(by="press")
    s = saved["settings"]
    assert s["laya_personal_learning"] is True
    assert set(rec["kept"]) == {"approval_check", "personal_learning", "calibration"}
    assert saved["bars"]["bars"] == {"query_calendar": 0.7}          # her bars stay; they just stop acting


def test_it_only_ever_narrows_and_needs_no_owner_flag(saved):
    ls.turn_off(by="press")
    assert len(saved["writes"]) == 1
    data, kw = saved["writes"][0]
    assert not any(v for k, v in kw.items() if k.startswith("owner_"))      # a narrowing needs no owner flag
    assert set(data) == {"voice_tool_routing", "chat_tool_routing", "laya_safe_writes", "laya_tool_head",
                         "voice_live_reflex"}
    assert saved["bar_calls"] == [{"bars": None, "mode": "shadow", "actor": "owner:off", "may_loosen": False}]


def test_already_off_writes_nothing_but_still_leaves_a_receipt(saved, home):
    saved["settings"].update({"voice_tool_routing": "model", "chat_tool_routing": "model", "laya_safe_writes": "off",
                              "laya_tool_head": "off", "voice_live_reflex": "off"})
    saved["bars"]["mode"] = "shadow"
    rec = ls.turn_off(by="press")
    assert saved["writes"] == [] and saved["bar_calls"] == []
    assert rec["before"] == rec["after"]
    assert len(ls.off_path().read_text(encoding="utf-8").splitlines()) == 1


# ── the receipt ──────────────────────────────────────────────────────────────

def test_each_press_leaves_a_receipt_with_no_text(saved, home):
    ls.turn_off(by="press")
    rows = [json.loads(x) for x in ls.off_path().read_text(encoding="utf-8").splitlines()]
    assert len(rows) == 1
    r = rows[0]
    assert set(r) == {"at", "by", "before", "after", "kept", "off"} and r["off"] is True
    assert r["by"] == "press" and r["before"]["chat_tool_routing"] == "laya" and r["after"]["chat_tool_routing"] == "model"
    assert ls.off_path().parent == home / "runtime" / "laya2"


def test_the_status_readout_shows_the_last_off(saved):
    assert ls.status({}, now=None)["last_off"] is None
    ls.turn_off(by="press")
    last = ls.status({}, now=None)["last_off"]
    assert last["by"] == "press" and isinstance(last["at"], str)


def test_only_a_press_or_the_owners_voice_may_turn_her_off(saved):
    with pytest.raises(ValueError):
        ls.turn_off(by="model")
    assert saved["writes"] == []


# ── never a model turn ───────────────────────────────────────────────────────

def test_it_is_no_tool_a_model_can_call():
    from pathlib import Path
    names = {t["name"] for t in ls.TOOLS}
    assert names == {"laya_status"}                     # the readout only
    assert "turn_off" not in json.dumps(ls.HANDLERS, default=str)
    root = Path(__file__).resolve().parents[2]
    agent = (root / "src" / "agent_friday" / "services" / "agent.py").read_text(encoding="utf-8")
    assert "laya_off" not in agent and "turn_off(" not in agent


# ── the route: the owner's press on this page ────────────────────────────────

@pytest.fixture
def client(saved, monkeypatch):
    from agent_friday.routes import laya_settings as route
    local, who, press = [True], ["user"], [False]
    monkeypatch.setattr("agent_friday.core._is_local_request", lambda: local[0])
    monkeypatch.setattr("agent_friday.services.screen_click.screen_session", lambda request: press[0])
    app = Flask("laya_off")

    @app.before_request
    def _who():
        g.friday_principal = who[0]
    app.register_blueprint(route.laya_settings_bp)
    c = app.test_client()
    c.local, c.who, c.press = local, who, press
    return c


def test_the_off_route_needs_the_owners_press_on_screen(client, saved):
    r = client.post("/api/laya/settings/off")
    assert r.status_code == 403 and saved["writes"] == []
    client.press[0] = True
    r = client.post("/api/laya/settings/off")
    assert r.status_code == 200 and r.get_json()["receipt"]["by"] == "press"
    assert saved["settings"]["chat_tool_routing"] == "model"


def test_off_is_said_only_when_everything_landed_narrow(saved, monkeypatch):
    """GOVERNANCE-2 note on #1256: a refused bars change or a dropped write must never read as off."""
    from agent_friday.services import laya_settings as lset
    monkeypatch.setattr(lset, "set_bars", lambda *a, **k: {"ok": False, "why": "held"})
    rec = ls.turn_off(by="press")
    assert rec["off"] is False and rec["after"]["bars_mode"] == "act"
    saved["bars"]["mode"] = "shadow"
    assert ls.turn_off(by="press")["off"] is True


def test_the_route_says_off_only_when_it_is(client, saved, monkeypatch):
    from agent_friday.services import laya_settings as lset
    client.press[0] = True
    monkeypatch.setattr(lset, "set_bars", lambda *a, **k: {"ok": False, "why": "held"})
    r = client.post("/api/laya/settings/off")
    assert r.status_code == 500 and r.get_json()["status"] == "partial"
    assert r.get_json()["receipt"]["off"] is False


def test_the_off_route_is_the_owners_on_this_pc_only(client, saved):
    client.press[0] = True
    client.who[0] = "observer"
    assert client.post("/api/laya/settings/off").status_code == 403
    client.who[0], client.local[0] = "user", False
    assert client.post("/api/laya/settings/off").status_code == 403
    assert saved["writes"] == []


# ── Settings > Laya: the button ──────────────────────────────────────────────

@pytest.mark.parametrize("page", ["index.html", "ui_parts/app.html"])
def test_both_pages_have_the_one_press_off_on_the_status_card(page):
    from pathlib import Path
    root = Path(__file__).resolve().parents[2]
    src = (root / page).read_text(encoding="utf-8")
    i = src.index("function LayaStatusCard(")
    card = src[i:src.index("\nfunction ", i + 10)]
    assert "'data-laya-status':'off'" in card
    assert "/api/laya/settings/off" in card
    assert "last_off" in card
