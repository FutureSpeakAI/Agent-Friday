"""Suspicion is not a confirmed compromise (NS-26.25-2).

Friday keeps one incident state, read from signed receipts in the action ledger: clear, suspected or confirmed.
Suspicion is raised by evidence (an unacknowledged ledger break, a cLaws mismatch) and only tells the owner: it
revokes nothing. Only the owner's own press on Friday's page confirms, and confirming takes back all action authority
and sets safe mode for the next start. Clearing a false alarm also needs the press. Every change is a receipt.
"""
from __future__ import annotations

import pytest

from agent_friday.services import action_ledger as L


@pytest.fixture
def home(tmp_path, monkeypatch):
    h = tmp_path / ".friday"
    h.mkdir()
    monkeypatch.setenv("FRIDAY_HOME", str(h))
    from agent_friday.services import approvals, authority, compromise
    monkeypatch.setattr(approvals, "APPROVALS_FILE", tmp_path / "approvals.json")
    monkeypatch.setattr(approvals, "FRIDAY_DIR", tmp_path)
    monkeypatch.setattr(approvals, "_notify_pending", lambda rec: None)
    authority._SEEN.clear()
    monkeypatch.setattr(compromise, "_ledger_break", lambda: None)
    monkeypatch.setattr(compromise, "_claws_mismatch", lambda: None)
    return h


def _events():
    return [e["rec"]["event"] for e in L.entries(["compromise"], newest_first=False)]


def test_a_clean_machine_is_clear_and_records_nothing(home):
    from agent_friday.services import compromise
    assert compromise.check()["state"] == "clear"
    assert _events() == []


def test_a_ledger_break_raises_suspicion_not_confirmation(home, monkeypatch):
    from agent_friday.services import compromise
    monkeypatch.setattr(compromise, "_ledger_break", lambda: "the action ledger has a gap at entry 41")
    st = compromise.check()
    assert st["state"] == "suspected"
    assert any("gap at entry 41" in s for s in st["evidence"])
    assert _events() == ["suspected"]


def test_a_claws_mismatch_raises_suspicion(home, monkeypatch):
    from agent_friday.services import compromise
    monkeypatch.setattr(compromise, "_claws_mismatch", lambda: "the rules signature does not match the pin")
    assert compromise.check()["state"] == "suspected"


def test_suspicion_revokes_nothing(home, monkeypatch):
    from agent_friday.services import authority, compromise, safe_mode
    monkeypatch.setattr(compromise, "_ledger_break", lambda: "a break")
    compromise.check()
    assert authority.revoked() is None
    assert safe_mode.marker_reason() is None and not safe_mode.marker_path().exists()


def test_the_same_suspicion_is_recorded_once(home, monkeypatch):
    from agent_friday.services import compromise
    monkeypatch.setattr(compromise, "_ledger_break", lambda: "a break")
    compromise.check()
    compromise.check()
    assert _events() == ["suspected"]


@pytest.mark.parametrize("who", ["friday:tool", "owner:voice", "owner:phone", "owner", ""])
def test_only_the_owners_press_confirms(home, monkeypatch, who):
    from agent_friday.services import authority, compromise
    monkeypatch.setattr(compromise, "_ledger_break", lambda: "a break")
    compromise.check()
    with pytest.raises(compromise.CompromiseError):
        compromise.confirm(by=who)
    assert compromise.status()["state"] == "suspected" and authority.revoked() is None


def test_confirming_takes_back_authority_and_sets_safe_mode_next_start(home, monkeypatch):
    from agent_friday.services import authority, compromise, safe_mode
    monkeypatch.setattr(compromise, "_ledger_break", lambda: "a break")
    compromise.check()
    compromise.confirm(by="owner:ui")
    assert compromise.status()["state"] == "confirmed"
    assert authority.revoked()
    assert safe_mode.marker_reason() == "compromise_confirmed"


def test_clearing_a_false_alarm_needs_the_press_and_is_receipted(home, monkeypatch):
    from agent_friday.services import compromise
    monkeypatch.setattr(compromise, "_ledger_break", lambda: "a break")
    compromise.check()
    with pytest.raises(compromise.CompromiseError):
        compromise.clear(by="friday:tool")
    compromise.clear(by="owner:ui")
    assert compromise.status()["state"] == "clear"
    assert _events() == ["suspected", "cleared"]


def test_a_cleared_suspicion_is_not_raised_again_for_the_same_evidence(home, monkeypatch):
    from agent_friday.services import compromise
    monkeypatch.setattr(compromise, "_ledger_break", lambda: "a break")
    compromise.check()
    compromise.clear(by="owner:ui")
    assert compromise.check()["state"] == "clear"
    monkeypatch.setattr(compromise, "_ledger_break", lambda: "a different break")
    assert compromise.check()["state"] == "suspected"


def test_the_wording_never_calls_a_suspicion_a_compromise(home, monkeypatch):
    from agent_friday.services import compromise
    monkeypatch.setattr(compromise, "_ledger_break", lambda: "a break")
    st = compromise.check()
    assert "compromised" not in st["summary"].lower() and "nothing has been revoked" in st["summary"].lower()
    compromise.confirm(by="owner:ui")
    assert "compromised" in compromise.status()["summary"].lower()
