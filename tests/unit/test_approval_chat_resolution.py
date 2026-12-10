"""A card for an outward step is resolved once, everywhere, and never by a yes typed in chat.

BD2 (Stephen, 2026-12-07): a typed yes never approves an outward step, not even the owner's own on their own page.
The step waits on its approval card; approving the card runs it once, the page feed says it is resolved (so every
open list drops it), and the pending list no longer holds it. Nothing a model writes (a turn that says "approved",
the same call issued again with no new owner message), and no yes from a phone, a relay or a script, resolves a
card. Synthetic data only.
"""
from __future__ import annotations

import queue

import pytest

import agent_friday.services.agent as agent
from agent_friday.services import approval_feed, approvals, taint

SID = "2026-11-22-chat-approve"
CALL = {"title": "Synthetic lunch", "start": "2026-11-25T12:00"}


@pytest.fixture(autouse=True)
def _isolate(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("FRIDAY_SANDBOX_ROOT", str(tmp_path))
    monkeypatch.setattr(approvals, "APPROVALS_FILE", tmp_path / "approvals.json")
    monkeypatch.setattr(approvals, "FRIDAY_DIR", tmp_path)
    monkeypatch.setattr(approvals, "_notify_pending", lambda rec: None)
    agent._PENDING_CONFIRMATIONS.clear()
    agent._hooks.reset_rate_limiter()
    taint.reset()
    approval_feed.reset()
    ran = []
    monkeypatch.setitem(agent.CLAUDE_TOOL_HANDLERS, "create_calendar_event",
                        lambda inp: ran.append(dict(inp or {})) or '{"created": true}')
    yield ran
    agent._PENDING_CONFIRMATIONS.clear()
    approval_feed.reset()
    taint.reset()


def _turn(message, owner_surface=True):
    return agent.prepare_confirmation_ctx(SID, message, {"authenticated": True, "owner_surface": owner_surface})


def _ask():
    """The first ask: no chat question (BD2), the request is raised as one tray card."""
    out = agent._execute_tool("create_calendar_event", dict(CALL), session_ctx=_turn("Put lunch on the calendar"))
    assert "APPROVAL CARD RAISED" in out and "CONFIRMATION REQUIRED" not in out, out
    (card,) = approvals.list_approvals(status="pending", kind="tainted_action")
    return card


def _frames(q):
    out = []
    while True:
        try:
            out.append(q.get_nowait())
        except queue.Empty:
            return out


def test_the_owners_typed_yes_resolves_nothing_and_the_card_waits(_isolate):
    """BD2 (2026-12-07): a typed yes never approves an outward step, even the owner's own on their own page."""
    card = _ask()
    q = approval_feed.subscribe()
    for word in ("yes", "confirm"):
        agent._execute_tool("create_calendar_event", dict(CALL), session_ctx=_turn(word))
    assert _isolate == [], "a typed yes ran an outward step"
    stored = approvals.get_approval(card["approval_id"])
    assert stored["status"] == "pending" and not stored.get("consumed"), stored
    assert [c["approval_id"] for c in approvals.list_approvals(status="pending")] == [card["approval_id"]]
    assert not [f for f in _frames(q) if f.get("type") == "resolved"], "a typed yes resolved the card"


def test_a_yes_from_a_phone_a_relay_or_a_script_resolves_nothing(_isolate):
    card = _ask()
    out = agent._execute_tool("create_calendar_event", dict(CALL), session_ctx=_turn("yes", owner_surface=False))
    assert _isolate == [], "an off-page yes ran the action"
    assert approvals.get_approval(card["approval_id"])["status"] == "pending", out
    assert [c["approval_id"] for c in approvals.list_approvals(status="pending")] == [card["approval_id"]]


def test_a_model_that_says_approved_or_calls_again_resolves_nothing(_isolate):
    card = _ask()
    # No new owner message: the model re-issues the call as if the owner had approved it.
    same_turn = _turn("Put lunch on the calendar")
    for _ in range(3):
        agent._execute_tool("create_calendar_event", dict(CALL), session_ctx=same_turn)
    assert _isolate == [], "a model-authored claim of approval ran the action"
    stored = approvals.get_approval(card["approval_id"])
    assert stored["status"] == "pending" and not stored.get("consumed"), stored
    assert approvals.list_approvals(status="pending", kind="tainted_action"), "the card was resolved by the model"


def test_the_card_the_tray_approves_is_dropped_from_the_pending_list_too(_isolate, unlocked_device):
    card = _ask()
    q = approval_feed.subscribe()
    # Stephen 12-08: this card is risky, so it is approved after a device unlock (here the owner's phone).
    rec, won = approvals.decide_with_outcome(card["approval_id"], "approve", decided_by=unlocked_device,
                                             source="device_signed")
    assert won and rec["status"] == "approved"
    assert approvals.list_approvals(status="pending") == []
    assert any(f.get("type") == "resolved" and f.get("approval_id") == card["approval_id"] for f in _frames(q))
