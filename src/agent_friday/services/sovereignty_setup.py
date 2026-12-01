"""Complete your sovereignty setup: the newer first-run steps, offered to an install that predates them (NS-37.9-2).

An existing install never repeats first-run setup (NS-37.9-1), so it never met the steps added since. This module
lists them, each with its REAL state read from the module that owns it, never from a remembered answer:

  * encryption (NS-37.9-4): vault files still sealed with the passphrase key (privacy/vault_rekey.encrypted_files).
    Done when none are left.
  * connectors (NS-37.9-6): what is connected, from the setup checklist (services/setup_connections). A review step.
  * autonomy (NS-37.9-7): what Friday may do without asking. That is the goal defaults
    (goal_definition.DEFAULT_AUTONOMY) and any live goal that allows more than them. A review step.
  * backup (NS-37.9-8): the scheduled encrypted backup (services/backup_schedule). Done when it is on.
  * first goal (NS-37.9-9, the goal half): done when there is a goal.
  * recovery key (NS-37.9-3): says "not available yet". It waits on the recovery-key design and can be neither
    done nor skipped.

Principals (NS-37.9-5) are not a step: there is no principal model to set up yet (decision A11).

Marks. The owner may skip any step except the recovery key, and may mark only the two review steps (connectors,
autonomy) as done. A step whose state Friday can check is done only when the check says so, so a mark can never
claim it. A skipped step still waits in the checklist. Every mark needs the owner's press on Friday's own page on
this PC (routes/sovereignty_setup.py). The autonomy review only shows what runs without asking: changing it is done
in each goal, under that goal's own rules.

A fresh install, which met the newer first run, is not offered this flow. Held by tests/unit/test_sovereignty_setup.py.
"""
from __future__ import annotations

import json
import os
import threading
import time
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional

from agent_friday.core import FRIDAY_DIR

TO_DO, DONE, SKIPPED, NOT_AVAILABLE, UNKNOWN = "to_do", "done", "skipped", "not_available", "unknown"
REVIEW_STEPS = ("connectors", "autonomy")
STEP_ORDER = ("encryption", "recovery_key", "connectors", "autonomy", "backup", "first_goal")
TITLES = {
    "encryption": "Keep your private files encrypted without a passphrase in a file",
    "recovery_key": "Recovery key",
    "connectors": "Review what Friday is connected to",
    "autonomy": "Review what Friday may do without asking",
    "backup": "Turn on encrypted backups",
    "first_goal": "Set a first goal",
}
_LOCK = threading.Lock()


def _path() -> Path:
    return Path(FRIDAY_DIR) / "sovereignty_setup.json"


def _marks() -> Dict[str, Dict[str, Any]]:
    try:
        d = json.loads(_path().read_text(encoding="utf-8"))
        m = d.get("steps") if isinstance(d, dict) else None
        return {k: v for k, v in (m or {}).items() if k in STEP_ORDER and isinstance(v, dict)}
    except Exception:
        return {}


def _write_marks(marks: Dict[str, Dict[str, Any]]) -> None:
    p = _path()
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_suffix(".json.tmp")
    tmp.write_text(json.dumps({"steps": marks}, indent=2), encoding="utf-8")
    os.replace(tmp, p)


# ── real state, one reader per step (each injectable for tests) ─────────────────────────────

def _encryption() -> Dict[str, Any]:
    from agent_friday.privacy import vault_rekey
    n = len(vault_rekey.encrypted_files())
    if n == 0:
        return {"state": DONE, "detail": "No vault file depends on a passphrase."}
    files = "1 vault file is" if n == 1 else "%d vault files are" % n
    return {"state": TO_DO, "count": n,
            "detail": files + " still sealed with the passphrase. Moving them onto Friday's keystore keeps them "
                              "encrypted and lets the passphrase go."}


def _connectors() -> Dict[str, Any]:
    from agent_friday.services import setup_connections
    labels = setup_connections.connected_labels()
    return {"state": TO_DO, "connected": labels,
            "detail": ("Connected: " + ", ".join(labels) + ". Each card in the checklist below says what it can "
                       "reach and how to remove it.") if labels else "Nothing is connected."}


def _autonomy() -> Dict[str, Any]:
    from agent_friday.services import goal_definition as gd
    free = [c for c in gd.AUTONOMY_CATEGORIES if gd.DEFAULT_AUTONOMY.get(c) == "on_its_own"]
    looser: List[Dict[str, Any]] = []
    try:
        from agent_friday.services import goals
        for g in goals.list_goals():
            if g.get("status") not in goals.LIVE_STATUSES:
                continue
            extra = gd.loosens(gd.DEFAULT_AUTONOMY, g.get("autonomy") or {})
            if extra:
                looser.append({"goal": g.get("id"), "title": g.get("title") or "", "also": extra})
    except Exception:
        pass
    words = [gd.CATEGORY_WORDS.get(c, c) for c in free]
    detail = "Without asking, Friday may " + (", ".join(words) if words else "do nothing") + \
             ". Everything else asks you first, and some things never happen."
    if looser:
        detail += " %d goal%s allow%s more than that." % (len(looser), "" if len(looser) == 1 else "s",
                                                           "s" if len(looser) == 1 else "")
    return {"state": TO_DO, "on_its_own": free, "goals_allowing_more": looser, "detail": detail}


def _backup() -> Dict[str, Any]:
    from agent_friday.services import backup_schedule
    st = backup_schedule.public_state()
    if st.get("enabled"):
        return {"state": DONE, "detail": "Encrypted backups run %s." % (st.get("every") or "on a schedule")}
    return {"state": TO_DO, "detail": "No scheduled backup. If this PC fails, nothing is kept elsewhere."}


def _first_goal() -> Dict[str, Any]:
    from agent_friday.services import goals
    n = len(goals.list_goals())
    if n:
        return {"state": DONE, "detail": "%d goal%s set." % (n, "" if n == 1 else "s")}
    return {"state": TO_DO, "detail": "No goal yet. A goal says what you want done and how much Friday may do "
                                      "on her own for it."}


def _recovery_key() -> Dict[str, Any]:
    return {"state": NOT_AVAILABLE,
            "detail": "Not available yet. A recovery key needs a design that has not been made; until then, a "
                      "lost vault passphrase cannot be recovered, so keep it somewhere safe."}


READERS: Dict[str, Callable[[], Dict[str, Any]]] = {
    "encryption": _encryption, "recovery_key": _recovery_key, "connectors": _connectors,
    "autonomy": _autonomy, "backup": _backup, "first_goal": _first_goal,
}


def applies(fresh: Optional[bool] = None) -> bool:
    """Offered to an install that predates the newer first run, never to a fresh one."""
    if fresh is None:
        from agent_friday import core
        fresh = bool(getattr(core, "_FRESH_INSTALL", False))
    return not fresh


def steps(readers: Optional[Dict[str, Callable[[], Dict[str, Any]]]] = None) -> List[Dict[str, Any]]:
    readers = readers or READERS
    marks = _marks()
    out = []
    for sid in STEP_ORDER:
        try:
            real = dict(readers[sid]())
        except Exception as e:
            real = {"state": UNKNOWN, "detail": "Could not be checked (%s)." % type(e).__name__}
        mark = (marks.get(sid) or {}).get("mark")
        state = real.get("state", UNKNOWN)
        if state == TO_DO and sid in REVIEW_STEPS and mark == DONE:
            state = DONE
        elif state in (TO_DO, UNKNOWN) and mark == SKIPPED:
            state = SKIPPED
        out.append(dict(real, id=sid, title=TITLES[sid], state=state, mark=mark,
                        can_skip=sid != "recovery_key", can_mark_done=sid in REVIEW_STEPS))
    return out


def view(fresh: Optional[bool] = None, readers=None) -> Dict[str, Any]:
    if not applies(fresh):
        return {"applies": False, "steps": [], "waiting": 0}
    st = steps(readers)
    return {"applies": True, "steps": st,
            "waiting": sum(1 for s in st if s["state"] in (TO_DO, SKIPPED, UNKNOWN))}


class MarkError(ValueError):
    pass


def mark(step: str, what: str, *, by: str) -> Dict[str, Any]:
    """Record the owner's mark on one step: "done" (review steps only), "skipped", or "clear". The route has
    already checked the press on this PC; `by` says who for the record."""
    if step not in STEP_ORDER:
        raise MarkError("There is no step called %r." % step)
    if step == "recovery_key":
        raise MarkError("The recovery key is not available yet, so it cannot be marked.")
    if what == DONE and step not in REVIEW_STEPS:
        raise MarkError("Friday checks this step herself, so it is done when the check says so.")
    if what not in (DONE, SKIPPED, "clear"):
        raise MarkError("A mark is done, skipped or clear.")
    with _LOCK:
        marks = _marks()
        if what == "clear":
            marks.pop(step, None)
        else:
            marks[step] = {"mark": what, "at": time.time(), "by": str(by or "")[:40]}
        _write_marks(marks)
    return (marks.get(step) or {"mark": None})
