"""Every settings row declares its class; a power goes off by voice at once, and on only by a press (NS-44.2-2, PF-28).

Stephen's PF-28 ruling: "off by voice, on only by your tap". services/setting_proposals names each row's class:
a preference (how something looks or runs), a power (something Friday may do on her own), or a check (a factuality
check, with its own press rule in services/head_switch). A card that would turn a power on is marked power_on, and
only the Approve press on this PC's own screen approves it: never a spoken, typed or texted yes. Turning a power off
by voice is made at once and kept for Undo; the Undo that would turn it back on is a press too.
"""
import time

import pytest

from agent_friday.services import approvals
from agent_friday.services import setting_proposals as sp
from tests.unit.phone_fakes import phone_home  # noqa: F401


CLASSES = {"preference", "power", "check"}


def test_every_settings_row_declares_a_class():
    tools = set(sp.TOOL_OF.values()) | (set(sp.SETTINGS_TOOLS) - {"set_setting"})
    missing = sorted(t for t in tools if sp.CLASS_OF.get(t) not in CLASSES)
    assert missing == [], "rows with no class: %s" % missing


def test_the_powers_are_the_ones_that_let_friday_act_or_reach_further():
    assert sp.CLASS_OF["live_laya"] == "power", "Laya acting on her own during cloud calls"
    assert sp.CLASS_OF["tv_memory"] == "power", "what the TV may remember"
    assert sp.CLASS_OF["laya_check"] == "check"
    assert sp.CLASS_OF["big_mode"] == "preference"
    assert sp.is_power("live_laya") and not sp.is_power("big_mode")


class _Ask:
    action = "ask"
    reason = ""


@pytest.fixture
def raised(monkeypatch):
    from agent_friday.governance import action_gate
    seen = []

    def authorize_external(name, detail, **k):
        seen.append({"name": name, "detail": dict(detail), **k})
        return _Ask()
    monkeypatch.setattr(action_gate, "authorize_external", authorize_external)
    return seen


def test_a_card_that_turns_a_power_on_is_marked_and_says_only_a_press(raised):
    said = sp.hold("live_laya", {"mode": "on"}, old="shadow", new="on")
    assert said.startswith("SETTING_NEEDS_PRESS"), said
    assert "press" in said.lower() and "screen" in said.lower()
    assert raised[0]["detail"].get("power_on") is True
    assert "press" in raised[0]["description"].lower()


def test_a_preference_card_is_unchanged(raised):
    said = sp.hold("big_mode", {"mode": "on"}, old="off", new="on")
    assert said.startswith("SETTING_NEEDS_YES"), said
    assert "power_on" not in raised[0]["detail"]


def _power_card():
    return approvals.create_approval(
        kind="governed_action", subject_type="setting", subject_id="settings.laya.live_reflex:%s" % time.time(),
        title="Friday wants to change Laya acting on her own during cloud calls",
        action_description="change the setting from shadow to on", force_gate=True, requested_by="friday",
        payload={"handler": sp.HANDLER, "tool": "live_laya", "input": {"mode": "on"},
                 "path": "settings.laya.live_reflex", "old": "shadow", "new": "on", "power_on": True})


@pytest.mark.parametrize("decided_by", ["owner", "owner:/voice/", "owner:chat", "owner:sms", "owner:ui"])
def test_no_spoken_typed_or_unverified_yes_approves_a_power_on_card(phone_home, decided_by):  # noqa: F811
    """owner:ui without a verified press on this PC is the plain owner (approvals.decide)."""
    card = _power_card()
    assert approvals.decide(card["approval_id"], "approve", decided_by=decided_by)["status"] == "pending"
    assert approvals.decide(card["approval_id"], "deny", decided_by="owner:/voice/")["status"] == "denied", \
        "declining stays open to every channel"


def test_a_verified_press_approves_a_power_on_card(phone_home, monkeypatch):  # noqa: F811
    monkeypatch.setattr(approvals, "_press_granted", lambda approval_id=None: True)
    card = _power_card()
    assert approvals.decide(card["approval_id"], "approve", decided_by="owner:ui")["status"] == "approved"


# -- off by voice, at once, with Undo -------------------------------------------------------------------------------

def test_turning_a_power_off_by_voice_is_made_at_once_and_kept_for_undo(monkeypatch):
    from agent_friday.services import live_laya
    box = {"mode": "on", "changes": []}
    monkeypatch.setattr(live_laya, "reflex_mode", lambda s=None: box["mode"])
    monkeypatch.setattr(live_laya, "set_reflex_mode", lambda m: box.update(mode=m))
    monkeypatch.setattr(live_laya, "_settings", lambda: {"voice_live_reflex": box["mode"]}, raising=False)
    monkeypatch.setattr(sp, "hold", lambda *a, **k: pytest.fail("turning a power off raised a card"))
    monkeypatch.setattr(sp, "record_change", lambda tool, **k: box["changes"].append((tool, k)))
    said = live_laya.handle({"action": "reflex", "mode": "off"})
    assert said.startswith("Done"), said
    assert box["mode"] == "off"
    assert [(t, k["old"], k["new"], k["snapshot"]) for t, k in box["changes"]] == [
        ("live_laya", "on", "off", {"voice_live_reflex": "on"})]
    assert box["changes"][0][1].get("power_off") is True


# The Undo route (a press for a power turned back on) is tests/api/test_setting_undo_press.py.


# -- Dispatch 19:55 ruling: switch_model is a preference; research retention is a power ----------------------------
# Retention is how long finished research is kept. Keeping more (a longer period, or keeping everything) takes the
# owner's press. Keeping less (a shorter period, or a number of days in place of keeping everything) may be asked
# by voice; because it removes research that cannot be brought back, it still waits for the owner's Yes, which may
# be spoken.

def test_the_dispatch_ruling_on_the_two_rows():
    assert sp.CLASS_OF["switch_model"] == "preference"
    assert sp.CLASS_OF["research_retention"] == "power"


@pytest.fixture
def retention(monkeypatch, raised):
    from agent_friday.services.research import objects as ro
    box = {"days": 30}
    monkeypatch.setattr(ro, "retention_days", lambda: box["days"])
    monkeypatch.setattr(ro, "due_for_removal", lambda days: [])
    return box


@pytest.mark.parametrize("now,value", [(30, "90"), (30, "keep")])
def test_keeping_research_longer_is_a_press_only_card(retention, raised, now, value):
    retention["days"] = now
    said = sp.tool({"path": sp.RESEARCH_RETENTION_PATH, "value": value})
    assert said.startswith("SETTING_NEEDS_PRESS"), said
    assert raised[-1]["detail"].get("power_on") is True


@pytest.mark.parametrize("now,value", [(90, "30"), (0, "30")])
def test_keeping_research_for_less_may_be_asked_by_voice_and_waits_for_a_yes(retention, raised, now, value):
    retention["days"] = now
    said = sp.tool({"path": sp.RESEARCH_RETENTION_PATH, "value": value})
    assert said.startswith("SETTING_NEEDS_YES"), said
    assert "power_on" not in raised[-1]["detail"]
