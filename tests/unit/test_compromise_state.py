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


def test_a_cleared_false_alarm_does_not_hide_a_later_one(home, monkeypatch):
    # An update changes the rules (false alarm, cleared), the owner re-pins, and later the rules change again.
    from agent_friday.services import compromise
    ev = {"v": "the rules signature does not match"}
    monkeypatch.setattr(compromise, "_claws_mismatch", lambda: ev["v"])
    assert compromise.check()["state"] == "suspected"
    compromise.clear(by="owner:ui")
    ev["v"] = None                                  # re-pinned: nothing to see
    assert compromise.check()["state"] == "clear"
    ev["v"] = "the rules signature does not match"  # the same words again, later
    assert compromise.check()["state"] == "suspected"


def test_the_rules_evidence_names_both_signatures(home, monkeypatch, tmp_path):
    import json
    from agent_friday.governance import action_gate as ag
    from agent_friday.services import compromise
    monkeypatch.undo()
    monkeypatch.setenv("FRIDAY_HOME", str(home))
    monkeypatch.setattr(ag, "_gov_dir", lambda: tmp_path)
    (tmp_path / "claws.pin.json").write_text(json.dumps({"claws_hmac": "a1b2c3d4e5f6" + "0" * 52}), encoding="utf-8")
    monkeypatch.setattr(ag, "claws_hmac", lambda *a, **k: "f6e5d4c3b2a1" + "9" * 52)
    ev = compromise._claws_mismatch()
    assert "a1b2c3d4e5f6" in ev and "f6e5d4c3b2a1" in ev


def test_confirming_sets_safe_mode_even_when_taking_back_authority_fails(home, monkeypatch):
    from agent_friday.services import authority, compromise, safe_mode
    monkeypatch.setattr(compromise, "_ledger_break", lambda: "a break")
    compromise.check()

    def boom(by):
        raise authority.AuthorityError("could not write")
    monkeypatch.setattr(authority, "revoke_all", boom)
    out = compromise.confirm(by="owner:ui")
    assert safe_mode.marker_reason() == "compromise_confirmed"
    assert out["state"] == "confirmed" and "could not write" in out.get("authority_error", "")


# -- a suspicion the owner never answered stays open (follow-up to #1193, MOBILE-PARITY round 2) ------------------

def test_a_suspicion_the_owner_never_cleared_stays_open_when_its_evidence_goes(home, monkeypatch):
    # Tamper, then put it back: the change could have been used in between, so the owner still decides.
    from agent_friday.services import compromise
    ev = {"v": "Friday's rules signature does not match the one pinned on this PC (pinned aaa, now bbb)"}
    monkeypatch.setattr(compromise, "_claws_mismatch", lambda: ev["v"])
    assert compromise.check()["state"] == "suspected"
    ev["v"] = None
    st = compromise.check()
    assert st["state"] == "suspected"
    assert any("pinned aaa" in e for e in st["evidence"]), "the evidence it was raised on is still shown"
    assert st["evidence_now"] == []
    assert "no longer seen" in st["summary"] and "until you clear or confirm it" in st["summary"]
    assert "resolved" not in _events()
    # the owner's clear closes it; the evidence is already gone, so there is nothing left for a resolved to end
    compromise.clear(by="owner:ui")
    assert compromise.check()["state"] == "clear"
    assert _events()[-1] == "cleared" and "resolved" not in _events()
    # and the same evidence coming back later is raised again
    ev["v"] = "Friday's rules signature does not match the one pinned on this PC (pinned aaa, now bbb)"
    assert compromise.check()["state"] == "suspected"


def test_new_evidence_during_a_suspicion_keeps_the_earlier_evidence(home, monkeypatch):
    from agent_friday.services import compromise
    ev = {"b": "the action ledger has a gap at entry 41", "c": None}
    monkeypatch.setattr(compromise, "_ledger_break", lambda: ev["b"])
    monkeypatch.setattr(compromise, "_claws_mismatch", lambda: ev["c"])
    compromise.check()
    ev["b"], ev["c"] = None, "the rules signature does not match"
    st = compromise.check()
    assert st["state"] == "suspected"
    assert any("gap at entry 41" in e for e in st["evidence"]) and any("signature" in e for e in st["evidence"])
    # nothing new: not recorded again
    n = len(_events())
    compromise.check()
    assert len(_events()) == n


def test_a_live_suspicion_says_its_evidence_is_still_there(home, monkeypatch):
    from agent_friday.services import compromise
    monkeypatch.setattr(compromise, "_ledger_break", lambda: "a break")
    st = compromise.check()
    assert st["evidence_now"] == ["a break"] and "no longer seen" not in st["summary"]
