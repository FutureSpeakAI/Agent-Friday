"""A risky card is approved only after a device unlock (Stephen, 2026-12-08, Dispatch 11:00, option b).

Every card for a step that sends, spends, deletes or changes something outside Friday (policy class outward,
spend, irreversible or external_message) is approved only after a device unlock:

* the owner's paired phone or tablet, with an approval key that asks for the device's own unlock on every use
  (device_pairing.device_unlock_key: a PIN, or a fingerprint or face, never a fingerprint-only key), or
* a press on Friday's own page on this PC followed by Windows Hello (services/hello_unlock), where Hello keeps
  the PIN as its fallback. A Hello result without the PIN fallback (fingerprint-only) is refused.

A plain press on the PC no longer approves a risky card; neither does a spoken, typed or texted yes, a yes
claimed in chat, or Friday's own code. A denial never needs an unlock, and an internal card is unchanged
(Hello is not asked for it). Synthetic devices and a fake Hello only.
"""
import pytest

from agent_friday.services import approvals
from tests.unit import phone_fakes

phone_home = phone_fakes.phone_home
pytestmark = pytest.mark.usefixtures("phone_home")

RISKY = ["outward", "spend", "irreversible", "external_message"]


@pytest.fixture
def hello(monkeypatch):
    """A fake Windows Hello: each test sets the answer; every ask is counted."""
    from agent_friday.services import hello_unlock
    box = {"answer": {"result": "Canceled", "pin_fallback": True}, "asked": []}

    def ask(reason):
        box["asked"].append(reason)
        return dict(box["answer"])

    monkeypatch.setattr(hello_unlock, "_ask_windows", ask)
    return box


@pytest.fixture
def pressed(monkeypatch):
    """The request is a verified press on Friday's own page on this PC."""
    monkeypatch.setattr(approvals, "_press_granted", lambda approval_id=None: True)


def _card(policy_class, title="Send the invoice to Sam"):
    return approvals.create_approval(kind="governed_action", subject_type="test", subject_id=f"risky-{policy_class}",
                                     title=title, action_description=title, action_class=policy_class,
                                     force_gate=True, payload={"tool": "send_email"})


def _device(monkeypatch, *, unlock, biometric, device_id="dev-phone"):
    from agent_friday.services import device_pairing
    dev = {"id": device_id, "kind": "phone", "approval_spki": "AAAA", "approval_biometric": biometric,
           "approval_unlock": unlock}
    monkeypatch.setattr(device_pairing, "get_device", lambda d: dict(dev) if d == device_id else None)
    return approvals.DEVICE_LABEL + device_id


def _approve(card, by):
    rec, _won = approvals.decide_with_outcome(card["approval_id"], "approve", decided_by=by)
    return rec


@pytest.mark.parametrize("policy_class", RISKY)
def test_a_plain_pc_press_does_not_approve_a_risky_card(hello, pressed, policy_class):
    card = _card(policy_class)
    assert card["policy_class"] == policy_class and card["status"] == "pending"
    hello["answer"] = {"result": "Canceled", "pin_fallback": True}     # the owner pressed, but Hello was not passed
    assert _approve(card, approvals.SCREEN_LABEL)["status"] == "pending"


@pytest.mark.parametrize("by", ["owner:/voice/", "owner", "owner:chat", "owner:sms", "system:scheduler",
                                "grant:standing", "friday:auto"])
def test_no_spoken_typed_texted_or_in_process_yes_approves_a_risky_card(hello, by):
    card = _card("outward")
    assert _approve(card, by)["status"] == "pending"
    assert hello["asked"] == []                     # Hello is asked only after a press on this PC


def test_a_paired_device_unlock_approves_a_risky_card(hello, monkeypatch):
    card = _card("spend")
    label = _device(monkeypatch, unlock="device", biometric=False)
    rec = _approve(card, label)
    assert rec["status"] == "approved"
    assert rec.get("decided_unlock") == "device"
    assert hello["asked"] == []


@pytest.mark.parametrize("unlock, biometric", [(None, True), (None, False), ("device", True), ("pin", False)])
def test_a_device_key_that_is_not_unlock_bound_does_not_approve(hello, monkeypatch,
                                                                 unlock, biometric):
    card = _card("external_message")
    label = _device(monkeypatch, unlock=unlock, biometric=biometric)
    assert _approve(card, label)["status"] == "pending"


def test_a_pc_press_and_windows_hello_approve_a_risky_card(hello, pressed):
    card = _card("irreversible", title="Delete the old backups")
    hello["answer"] = {"result": "Verified", "pin_fallback": True}
    rec = _approve(card, approvals.SCREEN_LABEL)
    assert rec["status"] == "approved"
    assert rec.get("decided_unlock") == "windows_hello"
    assert len(hello["asked"]) == 1 and "Delete the old backups" in hello["asked"][0]


@pytest.mark.parametrize("by", ["owner", "owner:caption"], ids=["press-without-a-label", "caption-button"])
def test_every_verified_press_is_confirmed_with_hello(hello, pressed, by):
    """A verified press that does not name the screen (the caption's Approve, a page call that sends no label)
    is still a press on this PC (decision_source says desktop_press): it gets Hello, and Hello approves it."""
    card = _card("outward")
    hello["answer"] = {"result": "Verified", "pin_fallback": True}
    rec = _approve(card, by)
    assert rec["status"] == "approved" and rec.get("decided_unlock") == "windows_hello"
    assert len(hello["asked"]) == 1


@pytest.mark.parametrize("by", ["owner", "owner:caption"], ids=["press-without-a-label", "caption-button"])
def test_a_verified_press_without_hello_still_does_not_approve(hello, pressed, by):
    card = _card("spend")
    assert _approve(card, by)["status"] == "pending"
    assert len(hello["asked"]) == 1
    assert approvals.refusal_for(card["approval_id"], "approve", by) is None, \
        "a verified press goes on to Hello; it is not turned away before it"


def test_a_fingerprint_only_hello_result_is_refused(hello, pressed):
    card = _card("outward")
    hello["answer"] = {"result": "Verified", "pin_fallback": False}
    assert _approve(card, approvals.SCREEN_LABEL)["status"] == "pending"


@pytest.mark.parametrize("result", ["Canceled", "DeviceNotPresent", "NotConfiguredForUser", "DisabledByPolicy",
                                    "DeviceBusy", "RetriesExhausted", "", None])
def test_any_hello_answer_but_verified_is_refused(hello, pressed, result):
    card = _card("outward")
    hello["answer"] = {"result": result, "pin_fallback": True}
    assert _approve(card, approvals.SCREEN_LABEL)["status"] == "pending"


def test_a_hello_that_fails_to_run_is_refused(pressed, monkeypatch):
    from agent_friday.services import hello_unlock

    def broken(reason):
        raise OSError("powershell missing")

    monkeypatch.setattr(hello_unlock, "_ask_windows", broken)
    card = _card("outward")
    assert _approve(card, approvals.SCREEN_LABEL)["status"] == "pending"


def test_an_internal_card_is_unchanged_and_hello_is_not_asked(hello, pressed):
    card = _card("internal", title="Rename my goal")
    assert _approve(card, approvals.SCREEN_LABEL)["status"] == "approved"
    assert hello["asked"] == []


def test_a_denial_never_needs_an_unlock(hello):
    card = _card("spend")
    rec, _ = approvals.decide_with_outcome(card["approval_id"], "deny", decided_by="owner")
    assert rec["status"] == "denied"
    assert hello["asked"] == []


def test_the_refusal_says_how_to_approve_it(hello):
    card = _card("outward")
    why = approvals.refusal_for(card["approval_id"], "approve", "owner")
    assert "phone" in why and "Windows Hello" in why


def test_a_yes_claimed_in_chat_does_not_approve_a_risky_tool_confirm(hello):
    inp = {"to": "sam@example.net", "subject": "Invoice"}
    card = approvals.create_approval(kind="tool_confirm", subject_type="tool", subject_id="risky-chat",
                                     title="Send email to sam@example.net", action_description="Send email",
                                     action_class="external_message", force_gate=True,
                                     payload={"tool": "send_email", "input": inp})
    assert approvals.claim_chat_confirmation(card["approval_id"], "send_email", inp) is False
    assert approvals.get_approval(card["approval_id"])["status"] == "pending"


def test_the_page_hears_why_and_nothing_is_stored(hello, pressed):
    card = _card("outward")
    hello["answer"] = {"result": "Canceled", "pin_fallback": True}
    rec, won = approvals.decide_with_outcome(card["approval_id"], "approve", decided_by=approvals.SCREEN_LABEL)
    assert won is False and "Windows Hello" in rec["unlock_refused"]
    assert "unlock_refused" not in approvals.get_approval(card["approval_id"])
