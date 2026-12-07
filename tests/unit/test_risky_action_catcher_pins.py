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

import ast
import types
from pathlib import Path

import pytest

from agent_friday.governance import action_gate as G

#: Representative tools for each class in Stephen's rule, as the gate's own tables name them.
SEND = ("text_by_phone", "content_schedule_post")
#: Friday spends only in her browser: a click on a pay button, or typing into a card field. The gate calls both
#: outward (``browser_session.classify``) and the browser handler raises the card (SELF_GATED).
SPEND = ("browser_click", "browser_type")
DELETE = ("delete_calendar_event", "delete_task")
CHANGE_OUTSIDE = ("update_calendar_event", "save_google_contact", "book_slot", "organize_email", "domain_action")
RISKY = SEND + SPEND + DELETE + CHANGE_OUTSIDE

#: The arguments a sample is called with. The browser's are elements on the fake page below.
ARGS = {"browser_click": {"element": 1}, "browser_type": {"element": 2, "text": "0000"}}
_PAGE = {1: {"i": 1, "tag": "button", "type": "button", "name": "Pay now"},
         2: {"i": 2, "tag": "input", "type": "text", "name": "Card number", "autocomplete": "cc-number"}}

#: SELF_GATED samples -> the tests ("file::name") that call the real handler and see ONE card and nothing outward
#: run before the owner answers. A self-gated sample with no entry is pinned by table membership only, which the
#: guard test refuses.
REAL_HANDLER_PINS = {
    "browser_click": ("tests/unit/test_browser_session.py::test_a_pay_click_waits_for_one_card_and_nothing_is_paid",
                      "tests/unit/test_browser_session.py::"
                      "test_a_submit_click_without_an_approved_card_does_not_submit"),
    "browser_type": ("tests/unit/test_browser_session.py::"
                     "test_a_payment_field_waits_for_a_card_and_the_number_is_not_stored",),
    "organize_email": ("tests/unit/test_risky_action_catcher_pins.py::"
                       "test_organize_email_raises_one_card_and_changes_nothing_first",),
    # The service domain_action dispatches to (sites_tools._execute -> domain_operations.execute), with a fake
    # provider and approvals store: one card, zero provider writes until approved, none on any other answer.
    # (A renewal is a registrar checkout link, not a payment: it writes nothing, so it needs no card.)
    "domain_action": ("tests/unit/test_domain_operations.py::test_prepare_does_not_mutate_and_card_contains_exact_change",
                      "tests/unit/test_domain_operations.py::test_nonapproval_causes_zero_writes",
                      "tests/unit/test_domain_operations.py::test_renewal_is_checkout_review_not_a_paid_approval"),
}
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
    from agent_friday.services import browser_session as bs
    page = types.SimpleNamespace(running=True, owner=None, element=lambda i: _PAGE.get(i),
                                 form_of=lambda el: None)
    monkeypatch.setattr(bs, "current", lambda: page)


def _decide(tool, ctx, *, tainted=False):
    """The real classify, then the real decision (as authorize does), with the sample's own arguments."""
    args = dict(ARGS.get(tool, {}))
    klass, why = G.classify(tool, args, ctx)
    return G._decide(tool, klass, why, dict(ctx), tainted, args=args, clean=not tainted)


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


def test_every_self_gated_sample_has_a_real_handler_test():
    """Membership in SELF_GATED says the handler raises a card; only calling the handler shows it does."""
    self_gated = sorted(t for t in RISKY if t in G.SELF_GATED)
    assert self_gated, "no self-gated samples: drop this guard"
    missing = [t for t in self_gated if not REAL_HANDLER_PINS.get(t)]
    assert missing == [], "pinned by table membership only: %s" % missing
    root = Path(__file__).resolve().parents[2]
    for tool, pins in REAL_HANDLER_PINS.items():
        for pin in pins:
            path, name = pin.split("::")
            tree = ast.parse((root / path).read_text(encoding="utf-8"))
            names = {n.name for n in tree.body if isinstance(n, ast.FunctionDef)}
            assert name in names, (tool, pin)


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


# ── a self-gated sample, through its real handler ────────────────────────────

def test_organize_email_raises_one_card_and_changes_nothing_first(tmp_path, monkeypatch):
    """The handler, with a fake Gmail and approvals store: ONE card, and no mail changes before the answer."""
    from agent_friday.services import agent, approvals as ap, desktop_bus
    from tests.screen_fixtures import Page, install_fake_gmail
    desktop_bus.reset()
    try:
        gmail = install_fake_gmail(tmp_path, monkeypatch)
        Page(monkeypatch)
        out = agent._tool_organize_email({"action": "archive", "query": "from:substack.com", "why": "b1"})
        assert out.startswith("CARD_RAISED"), out
        assert len([c for c in ap.list_approvals() if c["status"] == "pending"]) == 1
        assert gmail.changes() == [], "nothing changes before the owner answers"
        card = ap.list_approvals()[0]
        ap.decide(card["approval_id"], "deny")
        assert gmail.changes() == [], "nothing changes on a denied card"
    finally:
        desktop_bus.reset()


# ── BD2 (Stephen, 2026-12-07): a typed "confirm" in chat never approves a risky step ──

@pytest.mark.parametrize("tool", [t for t in RISKY if t not in G.SELF_GATED])
def test_bd2_in_chat_a_risky_step_is_a_card_not_a_chat_confirm(tool):
    """Only the card approves (confirmed by device unlock); the chat yes/no question is never the gate."""
    v = _decide(tool, INTERACTIVE)
    assert v.action == "card", (tool, v.action, v.reason)


@pytest.mark.parametrize("word", ["confirm", "yes"])
def test_bd2_a_typed_confirm_does_not_run_a_risky_step(tmp_path, monkeypatch, word):
    """Through the real chat path: ask, then the owner types the word. Nothing runs; one card waits."""
    from agent_friday.services import agent, approvals as ap, approval_executor
    agent._PENDING_CONFIRMATIONS.clear()
    monkeypatch.setattr(ap, "APPROVALS_FILE", tmp_path / "approvals.json")
    monkeypatch.setattr(ap, "FRIDAY_DIR", tmp_path)
    monkeypatch.setattr(approval_executor, "_post_back", lambda *a: None)
    ran = []
    monkeypatch.setitem(agent.CLAUDE_TOOL_HANDLERS, "delete_task",
                        lambda args: ran.append(dict(args)) or "deleted")

    def turn(text):
        return agent.prepare_confirmation_ctx(
            "same-day", text, {"authenticated": True, "conversation_id": "b1-bd2", "owner_surface": True})
    try:
        agent._execute_tool("delete_task", {"task_id": "t1", "tasklist_id": "l1", "account_id": "acct_work"}, session_ctx=turn("delete the dentist task"))
        second = agent.resume_confirmed_action(turn(word))
        assert ran == [], ("a typed %r ran a delete" % word, str(second)[:200])
        waiting = [c for c in ap.list_approvals(status="pending")]
        assert len(waiting) == 1, waiting
    finally:
        agent._PENDING_CONFIRMATIONS.clear()
