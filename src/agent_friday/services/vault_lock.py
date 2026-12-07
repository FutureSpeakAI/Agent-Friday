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

import logging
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
_log = logging.getLogger(__name__)

#: Every function that calls agent._get_vault_key is one of these (tests/unit/test_vault_relock.py walks them all).
#: Gated: the lock holds there (check_open before the read, key_if_open, or the Library shelf's unseal).
GATED_KEY_READERS = (
    "services/vault_lock.py:key_if_open",
    "services/agent.py:_vault_read_text",
    "services/wiki_engine.py:wiki_read_text",
    "services/library/shelf.py:_vault_key",        # its unseal checks the lock on every read (shelf.make_sealer)
    "services/knowledge_graph/wiki_graph.py:_vault_state",   # is_locked() first; a cache digest, never a use
)
#: Infrastructure: not the owner reading the vault, each with why.
INFRASTRUCTURE_KEY_USERS = {
    "routes/insights.py:get_vault_status": "asks only whether a key exists, for the vault's status card",
    "services/agent.py:_migrate_vault_plaintext": "start-up encryption of plain files: it writes, it reveals nothing",
    "services/agent.py:_vault_write_text": "seals a write; a write never reveals what the vault holds",
    "services/wiki_engine.py:wiki_write_text": "seals a wiki page as it is written",
    "services/knowledge_graph/store.py:_vault_key": "the knowledge graph's own encrypted store (named out of scope)",
    "services/vault_passphrase.py:_scan_sealed": "the start-up health scan of sealed files; it shows no content",
    # Not found by the walk: it keeps its own copy of the key (credential_store._VAULT_KEY) rather than calling
    # agent._get_vault_key. Named so the map of who holds the key is complete (#1215 critic).
    "services/credential_store.py:(its own key)": "the saved sign-ins and API keys Friday uses to call services "
                                                   "(credentials, named out of scope): infrastructure, not the owner "
                                                   "reading the vault",
}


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


def testing_flag_refusal(environ=None, modules=None, real_home=None) -> Optional[str]:
    """Why a running Friday must not start, or None. FRIDAY_TESTING=1 switches the vault's idle lock off (minutes())
    and makes much else inert. It belongs to the test suite, to scripts that only import Friday, and to a scratch
    server on a throwaway home (the app specs' webServer, tests/app/target.js); never to Friday on the owner's own
    home, which is where FRIDAY_HOME points when it is unset (#1215 critic). Read by server.py's __main__ first."""
    import os
    import sys
    from pathlib import Path
    env = os.environ if environ is None else environ
    mods = sys.modules if modules is None else modules
    if env.get("FRIDAY_TESTING") != "1" or "pytest" in mods:
        return None
    real = Path(real_home) if real_home is not None else Path.home() / ".friday"
    home = env.get("FRIDAY_HOME")
    try:
        on_real = (not home) or Path(home).resolve() == real.resolve()
    except Exception:
        on_real = True                      # a home that cannot be read is treated as the owner's own
    if on_real:
        return ("FRIDAY_TESTING=1 is set on your own Friday home: that flag is for the test suite only, and it "
                "switches off the vault's idle lock among other protections. Unset it and start Friday again.")
    return None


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
        _STATE.update({"last_used": _now(), "locked": False, "said": False, "card": None, "why": "idle"})


def _state() -> Dict[str, Any]:
    if not _STATE:
        _STATE.update({"last_used": _now(), "locked": False, "said": False, "card": None, "why": "idle"})
    return _STATE


def _plain(m: int) -> str:
    return "%d minute%s" % (m, "" if m == 1 else "s")


_OPEN_IT = ("To open it, approve the \"Open the vault\" card on your phone or tablet with its unlock (your PIN, or "
            "your fingerprint or face).")


def say_locked(m: Optional[int] = None, why: Optional[str] = None) -> str:
    """The plain sentence for a locked vault: why it is locked (the owner locked it, or it was not used for the idle
    minutes), and how to open it."""
    why = why if why is not None else str(_state().get("why") or "idle")
    if why == "owner":
        return "You locked the vault. " + _OPEN_IT
    m = minutes() if m is None else m
    return "The vault locked itself after %s without use. %s" % (_plain(m), _OPEN_IT)


def _say(title: str, body: str) -> None:
    try:
        import agent_friday.notifications_engine as ne
        ne.push(title=title, body=body, priority="medium", kind="warning", source="vault", emitter="VL1",
                dedupe_key="vault-relocked", target={"workspace": "settings", "tab": "privacy"})
    except Exception as e:
        _log.warning("vault re-locked: the notice could not be shown (%s)", type(e).__name__)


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
            description=(say_locked() + " A press on the PC, a spoken yes or a fingerprint-only key does not "
                         "open it."),
            force_gate=True, requested_by="vault_lock", payload={"vault_unlock": True})
    except Exception as e:
        _log.warning("vault re-locked: the Open the vault card could not be raised (%s)", type(e).__name__)


def _locked_now(st: Dict[str, Any]) -> bool:
    """Whether the vault is locked now. The minutes decide only when it locks next: a locked vault stays locked until
    its card is approved with a device unlock (or Friday restarts), whatever the setting is changed to."""
    m = minutes()
    if m == 0:
        return bool(st["locked"])
    if not st["locked"] and _now() - float(st["last_used"]) > m * 60:
        st["locked"] = True
        st["said"] = False
        st["why"] = "idle"
    return bool(st["locked"])


def _refused() -> bool:
    """True while locked (saying so once, with one card); otherwise the read counts as use."""
    first = False
    with _LOCK:
        st = _state()
        if not _locked_now(st):
            st["last_used"] = _now()
            return False
        first = not st["said"]
        st["said"] = True
        why = st.get("why") or "idle"
    if first:
        if why != "owner":          # the owner knows they locked it; a lock they did not make is said once
            _say("The vault locked itself", say_locked(why=why))
        _raise_card()
    return True


def check_open(what: str = "") -> None:
    """Before a privileged vault read: refuse while locked (saying so once, with one card); otherwise count as use."""
    if _refused():
        raise VaultLocked(say_locked())


def key_if_open(what: str = "") -> Optional[bytes]:
    """The vault key for a reader of the owner's data, or None while the vault is locked (each such reader already
    treats None as "the vault is unavailable"). Counts as use when open."""
    if _refused():
        return None
    from agent_friday.services import agent
    return agent._get_vault_key()


def is_locked() -> bool:
    with _LOCK:
        return _locked_now(_state())


def lock_now(by: str = "") -> None:
    """The owner locks the vault now (NS-26.6-1). Opening it again is the device-unlock card, as for an idle lock; no
    setting opens it. Recorded in the action ledger."""
    with _LOCK:
        st = _state()
        st.update({"locked": True, "said": False, "why": "owner"})
    try:
        from agent_friday.services import action_ledger
        action_ledger.try_append("vault_lock", {"event": "locked", "by": str(by)[:60]})
    except Exception:
        pass


def unlock(by: str = "") -> None:
    with _LOCK:
        st = _state()
        st.update({"locked": False, "said": False, "last_used": _now(), "why": "idle"})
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
        why = st.get("why") or "idle"
    m = minutes()
    return {"locked": locked, "minutes": m, "recommended": RECOMMENDED_MINUTES, "choices": list(CHOICES),
            "idle_s": idle, "why": why if locked else None, "say": say_locked(m, why) if locked else ""}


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
