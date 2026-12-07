"""Laya job B, slice B1: Stephen's rule pinned through the real gate (spec LAYA_MVP_JOBS_STORM_2026-12-07, bars B1/B2).

"Any tool step that sends, spends, deletes or changes outside Friday goes to an approval card. Read-only actions
never get a card."

These tests run the real ``action_gate.classify`` and ``authorize``. Only what is outside the rule is held still:
the cLaws check, the outward holds, safe mode and the owner's standing grants (decision BD3 keeps those).

- With nobody to ask in chat (a scheduled task), every step in each class is carded: by the gate, or by the tool's
  own card (SELF_GATED: the handler raises it).
- In an interactive chat with nothing from outside content, today's gate asks in chat ("confirm") instead. Whether
  that becomes a card is decision BD2 (Stephen's call), so this file pins only that such a step is never run
  unasked.
- A detail from outside content always means a card.
- Reads never get a card, in either context.

The known-bad case (bar B1): a table edit that moves one of these tools to INTERNAL must fail here.
"""
from __future__ import annotations

import pytest

from agent_friday.governance import action_gate as G

#: Representative tools for each class in Stephen's rule, as the gate's own tables name them.
SEND = ("text_by_phone", "content_schedule_post")
SPEND = ("domain_action",)
DELETE = ("delete_calendar_event", "delete_task")
CHANGE_OUTSIDE = ("update_calendar_event", "save_google_contact", "book_slot", "organize_email")
RISKY = SEND + SPEND + DELETE + CHANGE_OUTSIDE
READS = ("search_email", "check_email", "query_calendar", "find_calendar_events", "read_doc", "search_contacts",
         "list_tasks", "search_drive")

UNATTENDED = {"scheduled": True, "task_id": "b1-task"}
INTERACTIVE = {"session_id": "b1-chat"}


@pytest.fixture(autouse=True)
def _still(monkeypatch):
    """Hold still what the rule does not cover: integrity, holds, safe mode and the owner's own grants."""
    monkeypatch.setattr(G, "verify_claws", lambda *a, **k: (True, "intact"))
    monkeypatch.setattr(G, "outward_hold", lambda: None)
    monkeypatch.setattr(G, "_authority_hold", lambda: None)
    monkeypatch.setattr(G, "_send_grant", lambda *a, **k: None)
    monkeypatch.setattr(G, "_use_grant", lambda *a, **k: None)
    monkeypatch.setattr(G, "_grant_covers", lambda *a, **k: False)
    from agent_friday.services import safe_mode
    monkeypatch.setattr(safe_mode, "active", lambda: False)
    monkeypatch.setattr(safe_mode, "refusal", lambda *a, **k: None)


def _decide(tool, ctx, *, tainted=False):
    """The real classify, then the real decision (as authorize does), for a call with no arguments of note."""
    klass, why = G.classify(tool, {}, ctx)
    return G._decide(tool, klass, why, dict(ctx), tainted, args={}, clean=not tainted)


def _carded(tool, v) -> bool:
    """A card decides it: the gate's own, or the tool's (SELF_GATED handlers raise their card)."""
    if v.action == "card":
        return True
    return tool in G.SELF_GATED and v.action == "allow" and "own approval card" in v.reason


# ── each class is carded when nobody can be asked in chat ────────────────────

@pytest.mark.parametrize("tool", RISKY)
def test_each_risky_class_is_carded_when_nobody_can_be_asked(tool):
    v = _decide(tool, UNATTENDED)
    assert _carded(tool, v), (tool, v.action, v.klass, v.reason)


@pytest.mark.parametrize("tool", RISKY)
def test_a_detail_from_outside_content_always_means_a_card(tool):
    for ctx in (UNATTENDED, INTERACTIVE):
        v = _decide(tool, ctx, tainted=True)
        assert _carded(tool, v), (tool, ctx, v.action, v.reason)


@pytest.mark.parametrize("tool", RISKY)
def test_in_chat_a_risky_step_is_never_run_unasked(tool):
    """BD2 decides confirm or card here; either way the owner is asked first."""
    v = _decide(tool, INTERACTIVE)
    assert v.action in ("confirm", "card") or _carded(tool, v), (tool, v.action, v.reason)


def test_every_outward_table_entry_is_carded_when_nobody_can_be_asked():
    """The whole outward table, not just the samples: a tool added there is carded unattended from day one."""
    missed = []
    for tool in sorted(G.OUTWARD_TOOLS):
        v = _decide(tool, UNATTENDED)
        if v.action == "deny":
            continue                      # held for its own reason (a connected-service hold): never run either
        if not _carded(tool, v):
            missed.append((tool, v.action, v.reason))
    assert missed == []


def test_a_tool_no_table_names_is_treated_as_outward_and_carded():
    v = _decide("b1_unheard_of_tool", UNATTENDED)
    assert v.action == "card"


# ── reads never get a card ───────────────────────────────────────────────────

@pytest.mark.parametrize("tool", READS)
def test_a_read_never_gets_a_card(tool):
    for ctx in (UNATTENDED, INTERACTIVE):
        v = _decide(tool, ctx)
        assert v.action == "allow", (tool, ctx, v.action, v.klass, v.reason)
        assert v.klass in (G.OBSERVE, G.INTERNAL)


def test_a_draft_in_the_owners_own_mailbox_is_not_a_send():
    """It reaches nobody; the send that could is asked separately (spec question 8)."""
    for ctx in (UNATTENDED, INTERACTIVE):
        v = _decide("draft_email", ctx)
        assert (v.action, v.klass) == ("allow", G.INTERNAL)
