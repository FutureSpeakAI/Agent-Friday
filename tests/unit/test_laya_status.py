"""Laya status (L1): what she routes, what she did with it, and her last decisions. All synthetic.

Local counters only: read from her own decision log (runtime/laya2/router.jsonl) and one new row per routed typed
turn (runtime/laya2/routed_turns.jsonl: seat and outcome, never the text). Nothing leaves the PC. Read by voice
through a read-only tool (ring 0) and on Settings > Laya through the owner-only Laya routes. The reset is an owner
press on screen.

Credit: the "escalate-only router with a first-class off switch" framing comes from a LinkedIn post about the "Jev"
router. No code was taken.
"""
from __future__ import annotations

import json
from datetime import datetime, timedelta
from types import SimpleNamespace

import pytest
from flask import Flask, g

from agent_friday.services import chat_tool_routing as ctr
from agent_friday.services import laya_router as lr

try:
    from agent_friday.services import laya_status as ls
except ImportError:          # red: the module does not exist yet, so every test fails on it
    ls = None

NOW = datetime(2026, 12, 7, 12, 0, 0)


@pytest.fixture
def home(tmp_path, monkeypatch):
    monkeypatch.setattr("agent_friday.core.FRIDAY_DIR", tmp_path)
    monkeypatch.setattr(lr, "log_path", lambda: tmp_path / "runtime" / "laya2" / "router.jsonl")
    return tmp_path


def _row(mins_ago, decision="tool", tool="query_calendar", surface="voice", layer="laya2", conf=0.8):
    at = (NOW - timedelta(minutes=mins_ago)).strftime("%Y-%m-%dT%H:%M:%S")
    return {"at": at, "surface": surface, "text_sha": "ab" * 8, "routed_by": "laya_router", "layer": layer,
            "decision": decision, "tool": tool, "confidence": conf, "runner_up": ["check_email", 0.2],
            "elapsed_ms": 3.0, "args_keys": ["day"]}


def _log(home, rows):
    p = home / "runtime" / "laya2" / "router.jsonl"
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text("".join(json.dumps(r) + "\n" for r in rows), encoding="utf-8")


def _tr(decision="tool", action="run", cloud=False, layer="laya2", off_record=False):
    route = SimpleNamespace(decision=decision, layer=layer, tool="query_calendar", confidence=0.95,
                            candidates=[("query_calendar", 0.95)], elapsed_ms=2.0, question="", args={})
    return ctr.TurnRoute(route, action, cloud=cloud, off_record=off_record)


# ── what she routes ──────────────────────────────────────────────────────────

@pytest.fixture
def owner_pressed(monkeypatch):
    """The owner's own press recorded this value for typed routing (services/guarded_settings)."""
    from agent_friday.services import guarded_settings as gs
    monkeypatch.setattr(gs, "follow_file", lambda *a, **k: None)

    def _press(value):
        monkeypatch.setattr(gs, "owner_choice", lambda key, block=False: value)
    return _press


def test_routing_reads_the_settings_that_exist_with_their_shipped_defaults(home, owner_pressed):
    owner_pressed("laya")
    r = ls.status({}, now=NOW)["routing"]
    assert r == {"typed": "model", "spoken": "laya", "tool_head": "shadow", "summary": r["summary"]}
    assert "shadow" in r["summary"].lower()
    r = ls.status({"chat_tool_routing": "laya", "voice_tool_routing": "model", "laya_tool_head": "nonsense"},
                  now=NOW)["routing"]
    assert (r["typed"], r["spoken"], r["tool_head"]) == ("laya", "model", "off")      # unknown reads as off


def test_typed_routing_in_shadow_says_she_only_watches(home, owner_pressed):
    owner_pressed("shadow")
    r = ls.status({"chat_tool_routing": "shadow"}, now=NOW)["routing"]
    assert r["typed"] == "shadow"
    assert "watch" in r["summary"].lower() and "nothing she picks runs" in r["summary"].lower()
    # a file that says shadow with no press behind it reads as the model's own choice
    owner_pressed("model")
    assert ls.status({"chat_tool_routing": "shadow"}, now=NOW)["routing"]["typed"] == "model"


# ── what she did ─────────────────────────────────────────────────────────────

def test_counts_split_handled_asked_and_handed_on_with_unsure_turns(home):
    _log(home, [_row(50), _row(40, "tool", surface="chat"), _row(30, "ask"), _row(20, "defer"),
                _row(10, "no_tool"), _row(5, "defer", surface="chat")])
    t = ls.status({}, now=NOW)["turns"]
    assert (t["decisions"], t["handled"], t["asked"], t["handed_on"], t["unsure"]) == (6, 2, 1, 3, 3)
    assert t["by_surface"] == {"voice": 4, "chat": 2}


def test_a_reset_starts_the_counts_again_and_keeps_the_log(home):
    _log(home, [_row(50), _row(40, "ask")])
    ls.reset(now=NOW - timedelta(minutes=45))
    st = ls.status({}, now=NOW)
    assert st["turns"]["decisions"] == 1 and st["turns"]["asked"] == 1
    assert st["since"] == (NOW - timedelta(minutes=45)).strftime("%Y-%m-%dT%H:%M:%S")
    assert len((home / "runtime" / "laya2" / "router.jsonl").read_text().splitlines()) == 2


def test_last_decisions_are_newest_first_capped_and_carry_no_text_hash_or_arguments(home):
    _log(home, [_row(m, tool=f"t{m}") for m in range(20, 0, -1)])
    last = ls.status({}, now=NOW)["last"]
    assert len(last) == ls.LAST_SHOWN and last[0]["tool"] == "t1"
    assert set(last[0]) == {"at", "surface", "decision", "tool", "layer", "confidence"}


# ── typed turns: which seat took them ────────────────────────────────────────

def test_a_typed_turn_records_its_seat_and_outcome_but_never_off_the_record(home):
    ctr.record(None, _tr(action="run", cloud=True), ran="query_calendar", outcome="ran")
    ctr.record(None, _tr(action="run"), ran="query_calendar", outcome="ran")
    ctr.record(None, _tr("defer", action="model"), ran=None, outcome="model")
    ctr.record(None, _tr("defer", action="model", cloud=True), ran=None, outcome="model")
    ctr.record(None, _tr("ask", action="ask"), ran=None, outcome="asked")
    ctr.record(None, _tr(action="run", cloud=True, off_record=True), ran="query_calendar", outcome="ran")
    rows = (home / "runtime" / "laya2" / "routed_turns.jsonl").read_text().splitlines()
    assert len(rows) == 5 and all("text" not in json.loads(r) for r in rows)
    seats = ls.status({}, now=datetime.now() + timedelta(minutes=1))["typed_seats"]
    assert seats == {"ran_local": 1, "ran_cloud": 1, "model_local": 1, "model_cloud": 1, "asked": 1}


def _shadow(home, rows):
    p = home / "runtime" / "laya2" / ctr.SHADOW_LOG
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text("".join(json.dumps(r) + "\n" for r in rows), encoding="utf-8")


def _srow(mins_ago, would="run", tool="query_calendar", model_tools=("query_calendar",), seat="local"):
    at = (NOW - timedelta(minutes=mins_ago)).strftime("%Y-%m-%dT%H:%M:%S")
    t = tool if would == "run" else None
    return {"at": at, "surface": "chat", "seat": seat, "would": would, "decision": "tool" if t else "defer",
            "tool": t, "layer": "laya2", "confidence": 0.9, "model_tools": list(model_tools),
            "agree": (t in model_tools) if would == "run" else None}


def test_shadow_counts_put_her_picks_beside_the_models_since_the_reset(home):
    _shadow(home, [_srow(90),                                              # before the reset: not counted
                   _srow(40), _srow(30, model_tools=("check_email",)),     # agreed once, disagreed once
                   _srow(20, model_tools=()),                              # she would run; the model called none
                   _srow(10, would="model", model_tools=("web_search",)),  # she would hand it on
                   _srow(5, would="ask", model_tools=())])
    ls.reset(now=NOW - timedelta(minutes=60))
    sh = ls.status({}, now=NOW)["shadow"]
    assert (sh["turns"], sh["would_run"], sh["agreed"], sh["model_other"], sh["model_none"],
            sh["would_ask"], sh["would_hand_on"]) == (5, 3, 1, 1, 1, 1, 1)
    assert set(sh) == {"turns", "would_run", "agreed", "model_other", "model_none", "would_ask", "would_hand_on"}


def test_the_voice_readout_says_how_often_her_shadow_pick_matched(home):
    _shadow(home, [_srow(40), _srow(30, model_tools=("check_email",))])
    said = ls.spoken(ls.status({}, now=NOW))
    assert "shadow" in said.lower() and "1 of 2" in said
    assert "query_calendar" not in said and "check_email" not in said        # counts, not her picks


def test_the_savings_figure_is_labelled_an_estimate_with_its_basis(home):
    ctr.record(None, _tr(action="run", cloud=True), ran="query_calendar", outcome="ran")
    est = ls.status({}, now=datetime.now() + timedelta(minutes=1))["estimate"]
    assert est["cloud_rounds_avoided"] == 1
    assert est["label"] == "estimate" and "one" in est["basis"].lower() and "not measured" in est["basis"]


# ── voice: a read-only tool ──────────────────────────────────────────────────

def test_the_voice_tool_is_read_only_internal_and_in_the_settings_group():
    from agent_friday.governance import action_gate
    from agent_friday.services import agent
    from agent_friday.services.tool_catalogue import groups_of
    assert agent.TOOL_RINGS.get("laya_status") == 0
    assert "laya_status" in agent.CLAUDE_TOOL_HANDLERS
    assert "laya_status" in action_gate.INTERNAL_TOOLS
    assert "settings" in groups_of("laya_status")


def test_the_voice_tool_says_numbers_not_logs(home):
    _log(home, [_row(30), _row(20, "ask")])
    said = ls.tool_laya_status({})
    assert "shadow" in said.lower() and "2" in said
    assert "ab" * 8 not in said and "day" not in said


# ── Settings > Laya: owner-only routes; the reset is a press ──────────────────

@pytest.fixture
def client(home, monkeypatch):
    from agent_friday.routes import laya_settings as route
    local, who, press = [True], ["user"], [False]
    monkeypatch.setattr("agent_friday.core._is_local_request", lambda: local[0])
    monkeypatch.setattr("agent_friday.services.screen_click.screen_session", lambda request: press[0])
    app = Flask("laya_status")

    @app.before_request
    def _who():
        g.friday_principal = who[0]
    app.register_blueprint(route.laya_settings_bp)
    c = app.test_client()
    c.local, c.who, c.press = local, who, press
    return c


def test_the_status_route_is_the_owners_on_this_pc_only(client):
    assert client.get("/api/laya/settings/status").status_code == 200
    client.who[0] = "observer"
    assert client.get("/api/laya/settings/status").status_code == 403
    client.who[0], client.local[0] = "user", False
    assert client.get("/api/laya/settings/status").status_code == 403


def test_the_reset_needs_a_press_on_screen(client, home):
    assert client.post("/api/laya/settings/status/reset").status_code == 403
    assert not (home / "runtime" / "laya2" / "status_reset.json").exists()
    client.press[0] = True
    assert client.post("/api/laya/settings/status/reset").status_code == 200
    assert (home / "runtime" / "laya2" / "status_reset.json").exists()


# ── Settings > Laya: the status card ─────────────────────────────────────────

@pytest.mark.parametrize("page", ["index.html", "ui_parts/app.html"])
def test_both_pages_show_the_status_card_with_her_shadow_line(page):
    from pathlib import Path
    root = Path(__file__).resolve().parents[2]
    src = (root / page).read_text(encoding="utf-8")
    i = src.index("data-laya-card':'status'")
    card = src[i:i + 6000]
    for part in ("counts", "seats", "estimate", "shadow", "last", "reset"):
        assert "'data-laya-status':'%s'" % part in card, part
    assert "st.shadow" in card and "agreed" in card and "would_run" in card
    assert "/api/laya/settings/status/reset" in src
