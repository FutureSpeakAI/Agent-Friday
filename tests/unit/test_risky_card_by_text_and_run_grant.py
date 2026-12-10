"""Stephen 12-08 (option b), the two paths the device-unlock rule left behind.

A risky card (it sends, spends, deletes or changes something outside Friday) is approved only after a device
unlock: the paired phone or tablet's unlock-bound key, or a press on this PC confirmed with Windows Hello.

1. By text. A YES and code can never approve a risky card, so the text that offers it carries only a NO code and
   says where to approve it. A YES that arrives anyway changes nothing, keeps the code (a NO still declines) and
   says the same. A card a text may approve (an internal one) is approved by text as before.
2. Run grants. A task card approved on the paired phone with its unlock-bound key mints the run's grant, the same
   as a press confirmed with Hello. A device label without that unlock never does.

Synthetic ids and numbers only.
"""
from __future__ import annotations

import re
import time

import pytest

from agent_friday.phone import config, service
from agent_friday.services import approvals
from tests.unit import phone_fakes

phone_home = phone_fakes.phone_home
fake_twilio = phone_fakes.fake_twilio
quiet = phone_fakes.quiet


def _code(fake):
    return re.search(r"\b(\d{6})\b", fake.sent_bodies()[-1]).group(1)


def _texts_on(monkeypatch):
    phone_fakes.verify_owner(monkeypatch)
    config.update({"sms_approvals": True})
    monkeypatch.setattr(service, "_gate_text", lambda t: t)


def _card(action_class=None, title="Send email to someone"):
    return approvals.create_approval(kind="external_message", subject_type="email",
                                     subject_id="x:%s" % time.time(), title=title,
                                     action_description=title, action_class=action_class, force_gate=True)


# ── 1. By text ──────────────────────────────────────────────────────────────

def test_a_risky_card_is_offered_by_text_with_a_no_code_only(phone_home, fake_twilio, monkeypatch, quiet):
    _texts_on(monkeypatch)
    assert approvals.is_risky_card(_card())
    assert service.offer_pending_approvals() == 1
    body, code = fake_twilio.sent_bodies()[-1], _code(fake_twilio)
    assert "NO %s" % code in body
    assert "YES %s" % code not in body, "a text never approves this card, so it is not offered a YES"
    assert "phone" in body and "Windows Hello" in body, "the text says where it can be approved"


def test_a_yes_to_a_risky_card_changes_nothing_and_keeps_the_code(phone_home, fake_twilio, monkeypatch, quiet):
    _texts_on(monkeypatch)
    card = _card()
    service.offer_pending_approvals()
    code = _code(fake_twilio)
    reply = service.handle_approval_reply("YES %s" % code)
    assert "no longer waiting" not in reply, "the card is still waiting; the reply must not say otherwise"
    assert "Nothing was changed" in reply and "phone" in reply and "Windows Hello" in reply
    assert approvals.get_approval(card["approval_id"])["status"] == "pending"
    assert service.offer_pending_approvals() == 0, "not texted a second time"
    service.handle_approval_reply("NO %s" % code)
    assert approvals.get_approval(card["approval_id"])["status"] == "denied", "the code still declines it"


def test_an_internal_card_is_still_approved_by_text(phone_home, fake_twilio, monkeypatch, quiet):
    _texts_on(monkeypatch)
    card = _card(action_class="internal", title="Tidy Friday's own notes")
    assert not approvals.is_risky_card(card)
    assert service.offer_pending_approvals() == 1
    code = _code(fake_twilio)
    assert "YES %s" % code in fake_twilio.sent_bodies()[-1]
    assert service.handle_approval_reply("yes %s" % code).startswith("Approved")
    rec = approvals.get_approval(card["approval_id"])
    assert rec["status"] == "approved" and rec["decided_by"] == "owner:sms"
    assert "does not match" in service.handle_approval_reply("YES %s" % code)   # single use
    assert service.offer_pending_approvals() == 0                               # not re-offered


# ── 2. Run grants ───────────────────────────────────────────────────────────

def _rg():
    from agent_friday.services import run_grants
    return run_grants


def _task_card(scope):
    return approvals.create_approval(
        kind="tool_call", subject_type="tool", subject_id="create_task:%s" % scope, title="Create a task",
        action_description="Create a task", action_class="outward", force_gate=True,
        payload={"tool": "create_task", "input": {},
                 "run_grant": _rg().card_extras("create_task", {"run_id": scope})})


def test_a_task_card_approved_on_the_unlocked_phone_mints_the_run_grant(phone_home, unlocked_device):
    from agent_friday.governance import action_gate as ag
    scope = "wfr_test_unlock_rg_1"
    card = _task_card(scope)
    rec, changed = approvals.decide_with_outcome(card["approval_id"], "approve", decided_by=unlocked_device)
    assert changed and rec["status"] == "approved" and rec["decided_unlock"] == "device"
    g = _rg().mint_on_approval(approvals.get_approval(card["approval_id"]))
    assert g and g["scope"] == scope, "the owner's unlock on the phone covers the run, as a Hello press does"
    ag.revoke_grant(g["grant_id"])


@pytest.mark.parametrize("unlock", ["", "biometric", "windows_hello"],
                         ids=["no-unlock", "fingerprint-only", "hello-under-a-device-label"])
def test_a_device_label_without_its_unlock_mints_nothing(unlock):
    rec = {"approval_id": "appr_unlock_rg_2", "status": "approved",
           "decided_by": approvals.DEVICE_LABEL + "test-unlocked-phone", "decided_source": "device",
           "payload": {"tool": "create_task", "input": {},
                       "run_grant": _rg().card_extras("create_task", {"run_id": "wfr_test_unlock_rg_2"})}}
    if unlock:
        rec["decided_unlock"] = unlock
    assert _rg().mint_on_approval(rec) is None
