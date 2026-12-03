"""The factors Friday weighs when she ranks Home's cards, and the owner's weights for them (NS-4.3-3).

Stephen's yes (2026-12-02 20:00): a simple page showing the factors Friday weighs when ranking, with recommended
defaults labelled; the owner can adjust the weights; voice can explain or reset them; A2UI.

Home's cards (services/desktop_card_sources) carry a priority each source gives them today. Each card is also scored
0 or 1 on five factors; each factor has a weight, Off / Low / Normal / High (0-3), and a recommended weight. The
card's priority is today's priority plus (weight - recommended) * STEP for each factor it scores on, so at the
recommended weights the order is exactly today's, and a weight moves only the cards that score on it.

Where it shows: Settings → Appearance → "What Friday weighs on Home" (shell-owned controls, both UI files), the
desktop-only A2UI view "priorities" (services/a2ui_workspaces, read through a2ui_broker "priorities.factors"), and by
voice through set_setting with the path settings.home.priorities (no value explains; "recommended" puts them back,
on the usual setting card). A2UI never writes a setting (a2ui_profile V10), so the view only shows them.
Tests: tests/unit/test_priority_weights.py.
"""
from __future__ import annotations

from typing import Any, Dict, Optional

SETTING = "priority_weights"
STEP = 10
WORDS = ("Off", "Low", "Normal", "High")
#: (id, label, what it means). The order is the page's order.
FACTORS = (
    {"id": "needs_you", "label": "Needs you", "means": "Something failed, was interrupted or is waiting on you."},
    {"id": "time", "label": "Time", "means": "Due, starting or running within the next day."},
    {"id": "goals", "label": "Your goals", "means": "Tied to a goal you set."},
    {"id": "from_you", "label": "Who it is from",
     "means": "Something you asked Friday to track ranks above what she noticed on her own."},
    {"id": "recent", "label": "Recent", "means": "Changed in the last six hours."},
)
RECOMMENDED: Dict[str, int] = {"needs_you": 3, "time": 3, "goals": 2, "from_you": 2, "recent": 1}
NEEDS_YOU_STATES = frozenset({"failed", "stalled", "interrupted", "outcome_unknown", "needs_owner", "error", "waiting",
                              "missed", "at_risk"})
SOON_S = 86400
RECENT_S = 6 * 3600


def _settings() -> dict:
    try:
        from agent_friday.core import _load_settings
        return _load_settings() or {}
    except Exception:
        return {}


def weights() -> Dict[str, int]:
    """The owner's weights, factor by factor; a missing or unreadable one is the recommended weight."""
    saved = _settings().get("priority_weights")
    saved = saved if isinstance(saved, dict) else {}
    out = {}
    for f in FACTORS:
        v = saved.get(f["id"], RECOMMENDED[f["id"]])
        ok = isinstance(v, int) and not isinstance(v, bool) and 0 <= v < len(WORDS)
        out[f["id"]] = v if ok else RECOMMENDED[f["id"]]
    return out


def _num(v: Any) -> Optional[float]:
    return float(v) if isinstance(v, (int, float)) and not isinstance(v, bool) else None


def scores(kind: str, row: dict, *, prefix: str, now: float) -> Dict[str, int]:
    """Which factors a card scores on (0 or 1 each)."""
    when = [_num(row.get(k)) for k in ("starts_at", "next_run", "due_at")]
    soon = any(t is not None and now - 3600 <= t <= now + SOON_S for t in when)
    updated = _num(row.get("updated_at"))
    return {
        "needs_you": int(str(row.get("state") or "") in NEEDS_YOU_STATES),
        "time": int(soon),
        "goals": int(kind == "goal" or bool(row.get("goal_id"))),
        "from_you": int(prefix == "track"),
        "recent": int(updated is not None and now - updated <= RECENT_S),
    }


def adjusted(kind: str, row: dict, *, prefix: str, now: float) -> int:
    """Today's priority, moved by the owner's weights; unchanged at the recommended ones."""
    base = row.get("priority", 50)
    base = int(base) if isinstance(base, (int, float)) and not isinstance(base, bool) else 50
    w = weights()
    s = scores(kind, row, prefix=prefix, now=now)
    return base + sum((w[k] - RECOMMENDED[k]) * STEP * s[k] for k in RECOMMENDED)


def _word(k: str, v: int) -> str:
    rec = RECOMMENDED[k]
    return WORDS[v] + (" (recommended)" if v == rec else " (recommended %s)" % WORDS[rec])


def words(w: Optional[Dict[str, int]] = None) -> str:
    w = w or weights()
    return ", ".join("%s %s" % (f["label"], WORDS[w[f["id"]]]) for f in FACTORS)


def explain() -> str:
    """The factors in plain words, each with its weight and the recommended one."""
    w = weights()
    lines = ["%s: %s. %s" % (f["label"], _word(f["id"], w[f["id"]]), f["means"]) for f in FACTORS]
    same = w == RECOMMENDED
    return ("When I order Home's cards I weigh five things. " + " ".join(lines)
            + (" These are the recommended weights." if same else
               " You can change them in Settings, Appearance, or ask me to put them back to the recommended ones."))


def rows() -> list:
    """The view's rows (a2ui_broker "priorities.factors"): factor, its weight, the recommended weight, what it means."""
    w = weights()
    return [{"factor": f["label"], "weight": WORDS[w[f["id"]]], "recommended": WORDS[RECOMMENDED[f["id"]]],
             "means": f["means"]} for f in FACTORS]
