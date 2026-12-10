"""How long research is kept, by sentence: set_setting's settings.privacy.research_retention row.

A shorter period deletes research, so every change is a card the owner says Yes to; on the Yes the setting is
saved and commissions that ended before the new period are removed at once, the way the task records' retention
does. "Keep" or 0 keeps everything. With no value the row says the setting and what a period would remove, and
changes nothing. Synthetic data only.
"""
from __future__ import annotations

import os
import time

import pytest

from agent_friday.core import _save_settings
from agent_friday.governance import action_gate as ag
from agent_friday.services import agent, approvals as ap, desktop_bus
from agent_friday.services import setting_proposals as sp
from agent_friday.services.research import objects as ro


@pytest.fixture
def world(tmp_path, monkeypatch, friday_dir):
    from agent_friday.services import dissent_gate as dg
    desktop_bus.reset()
    monkeypatch.setattr(ap, "APPROVALS_FILE", tmp_path / "approvals.json")
    monkeypatch.setattr(dg, "EVENTS_PATH", tmp_path / "dissent_events.jsonl")
    monkeypatch.setattr(ag, "verify_claws", lambda: (True, "ok"))
    monkeypatch.setattr(sp, "_store", lambda: tmp_path / "setting_changes.json")
    monkeypatch.setattr(ro, "research_root", lambda: tmp_path / "research")
    _save_settings({"research": {"retention_days": 0}})
    yield
    _save_settings({"research": {"retention_days": 0}})
    desktop_bus.reset()


def _card():
    rows = [r for r in ap.list_approvals(kind="governed_action") if (r.get("payload") or {}).get("handler") == sp.HANDLER]
    rows.sort(key=lambda r: (r.get("status") == "pending", r.get("created_at") or 0))
    return rows[-1] if rows else None


def _set(value=None, path="settings.privacy.research_retention"):
    inp = {"path": path}
    if value is not None:
        inp["value"] = value
    return agent._tool_set_setting(inp)


def _old_delivered(days_ago):
    c = ro.Commission("a sample question")
    c.set_stage(ro.DELIVERED)
    c.ended_at = time.time() - days_ago * 86400
    c.save()
    os.utime(c.meta_path, (c.ended_at, c.ended_at))
    return c


def test_a_period_waits_for_the_yes_then_old_research_goes(world, unlocked_device):
    old, new = _old_delivered(60), _old_delivered(1)
    out = _set("30 days")
    assert out.startswith("SETTING_NEEDS_YES"), out
    assert "kept until you delete it → kept 30 days" in out and "1 finished commission" in out
    assert old.dir.is_dir() and ro.retention_days() == 0
    # Stephen 12-08: a risky card needs a device unlock. A plain yes leaves it waiting; the unlocked phone approves.
    ap.decide_with_outcome(_card()["approval_id"], "approve", decided_by="owner")
    assert ro.retention_days() == 0 and old.dir.is_dir()
    ap.decide_with_outcome(_card()["approval_id"], "approve", decided_by=unlocked_device)
    assert ro.retention_days() == 30
    assert not old.dir.exists() and new.dir.is_dir()


def test_keep_puts_it_back_to_keeping_everything(world, monkeypatch, hello_verified):
    """Keeping everything is keeping more: a power turned up, so only the owner's press approves it (Dispatch
    2026-12-02 19:55, research retention is a power; tests/unit/test_setting_classes.py)."""
    _save_settings({"research": {"retention_days": 30}})
    out = _set("keep")
    assert out.startswith("SETTING_NEEDS_PRESS") and "kept 30 days → kept until you delete it" in out, out
    ap.decide_with_outcome(_card()["approval_id"], "approve", decided_by="owner")
    assert ro.retention_days() == 30, "a plain yes is not the press"
    # Stephen 12-08: the card is risky, so the press is confirmed with Windows Hello (synthetic, tests/conftest).
    monkeypatch.setattr(ap, "_press_granted", lambda approval_id=None: True)
    ap.decide_with_outcome(_card()["approval_id"], "approve", decided_by="owner:ui")
    assert ro.retention_days() == 0


@pytest.mark.parametrize("value", ["soon", "-3", "0.5", "100000"])
def test_a_value_that_is_no_period_is_refused(world, value):
    out = _set(value)
    assert out.startswith("SETTING_FAIL") and "a number of days" in out, out
    assert _card() is None


def test_no_value_says_the_setting_and_changes_nothing(world):
    _old_delivered(60)
    out = _set()
    assert out.startswith("RESEARCH_RETENTION:") and "kept until you delete it" in out, out
    assert "wiki" in out and _card() is None


def test_voice_has_the_research_retention_row():
    from agent_friday.services import voice_engine as ve
    assert "set_setting" in ve._VOICE_SHARED_TOOLS
    desc = next(t for t in agent.CLAUDE_TOOLS if t["name"] == "set_setting")["description"]
    assert "privacy.research_retention" in desc
