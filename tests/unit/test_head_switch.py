"""The owner's switch for a factuality check (build plan F1): it ships watching, says the recommended setting,
turns ON only by a press on screen, and goes back to watching or off without a card. Voice reaches it through
set_setting's row path, so the voice contract carries no new tool.

Red on main: services/head_switch does not exist, set_setting has no settings.laya.check row, and nothing
applies a decision head's laya_threshold card (decision_heads.apply_owner_change has no caller).
"""
from __future__ import annotations

import pytest

KEY = b"k" * 32
HID = "evidence.sufficient"


@pytest.fixture
def env(tmp_path, monkeypatch):
    from agent_friday.services import approvals, decision_heads as dh
    friday = tmp_path / "friday"
    friday.mkdir()
    monkeypatch.setenv("FRIDAY_HOME", str(friday))
    monkeypatch.delenv("FRIDAY_TRIAL", raising=False)
    monkeypatch.setattr(dh, "_key", lambda: KEY)
    dh._reset_caches_for_tests()
    store = {}

    def create(**kw):
        aid = "appr_check%02d" % (len(store) + 1)
        store[aid] = dict(kw, approval_id=aid, id=aid, status="pending")
        return dict(store[aid])

    monkeypatch.setattr(approvals, "create_approval", create)
    monkeypatch.setattr(approvals, "get_approval", lambda i: dict(store[i]) if i in store else None)
    yield store
    dh._reset_caches_for_tests()


def _decide(store, aid, by):
    from agent_friday.services import head_switch as hs
    store[aid].update(status="approved", decided_by=by)
    hs._on_decision(dict(store[aid]))


def test_it_ships_watching_and_says_the_recommended_setting(env):
    from agent_friday.services import head_switch as hs
    row = next(r for r in hs.rows() if r["check"] == "library_evidence")
    assert row["mode"] == "shadow" and row["recommended"] == "act" and row["recommended_label"] == "Recommended"
    assert row["why"].startswith("Recommended: on.") and row["path"] == "settings.laya.check.library_evidence"


def test_on_raises_the_heads_own_card_and_changes_nothing_yet(env):
    from agent_friday.services import decision_heads as dh, head_switch as hs
    out = hs.set_mode("library_evidence", "on", actor="model")
    assert out["text"].startswith("SETTING_NEEDS_PRESS")
    rec = env[out["approval_id"]]
    change = {"mode": "act", "thresholds": dh.effective(HID)["thresholds"]}
    assert rec["kind"] == "laya_threshold" and rec["payload"] == dh.card_payload(HID, change=change)
    assert rec["title"] == dh.card_text(HID, change=change)[0]
    assert hs.current("library_evidence") == "shadow"


def test_a_spoken_yes_does_not_turn_it_on_and_a_press_does(env):
    from agent_friday.services import head_switch as hs
    aid = hs.set_mode("library_evidence", "on", actor="model")["approval_id"]
    _decide(env, aid, "owner:voice")
    assert hs.current("library_evidence") == "shadow"
    aid2 = hs.set_mode("library_evidence", "on", actor="model")["approval_id"]
    _decide(env, aid2, "owner:ui")
    assert hs.current("library_evidence") == "act"


def test_a_pressed_card_applies_once(env):
    from agent_friday.services import decision_heads as dh, head_switch as hs
    aid = hs.set_mode("library_evidence", "on", actor="model")["approval_id"]
    _decide(env, aid, "owner:ui")
    hs.set_mode("library_evidence", "watching", actor="owner:ui")
    hs._on_decision(dict(env[aid]))                            # the same card again
    assert hs.current("library_evidence") == "shadow"
    assert [r["card"] for r in dh.history(HID)].count(aid) == 1


def test_the_owners_own_path_to_watching_and_off_needs_no_card(env):
    from agent_friday.services import head_switch as hs
    _decide(env, hs.set_mode("library_evidence", "on", actor="model")["approval_id"], "owner:ui")
    n = len(env)
    assert hs.set_mode("library_evidence", "watching", actor="owner:ui")["ok"]
    assert hs.current("library_evidence") == "shadow"
    assert hs.set_mode("library_evidence", "off", actor="owner:ui")["ok"] and hs.current("library_evidence") == "off"
    assert len(env) == n


@pytest.fixture
def held(monkeypatch):
    """setting_proposals.hold's real path, with the governance check answering 'ask the owner'."""
    from agent_friday.governance import action_gate
    seen = []

    class Verdict:
        action, reason, detail = "ask", "", {}

    def authorize(name, detail, **kw):
        seen.append((name, detail))
        return Verdict()

    monkeypatch.setattr(action_gate, "authorize_external", authorize)
    return seen


def test_a_model_cannot_turn_a_pressed_check_down_on_its_own_word(env, held):
    """A poisoned passage asking the model to switch the check off gets a card for the owner's Yes, nothing more."""
    from agent_friday.services import decision_heads as dh, head_switch as hs
    _decide(env, hs.set_mode("library_evidence", "on", actor="model")["approval_id"], "owner:ui")
    for word in ("off", "watching"):
        out = hs._tool_laya_check({"action": "set", "check": "library_evidence", "mode": word})
        assert out.startswith("SETTING_NEEDS_YES") and hs.current("library_evidence") == "act"
    assert [d["tool"] for _n, d in held] == ["laya_check", "laya_check"]
    assert all(r["actor"] != "owner" for r in dh.history(HID))


def test_on_the_owners_yes_it_changes_and_says_who(env, held):
    from agent_friday.services import decision_heads as dh, head_switch as hs, setting_proposals as sp
    _decide(env, hs.set_mode("library_evidence", "on", actor="model")["approval_id"], "owner:ui")
    tok = sp._APPROVED.set(True)                      # the setting card's Yes re-runs the tool like this
    try:
        out = hs._tool_laya_check({"action": "set", "check": "library_evidence", "mode": "off"})
    finally:
        sp._APPROVED.reset(tok)
    assert out.startswith("Done.") and hs.current("library_evidence") == "off"
    assert {r["actor"] for r in dh.history(HID) if r["action"] in ("undo", "write") and r["card"] == ""} \
        == {"owner:setting_card"}
    assert sp.last_change("settings.laya.check")["by"].startswith("Friday, by a proposal you accepted")


def test_the_settings_undo_never_claims_to_turn_a_check_back_on(env, held):
    from agent_friday.services import head_switch as hs, setting_proposals as sp
    tok = sp._APPROVED.set(True)
    try:
        hs._tool_laya_check({"action": "set", "check": "library_evidence", "mode": "off"})
    finally:
        sp._APPROVED.reset(tok)
    assert sp.changes("settings.laya.check")[0]["undoable"] is False
    res = sp.undo(path="settings.laya.check")
    assert res["ok"] is False and "press" in res["text"]
    assert sp.tool({"op": "undo", "path": "settings.laya.check"}).startswith("SETTING_FAIL")
    assert hs.current("library_evidence") == "off"


def test_set_mode_never_assumes_the_owner():
    import inspect
    from agent_friday.services import head_switch as hs
    assert inspect.signature(hs.set_mode).parameters["actor"].default is inspect.Parameter.empty


def test_another_heads_card_is_not_ours(env):
    from agent_friday.services import decision_heads as dh, head_switch as hs
    change = {"mode": "act", "thresholds": dh.effective("triage.mail")["thresholds"]}
    env["appr_other"] = {"approval_id": "appr_other", "id": "appr_other", "kind": "laya_threshold",
                         "status": "approved", "decided_by": "owner:ui",
                         "payload": dh.card_payload("triage.mail", change=change),
                         "title": dh.card_text("triage.mail", change=change)[0]}
    hs._on_decision(dict(env["appr_other"]))
    assert dh.effective("triage.mail")["mode"] != "act"


def test_set_setting_reaches_the_switch_by_its_row_path(env):
    from agent_friday.services import setting_proposals as sp
    assert sp._route("settings.laya.check.library_evidence", "on") == (
        "laya_check", {"action": "set", "check": "library_evidence", "mode": "on"})
    assert sp._route("settings.laya.check.library_evidence", "") == (
        "laya_check", {"action": "status", "check": "library_evidence"})
    assert "laya_check" in sp.SETTINGS_TOOLS


def test_by_voice_the_row_is_on_set_setting_and_the_contract_stays_under_its_ceiling():
    from agent_friday.services import agent, voice_engine as ve
    assert "set_setting" in ve._voice_tool_names() and "laya_check" not in ve._voice_tool_names()
    decl = next(t for t in agent.CLAUDE_TOOLS if t["name"] == "set_setting")
    assert ".laya.check.library_evidence" in decl["description"]
    assert agent.CLAUDE_TOOL_HANDLERS.get("laya_check") is not None


def test_the_switch_is_internal_and_not_a_laya_module():
    from agent_friday.governance import action_gate
    from agent_friday.services import head_switch as hs
    assert action_gate.classify("laya_check", {"action": "set", "check": "library_evidence", "mode": "on"})[0] \
        == action_gate.INTERNAL
    assert not hs.__file__.replace("\\", "/").rsplit("/", 1)[1].startswith("laya")


def test_from_off_back_to_watching_is_a_press_too(env):
    from agent_friday.services import decision_heads as dh, head_switch as hs
    assert hs.set_mode("library_evidence", "off", actor="owner:ui")["ok"] and hs.current("library_evidence") == "off"
    out = hs.set_mode("library_evidence", "watching", actor="model")
    assert out["text"].startswith("SETTING_NEEDS_PRESS") and hs.current("library_evidence") == "off"
    assert env[out["approval_id"]]["payload"] == dh.card_payload(HID, undo=True)
    _decide(env, out["approval_id"], "owner:voice")
    assert hs.current("library_evidence") == "off"
    _decide(env, out["approval_id"], "owner:ui")
    assert hs.current("library_evidence") == "shadow"
