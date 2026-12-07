"""Hard spending cap — the stop that actually stops.

The maintainer's ruling: "spending cap alerts. we do want a stopping
cap available to the user though." Two caps, not one:

  * the ALERT cap (`cost_budget.daily/monthly`) is the default and is
    unchanged -- crossing 80% warns, 100% alerts, and work continues. It is
    the cap that let a $1,189 month happen against a $50 limit, and that is
    by design: it never blocks.
  * the HARD STOP (`cost_budget.hard_stop_daily/monthly`; the daily one on
    by default since A17, below) pauses CLOUD spend when reached. Local models keep working -- the cap is
    about money leaving the machine, and Ollama costs nothing.

The DAILY hard stop ships ON at a modest figure (north-star A17, the owner's
ruling of 2026-10-21; services/spending_caps.DAILY_CAP_DEFAULT_USD): the
person can change it at setup and in Settings > Spending, or switch it off.
Installs from before A17 keep what they had. What the person reads calls it
their spending cap, in plain words, and work that reaches it PAUSES with a
card (what paused, spent against the cap, how to go on, one press to the
cap); "hard stop" is the code's name only.

WHERE IT STOPS. check() sits at the choke points every paid call already
passes through: model_router._seal_or_block (every text/tool cloud call),
creative_engine.generate_image/generate_video (Gemini/Veo/Higgsfield/kie),
the Gemini Live session open (routes/voice.py), and firecrawl._post. The
trip is DETECTED in cost_meter.record(), the moment a recorded call pushes
the rolling spend over the limit -- so the notification lands at crossing,
not at the next attempt.

WHAT "STOP" MEANS AT THE BOUNDARY (decided here, not deferred):
  1. A request already in flight finishes. It has been sent and will be
     billed either way; discarding its answer would waste what was spent.
     Its cost is recorded, and that record is what trips the cap.
  2. A multi-step task / agentic loop halts at its NEXT cloud call. The
     tool loop's existing failure path marks the task failed with a
     "[Paused by your spending cap]" result (agent.SPEND_CAP_PAUSE_MARK), the task log keeps every step
     that ran, files already written stay written, and the halt ledger
     names the task so it can be re-run once the cap is raised. Nothing is
     rolled back and nothing is retried against the cap.
  3. A scheduled job that trips the cap at 3am fails fast at the guard on
     that run and every later run until the cap is lifted -- each attempt
     costs nothing, so the scheduler cannot hammer money out. It gets its
     own notification (deduped per schedule per period) so the halt is
     visible in the morning, not buried under the first one.
  4. A live voice session already open is not cut mid-sentence; the NEXT
     session refuses to open.
  5. Local providers are never touched. If a local model can do the job,
     Friday keeps working on it.

A CAP FOR EACH PROVIDER (NS-12.9-4). Besides the global caps, a provider may have a daily cap of its own
(services/spending_caps.provider_daily_caps; none by default). check() compares today's spend for the provider's
FAMILY (every name it is recorded under: gemini and google-gemini are Google) with that cap, after the global
check, and the card names the provider. A provider with no cap of its own is never stopped by this; local
providers are never stopped at all. Creative work names no one provider at its entry (creative-cloud), so each
backend is checked when it is chosen (creative_engine._spend_cap_halt with its provider).

NEVER SILENT. Every halt writes a row to ~/.friday/spend_halts.jsonl (what
stopped, why, spend vs limit, attribution) and pushes a HIGH-priority
notification saying exactly that plus what to do: raise the cap, switch the
hard stop off, or use a local model. The trip itself is one notification
per period; each distinct halted thing gets one more.
"""
from __future__ import annotations

import json
import logging
import re
import threading
import time
from datetime import datetime
from typing import Any, Dict, Optional

from agent_friday.core import FRIDAY_DIR
from agent_friday.user_errors import UserFacingError

_log = logging.getLogger("friday.spend_guard")

HALT_LOG = FRIDAY_DIR / "spend_halts.jsonl"
_LOCK = threading.Lock()
_ID_WORD = re.compile(r"^[A-Za-z0-9_.:-]{1,80}$")   # a schedule or task id, nothing longer
_NOTIFIED: Dict[str, str] = {}      # dedupe key -> stamp

PERIODS = ("daily", "monthly")


class SpendCapReached(UserFacingError, RuntimeError):
    """Raised at a cloud choke point when the hard stop has tripped.

    A RuntimeError on purpose: model_router's callers already convert a
    raising gate into a blocked send, so this rides the same rail. Its message
    is written for the user, so routes show it as is (UserFacingError).
    """

    def __init__(self, period: str, spend: float, limit: float, what: str, provider_label: str = ""):
        self.period, self.spend, self.limit, self.what = period, spend, limit, what
        self.provider_label = provider_label
        super().__init__(
            f"Paused by your spending cap: ${spend:.2f} of your ${limit:.2f} "
            f"{_per(period)} cap{_for(provider_label)} is spent, so {what} was not sent to the cloud. "
            f"Nothing done so far is lost. {_resume_hint(period)}"
        )


def _per(period: str) -> str:
    return "a day" if period == "daily" else "a month"


def _for(provider_label: str) -> str:
    return f" for {provider_label}" if provider_label else ""


#: The one press every spending-cap card carries: to the cap itself.
CAP_ACTIONS = [{"label": "Change my spending cap", "workspace": "settings", "tab": "costs"}]


# ── configuration ────────────────────────────────────────────────────────────

def get_hard_stop() -> Dict[str, Any]:
    from agent_friday.services import cost_meter as _cm
    b = _cm.get_budget()
    return {p: float(b.get(f"hard_stop_{p}") or 0) for p in PERIODS} | {
        f"{p}_enabled": bool(b.get(f"hard_stop_{p}_enabled")) for p in PERIODS}


def enabled() -> bool:
    hs = get_hard_stop()
    return any(hs[f"{p}_enabled"] and hs[p] > 0 for p in PERIODS)


# ── evaluation ───────────────────────────────────────────────────────────────

def tripped() -> Optional[Dict[str, Any]]:
    """{period, spend, limit} for the first tripped period, else None.

    Reads REAL recorded spend (cost_meter's rolling totals, buffered rows
    flushed) -- never a cached flag that could say 'stopped' while money
    keeps moving, or 'fine' after it has already gone.
    """
    hs = get_hard_stop()
    if not any(hs[f"{p}_enabled"] and hs[p] > 0 for p in PERIODS):
        return None
    from agent_friday.services import cost_meter as _cm
    today, month = _cm._rolling_spend()
    spend = {"daily": today, "monthly": month}
    for p in PERIODS:
        if hs[f"{p}_enabled"] and hs[p] > 0 and spend[p] >= hs[p]:
            return {"period": p, "spend": round(spend[p], 4), "limit": hs[p]}
    return None


# ── a daily cap for each provider (NS-12.9-4) ────────────────────────────────

def _provider_caps() -> Dict[str, float]:
    from agent_friday.services import cost_meter as _cm
    from agent_friday.services import spending_caps as _sc
    return _sc.provider_daily_caps(_cm._load_settings() or {})


def family_spend_today(family: str, by_provider: Optional[Dict[str, float]] = None) -> float:
    """What a provider family has spent today: every name the cost meter recorded it under."""
    from agent_friday.services import cost_meter as _cm
    from agent_friday.services import spending_caps as _sc
    rows = _cm.spend_today_by_provider() if by_provider is None else by_provider
    return round(sum(usd for name, usd in rows.items() if _sc.provider_family(name) == family), 4)


def provider_tripped(provider: str) -> Optional[Dict[str, Any]]:
    """{period, spend, limit, family, label} when the provider's own daily cap is spent, else None. A provider
    with no cap of its own (the default) is never stopped here; the global caps above still hold. "Today" is since
    local midnight, as for the global daily cap, so a provider stopped yesterday runs again today
    (test_a_provider_cap_counts_only_today). Like the global caps it is checked before a call: a call that is
    allowed, or already in flight, can end the day a little over the cap; the next call is refused.
    tests/unit/test_spend_guard.py: test_a_provider_over_its_own_cap_is_refused_while_others_run."""
    from agent_friday.services import seat_policy
    from agent_friday.services import spending_caps as _sc
    if seat_policy.is_local_provider_name(provider):
        return None                      # models on this computer are never capped, whatever a cap names
    family = _sc.provider_family(provider)
    cap = _provider_caps().get(family) if family else None
    if not cap:
        return None
    spent = family_spend_today(family)
    if spent < cap:
        return None
    return {"period": "daily", "spend": spent, "limit": cap, "family": family, "label": _sc.family_label(family)}


def provider_caps_status() -> list:
    """Every provider cap with today's spend, for the Governance view and the voice row: most spent first."""
    from agent_friday.services import cost_meter as _cm
    from agent_friday.services import spending_caps as _sc
    caps = _provider_caps()
    if not caps:
        return []
    by_provider = _cm.spend_today_by_provider()
    rows = []
    for family, cap in caps.items():
        spent = family_spend_today(family, by_provider)
        rows.append({"family": family, "label": _sc.family_label(family), "cap": cap, "spent_today": spent,
                     "tripped": spent >= cap})
    return sorted(rows, key=lambda r: (-r["spent_today"], r["label"]))


def _is_cloud(provider: str, model: str = "") -> bool:
    try:
        from agent_friday.services.egress_gate import _is_cloud
        return bool(_is_cloud(provider or "", model or ""))
    except Exception:
        return True   # uncertain = paid, same default as the egress gate


def _attribution() -> Dict[str, Any]:
    try:
        from agent_friday.services import cost_meter as _cm
        return {k: v for k, v in _cm._local_attr().items() if v}
    except Exception:
        return {}


def _describe(what: Optional[str], provider: str, attr: Dict[str, Any]) -> str:
    bits = [what or f"a {provider} call"]
    if attr.get("schedule_id"):
        bits.append(f"scheduled job '{attr['schedule_id']}'")
    if attr.get("workspace"):
        bits.append(f"workspace '{attr['workspace']}'")
    if attr.get("task_id"):
        bits.append(f"task {attr['task_id']}")
    return " · ".join(bits)


def check(provider: str, *, what: Optional[str] = None, model: str = "") -> None:
    """Refuse a cloud call when the hard stop has tripped. Never raises for
    local providers, never raises when the hard stop is off, and never
    raises for any reason other than the cap (a guard that fails must not
    become a guard that halts everything -- the alert cap is the fallback,
    and the failure is logged loudly)."""
    try:
        if not _is_cloud(provider, model):
            return
        t = tripped() or provider_tripped(provider)
    except SpendCapReached:
        raise
    except Exception as e:
        _log.error("spend guard could not evaluate the hard stop (%s) -- "
                   "call allowed, alert cap still active", e)
        return
    if not t:
        return
    attr = _attribution()
    desc = _describe(what, provider, attr)
    _record_halt(t, provider, desc, attr)
    raise SpendCapReached(t["period"], t["spend"], t["limit"], desc, provider_label=t.get("label", ""))


# ── the loud part ────────────────────────────────────────────────────────────

def _stamp(period: str) -> str:
    return datetime.now().strftime("%Y-%m-%d" if period == "daily" else "%Y-%m")


def _push(title: str, body: str, dedupe_key: str, priority: str = "high") -> None:
    with _LOCK:
        if _NOTIFIED.get(dedupe_key):
            return
        _NOTIFIED[dedupe_key] = dedupe_key
    try:
        import agent_friday.notifications_engine as _ne
        _ne.push(title=title, body=body, priority=priority, source="spend-guard",
                 kind="spend_halt", dedupe_key=dedupe_key,
                 actions=list(CAP_ACTIONS),
                 target={"workspace": "settings", "tab": "costs"})
    except Exception as e:
        _log.warning("spend halt notification failed: %s", e)


def _resume_hint(period: str = "daily") -> str:
    when = "tomorrow" if period == "daily" else "next month"
    return (f"Paid cloud work can go again {when}, or now if you raise the cap in "
            f"Settings > Spending. Models on this computer keep working.")


def notify_if_tripped() -> Optional[Dict[str, Any]]:
    """Called from cost_meter.record() after every recorded call: the moment
    a call pushes spend over the hard stop, say so -- once per period."""
    try:
        t = tripped()
    except Exception:
        return None
    if not t:
        return None
    p = t["period"]
    _push(
        "Spending cap reached: paid cloud work is paused",
        f"${t['spend']:.2f} of your ${t['limit']:.2f} {_per(p)} spending cap is spent. "
        f"Anything already in flight finishes; nothing more is sent to paid cloud "
        f"services this {'day' if p == 'daily' else 'month'}. {_resume_hint(p)}",
        dedupe_key=f"spend_halt:trip:{p}:{_stamp(p)}",
    )
    return t


def _record_halt(t: Dict[str, Any], provider: str, desc: str, attr: Dict[str, Any]) -> None:
    row = {"ts": time.time(), "period": t["period"], "spend": t["spend"],
           "limit": t["limit"], "provider": provider, "what": desc, **attr}
    if t.get("family"):
        row["provider_family"] = t["family"]
    try:
        HALT_LOG.parent.mkdir(parents=True, exist_ok=True)
        with _LOCK:
            with HALT_LOG.open("a", encoding="utf-8") as fh:
                fh.write(json.dumps(row, ensure_ascii=False) + "\n")
    except Exception as e:
        _log.warning("could not write spend halt ledger: %s", e)
    # the one record of what Friday did (services/action_ledger): numbers and
    # ids only, never what was paused
    try:
        from agent_friday.services import action_ledger
        action_ledger.try_append("spend_halt", {
            "period": t["period"], "spend": t["spend"], "limit": t["limit"], "provider": provider,
            **({"provider_family": t["family"]} if t.get("family") else {}),
            **{k: str(attr[k])[:80] for k in ("schedule_id", "task_id")
               if isinstance(attr.get(k), str) and _ID_WORD.fullmatch(str(attr[k])[:80])}})
    except Exception:
        pass
    p = t["period"]
    # One notification per distinct halted THING per period, so a 3am
    # scheduled job's halt is its own line in the morning, not lost behind
    # the trip notification.
    key_bits = attr.get("schedule_id") or attr.get("task_id") or desc
    if t.get("family"):
        key_bits = "%s:%s" % (t["family"], key_bits)
    _push(
        f"Paused by your spending cap: {desc[:80]}",
        f"Not sent to {provider}: {desc}. ${t['spend']:.2f} of your ${t['limit']:.2f} "
        f"{_per(p)} cap{_for(t.get('label', ''))} is spent. Nothing was rolled back: work done so far is kept, "
        f"and you can ask for this again. {_resume_hint(p)}",
        dedupe_key=f"spend_halt:{p}:{_stamp(p)}:{key_bits}",
    )
    _log.warning("SPENDING CAP: paused %s (%s) -- $%.2f of $%.2f %s",
                 desc, provider, t["spend"], t["limit"], p)
    # Task journal (task-visibility.md TV4, point=spend_cap).
    try:
        from agent_friday.services import task_journal as _tj
        if _tj.current_task():
            _tj.decision("spend_cap", "refused",
                         reason=f"${t['spend']:.2f} of ${t['limit']:.2f} {p} spending cap already spent; {desc}",
                         alternatives=["allowed"])
    except Exception:
        pass


# ── status for the UI / API ──────────────────────────────────────────────────

def recent_halts(limit: int = 20) -> list:
    try:
        if not HALT_LOG.exists():
            return []
        lines = HALT_LOG.read_text(encoding="utf-8", errors="replace").splitlines()
        out = []
        for ln in reversed(lines[-limit:]):
            try:
                out.append(json.loads(ln))
            except Exception:
                continue
        return out
    except Exception:
        return []


def status() -> Dict[str, Any]:
    hs = get_hard_stop()
    t = None
    try:
        t = tripped()
    except Exception as e:
        _log.warning("spend guard status: %s", e)
    try:
        from agent_friday.services import spending_caps as _sc
        plain = _sc.plain_words()
    except Exception:
        plain = ""
    try:
        provider_caps = provider_caps_status()
    except Exception as e:
        _log.warning("spend guard status (provider caps): %s", e)
        provider_caps = []
    return {"hard_stop": hs, "enabled": enabled(), "tripped": t, "provider_caps": provider_caps,
            "recent_halts": recent_halts(),
            "resume": _resume_hint((t or {}).get("period") or "daily"),
            "plain": plain}


def reset_for_tests() -> None:
    with _LOCK:
        _NOTIFIED.clear()
