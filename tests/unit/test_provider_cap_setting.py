"""A daily spending cap for one provider, by sentence: set_setting's settings.spending.provider_cap.<provider> row.

A cap is money, so it is a diff the owner says Yes to on its card, every time (never done at once by asking):
setting one, changing it and taking it off all wait for the Yes, and the row's own Undo puts it back. A provider
is named by any of its names (gemini, google-gemini and Google are one family); a local provider or a name that
is no one provider is refused, because a cap on it could never stop anything. With no value the row says the
cap, today's spend and the recommendation, and changes nothing. Synthetic data only.
"""
from __future__ import annotations

import pytest

from agent_friday.core import _load_settings, _save_settings
from agent_friday.governance import action_gate as ag
from agent_friday.services import agent, approvals as ap, desktop_bus
from agent_friday.services import setting_proposals as sp
from agent_friday.services import spending_caps as sc


@pytest.fixture
def world(tmp_path, monkeypatch, friday_dir):
    from agent_friday.services import dissent_gate as dg
    desktop_bus.reset()
    monkeypatch.setattr(ap, "APPROVALS_FILE", tmp_path / "approvals.json")
    monkeypatch.setattr(dg, "EVENTS_PATH", tmp_path / "dissent_events.jsonl")
    monkeypatch.setattr(ag, "verify_claws", lambda: (True, "ok"))
    monkeypatch.setattr(sp, "_store", lambda: tmp_path / "setting_changes.json")
    _save_settings({"spending_caps": {"provider_daily": {}}})
    yield
    _save_settings({"spending_caps": {"provider_daily": {}}})
    desktop_bus.reset()


def _card():
    rows = [r for r in ap.list_approvals(kind="governed_action") if (r.get("payload") or {}).get("handler") == sp.HANDLER]
    rows.sort(key=lambda r: (r.get("status") == "pending", r.get("created_at") or 0))
    return rows[-1] if rows else None


def _set(path, value=None):
    inp = {"path": path}
    if value is not None:
        inp["value"] = value
    return agent._tool_set_setting(inp)


def _caps():
    return sc.provider_daily_caps(_load_settings())


def test_setting_a_provider_cap_waits_for_the_yes_then_the_cap_holds(world):
    out = _set("settings.spending.provider_cap.gemini", "$1.50")
    assert out.startswith("SETTING_NEEDS_YES"), out
    assert "Google" in out and "no cap of its own → $1.50 a day" in out and "Nothing has changed" in out
    assert _caps() == {}
    ap.decide_with_outcome(_card()["approval_id"], "approve", decided_by="owner")
    assert _caps() == {"google": 1.5}
    rows = sp.changes("settings.spending.provider_cap")
    assert len(rows) == 1 and (rows[0]["old"], rows[0]["new"]) == ("no cap of its own", "$1.50 a day")
    assert sp.undo(path="settings.spending.provider_cap")["ok"] is True and _caps() == {}


def test_changing_and_taking_off_a_cap_each_wait_for_the_yes(world):
    _save_settings({"spending_caps": {"provider_daily": {"kie": 2.0}}})
    out = _set("settings.spending.provider_cap.kie", "0.5")
    assert out.startswith("SETTING_NEEDS_YES") and "$2.00 a day → $0.50 a day" in out, out
    out = _set("settings.spending.provider_cap.kie", "off")
    assert out.startswith("SETTING_NEEDS_YES") and "$2.00 a day → no cap of its own" in out, out
    assert _caps() == {"kie": 2.0}
    ap.decide_with_outcome(_card()["approval_id"], "approve", decided_by="owner")
    assert _caps() == {}


def test_asking_is_never_the_decision_for_money(world):
    """The dock's by-asking choice does not reach a cap: a cap always keeps its card."""
    _save_settings({"dock_by_asking": "apply_with_undo"})
    assert _set("settings.spending.provider_cap.openai", "3").startswith("SETTING_NEEDS_YES")
    assert _caps() == {}


@pytest.mark.parametrize("name", ["ollama-local", "local-comfyui", "creative-cloud", "not-a-provider!", ""])
def test_a_local_provider_or_no_one_provider_is_refused(world, name):
    out = _set("settings.spending.provider_cap." + name if name else "settings.spending.provider_cap", "1")
    assert out.startswith("SETTING_FAIL"), out
    assert _card() is None and _caps() == {}


@pytest.mark.parametrize("name,why", [("elevenlabs", "spending check"), ("brave", "spending check"),
                                      ("inworld", "spending check"), ("higgsfield", "not recorded")])
def test_a_provider_a_cap_could_not_stop_is_refused_with_the_reason(world, name, why):
    out = _set("settings.spending.provider_cap." + name, "1")
    assert out.startswith("SETTING_FAIL") and "could not stop anything" in out and why in out, out
    assert _card() is None and _caps() == {}


@pytest.mark.parametrize("value", ["lots", "-2", "1e9", "nan", "0", "$0"])
def test_a_figure_that_is_no_amount_is_refused(world, value):
    out = _set("settings.spending.provider_cap.google", value)
    assert out.startswith("SETTING_FAIL") and "an amount a day" in out and "say off" in out, out
    assert _card() is None


def test_no_value_says_the_cap_todays_spend_and_the_recommendation(world, monkeypatch):
    from agent_friday.services import cost_meter as cm
    monkeypatch.setattr(cm, "spend_today_by_provider", lambda: {"gemini": 0.25, "google-gemini": 0.05, "kie": 9.0})
    _save_settings({"spending_caps": {"provider_daily": {"google": 1.0}}})
    out = _set("settings.spending.provider_cap.google")
    assert out.startswith("PROVIDER_CAP:"), out
    assert "Google" in out and "$1.00 a day" in out and "$0.30" in out and "Recommended" in out
    assert _card() is None


def test_voice_has_the_provider_cap_row():
    from agent_friday.services import voice_engine as ve
    assert "set_setting" in ve._VOICE_SHARED_TOOLS
    desc = next(t for t in agent.CLAUDE_TOOLS if t["name"] == "set_setting")["description"]
    assert "spending.provider_cap" in desc
