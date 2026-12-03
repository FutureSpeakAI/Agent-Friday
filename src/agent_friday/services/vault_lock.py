"""The vault re-locks when it is not used; re-opening it takes a device unlock (NS-26.6-3).

Stephen's yes (2026-12-02 20:00): the vault re-locks after 15 idle minutes, the recommended default the owner can
change (Settings → Privacy & Data → Vault, ``vault_relock_minutes``; 0 means it never re-locks); re-opening it takes a
device unlock, a PIN or a biometric through the existing approval path and never a fingerprint-only key; Friday says
plainly when the vault has re-locked.

* A privileged vault read is a read of the owner's encrypted files: ``agent._vault_read_text`` (finance and health
  files, a keystore- or passphrase-sealed blob) and an encrypted wiki page (``wiki_engine.wiki_read_text``). Each
  calls ``check_open``, which refuses while the vault is locked and otherwise counts as use.
* The vault is open from start-up (the owner started Friday) and locks once the idle minutes pass with no read. The
  first refused read says so once, as a notice, and raises one ``vault_unlock`` card; a refused read raises
  ``VaultLocked`` in plain words.
* Only an approval from a paired phone or tablet whose approval key asks for the device's own unlock on every use
  (``device_pairing.DEVICE_UNLOCK``: a biometric if one is set up, else its PIN) approves that card
  (approvals.decide, ``unlock_refusal``). A fingerprint-only key, a press on the PC, a spoken or typed yes and a
  text message do not. Declining is open to every channel. The card's Yes opens the vault (decision hook).

What is not covered here: the credential store, the keystore's own root key and the knowledge graph's encrypted
store are infrastructure reads, not the owner reading the vault; they are not gated by this lock.
Tests: tests/unit/test_vault_relock.py.
"""
from __future__ import annotations

import threading
import time
from typing import Any, Dict, Optional

from agent_friday.user_errors import UserFacingError

KIND = "vault_unlock"
DEFAULT_MINUTES = 15
RECOMMENDED_MINUTES = 15
CHOICES = (0, 5, 15, 30, 60, 240)
SETTING = "vault_relock_minutes"

_LOCK = threading.Lock()
_STATE: Dict[str, Any] = {}


class VaultLocked(UserFacingError, RuntimeError):
    """A read of the vault while it is locked."""


def _now() -> float:
    return time.time()


def _settings() -> dict:
    try:
        from agent_friday.core import _load_settings
        return _load_settings() or {}
    except Exception:
        return {}


def minutes() -> int:
    """The idle minutes after which the vault locks; 0 means never. An unreadable value is the recommended one.
    Under the test suite (FRIDAY_TESTING=1) the clock never locks it unless a test asks (FRIDAY_VAULT_RELOCK_TESTS=1):
    one long gate process must not refuse a vault read because another test read the vault an hour earlier."""
    import os
    if os.environ.get("FRIDAY_TESTING") == "1" and os.environ.get("FRIDAY_VAULT_RELOCK_TESTS") != "1":
        return 0
    try:
        v = int(_settings().get("vault_relock_minutes", DEFAULT_MINUTES))
    except (TypeError, ValueError):
        return DEFAULT_MINUTES
    return v if 0 <= v <= 1440 else DEFAULT_MINUTES


def _reset_for_tests() -> None:
    with _LOCK:
        _STATE.clear()
        _STATE.update({"last_used": _now(), "locked": False, "said": False, "card": None})


def _state() -> Dict[str, Any]:
    if not _STATE:
        _STATE.update({"last_used": _now(), "locked": False, "said": False, "card": None})
    return _STATE


def _plain(m: int) -> str:
    return "%d minute%s" % (m, "" if m == 1 else "s")


def say_locked(m: Optional[int] = None) -> str:
    m = minutes() if m is None else m
    return ("The vault locked itself after %s without use. To open it, approve the \"Open the vault\" card on your "
            "phone or tablet with its unlock (your PIN, or your fingerprint or face)." % _plain(m))


def _say(title: str, body: str) -> None:
    try:
        import agent_friday.notifications_engine as ne
        ne.push(title=title, body=body, priority="medium", kind="info", source="vault", emitter="NS-26.6-3",
                dedupe_key="vault-relocked", target={"workspace": "settings", "tab": "privacy"})
    except Exception:
        pass


def _raise_card() -> None:
    """One pending "Open the vault" card while the vault is locked."""
    try:
        from agent_friday.services import approvals
        for c in approvals.list_approvals(kind=KIND):
            if c.get("status") == "pending":
                return
        approvals.create_approval(
            kind=KIND, subject_type="vault", subject_id="vault:%d" % int(_now()),
            title="Open the vault",
            action_description="Open the vault so Friday can read your private files again",
            description=("The vault locked itself after %s without use. Approve this on your phone or tablet with its "
                         "unlock to open it. A press on the PC, a spoken yes or a fingerprint-only key does not open it."
                         % _plain(minutes())),
            force_gate=True, requested_by="vault_lock", payload={"vault_unlock": True})
    except Exception:
        pass


def _locked_now(st: Dict[str, Any]) -> bool:
    m = minutes()
    if m == 0:
        st["locked"] = False
        return False
    if not st["locked"] and _now() - float(st["last_used"]) > m * 60:
        st["locked"] = True
        st["said"] = False
    return bool(st["locked"])


def check_open(what: str = "") -> None:
    """Before a privileged vault read: refuse while locked (saying so once, with one card); otherwise count as use."""
    first = False
    with _LOCK:
        st = _state()
        if _locked_now(st):
            first = not st["said"]
            st["said"] = True
        else:
            st["last_used"] = _now()
            return
    if first:
        _say("The vault locked itself", say_locked())
        _raise_card()
    raise VaultLocked(say_locked())


def is_locked() -> bool:
    with _LOCK:
        return _locked_now(_state())


def unlock(by: str = "") -> None:
    with _LOCK:
        st = _state()
        st.update({"locked": False, "said": False, "last_used": _now()})
    try:
        from agent_friday.services import action_ledger
        action_ledger.try_append("vault_lock", {"event": "opened", "by": str(by)[:60]})
    except Exception:
        pass


def status() -> Dict[str, Any]:
    with _LOCK:
        st = _state()
        locked = _locked_now(st)
        idle = max(0, int(_now() - float(st["last_used"])))
    m = minutes()
    return {"locked": locked, "minutes": m, "recommended": RECOMMENDED_MINUTES, "choices": list(CHOICES),
            "idle_s": idle, "say": say_locked(m) if locked else ""}


# ── who may open it ─────────────────────────────────────────────────────────

def unlock_refusal(rec: Dict[str, Any], decided_by: str) -> str:
    """'' when this decision may approve an "Open the vault" card; otherwise why not, in words."""
    if rec.get("kind") != KIND:
        return ""
    from agent_friday.services import approvals, device_pairing
    if not str(decided_by).startswith(approvals.DEVICE_LABEL):
        return ("The vault opens only with your phone's or tablet's own unlock: approve this card there. A press "
                "on the PC or a spoken or typed yes does not open it.")
    dev = device_pairing.get_device(str(decided_by)[len(approvals.DEVICE_LABEL):])
    key = device_pairing.approval_key(dev)
    if key is None or key.biometric or key.unlock != device_pairing.DEVICE_UNLOCK:
        return ("This device's approval key is fingerprint-only or does not ask for its unlock every time. The vault "
                "opens only with a key that asks for the device's own unlock (your PIN, or your fingerprint or face).")
    return ""


def _on_decision(record: Dict[str, Any]) -> None:
    if (record.get("status") or "").lower() == "approved" and record.get("kind") == KIND:
        unlock(by=str(record.get("decided_by") or ""))


def _register() -> None:
    try:
        from agent_friday.services import approvals
        approvals.register_decision_hook(KIND, _on_decision)
    except Exception:
        pass


_register()
