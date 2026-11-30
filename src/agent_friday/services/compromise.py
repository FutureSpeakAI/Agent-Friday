"""Suspicion is not a confirmed compromise (NS-26.25-2).

One incident state, read from signed receipts in the action ledger (stream ``compromise``):

* ``clear``: nothing points to a compromise, or the owner cleared a false alarm.
* ``suspected``: evidence points to one, an unacknowledged action-ledger break or a cLaws signature that no longer
  matches its pin on this PC. Suspicion only tells the owner, with the evidence. It revokes nothing, rotates nothing
  and stops nothing: both signals already hold outward actions on their own (action_gate), and a false alarm (a move
  to another PC, an update that changed the rules text) must cost the owner nothing to dismiss.
* ``confirmed``: only the owner's own press on Friday's page, on this PC, confirms. Confirming writes its receipt
  first, then takes back all action authority (services/authority.revoke_all) and sets safe mode for the next start
  (services/safe_mode). Restoring authority stays the owner's separate press on the Doctor page.

Clearing also needs the press. A suspicion the owner cleared is not raised again for the same evidence; new evidence
raises it again. Credential-sweep findings (expired or broken sign-ins) are health, not evidence of compromise, so
they do not raise suspicion.

Routes: routes/doctor.py (/api/security/compromise, /confirm, /clear). Tests: tests/unit/test_compromise_state.py,
tests/api/test_compromise_routes.py
"""
from __future__ import annotations

import hmac as _hmac
import json
from typing import List, Optional

STREAM = "compromise"
CLEAR, SUSPECTED, CONFIRMED = "clear", "suspected", "confirmed"
_PRESS = "owner:ui"


class CompromiseError(RuntimeError):
    pass


def _ledger_break() -> Optional[str]:
    try:
        from agent_friday.services import action_ledger
        return action_ledger.hold_reason() or None
    except Exception as e:
        return "the action ledger could not be checked (%s)" % type(e).__name__


def _claws_mismatch() -> Optional[str]:
    """Read-only: a pin that no longer matches. No pin yet is not a signal, and nothing is pinned here."""
    try:
        from agent_friday.governance import action_gate as ag
        pin = ag._gov_dir() / "claws.pin.json"
        if not pin.exists():
            return None
        want = str(json.loads(pin.read_text(encoding="utf-8")).get("claws_hmac") or "")
        if want and _hmac.compare_digest(want, ag.claws_hmac()):
            return None
        return "Friday's rules signature does not match the one pinned on this PC"
    except Exception as e:
        return "Friday's rules signature could not be checked (%s)" % type(e).__name__


def _evidence() -> List[str]:
    return sorted(e for e in (_ledger_break(), _claws_mismatch()) if e)


def _newest() -> Optional[dict]:
    from agent_friday.services import action_ledger
    rows = action_ledger.entries([STREAM], newest_first=True, verified=True, limit=1)
    return (rows[0].get("rec") or {}) if rows else None


def _record(event: str, evidence: List[str], by: str) -> dict:
    from agent_friday.services import action_ledger
    try:
        return action_ledger.append(STREAM, {"event": event, "evidence": list(evidence), "by": str(by)[:40]},
                                    durable=True)
    except Exception as e:
        raise CompromiseError("The record of this could not be written (%s); nothing was changed."
                              % type(e).__name__)


def _summary(state: str, evidence: List[str]) -> str:
    if state == SUSPECTED:
        return ("Friday suspects something is wrong: " + "; ".join(evidence) + ". Nothing has been revoked. "
                "If you think this PC or Friday's data was tampered with, confirm it here. If you know why "
                "(a move to another PC, an update), clear it.")
    if state == CONFIRMED:
        return ("You confirmed that Friday is compromised. All action authority was taken back and Friday "
                "starts in safe mode next time. Restore authority on this page when it is safe.")
    return "No sign of a compromise."


def status() -> dict:
    rec = _newest() or {}
    event = rec.get("event")
    state = {"suspected": SUSPECTED, "confirmed": CONFIRMED}.get(event, CLEAR)
    evidence = list(rec.get("evidence") or []) if state != CLEAR else []
    return {"state": state, "evidence": evidence, "summary": _summary(state, evidence)}


def check() -> dict:
    """Look at the evidence now. Raises suspicion on new evidence; never revokes anything."""
    evidence = _evidence()
    rec = _newest() or {}
    if evidence and rec.get("event") != CONFIRMED and list(rec.get("evidence") or []) != evidence:
        _record(SUSPECTED, evidence, "friday:check")
    return status()


def confirm(by: str) -> dict:
    """The owner's press only. Receipt first, then authority is taken back and safe mode is set for next start."""
    if by != _PRESS:
        raise CompromiseError("Only your own press on Friday's page, on this PC, can confirm a compromise.")
    _record(CONFIRMED, status().get("evidence") or _evidence(), by)
    from agent_friday.services import authority, safe_mode
    out = {"authority": authority.revoke_all(by)}
    safe_mode.set_next_start(True, reason="compromise_confirmed")
    out.update(status())
    return out


def clear(by: str) -> dict:
    """The owner's press only. Records the evidence that was cleared, so it is not raised again."""
    if by != _PRESS:
        raise CompromiseError("Only your own press on Friday's page, on this PC, can clear this.")
    _record("cleared", _evidence(), by)
    return status()
