"""Laya status (L1): what she routes, what she did with it, and her last decisions.

Local counters only, and nothing leaves the PC:
- her own decision log (``laya_router.log_path()``, one row per routed turn, voice and chat) gives the counts and
  the last decisions;
- one row per routed *typed* turn (``routed_turns.jsonl``, written by services/chat_tool_routing.record) gives the
  seat that took it, local or cloud, and what came of it. It holds no text and no text hash, and nothing is
  written for a turn that is off the record;
- in shadow (D1), one row per typed turn (``chat_shadow.jsonl``, services/chat_tool_routing.record_shadow) puts her
  pick beside the tools the model called. The readout counts how often they matched; it never names her picks.

One press turns her off (L2): everything she acts on goes to its narrowest, and what can only add caution is
kept. It is the owner's press on Friday's own page (routes/laya_settings), never a tool, so never a model turn;
each press leaves a receipt (``off_switch.jsonl``: when, by what, the settings before and after, never any text).

A reset only moves the point the counts start from; the logs are untouched. It is an owner press on Settings >
Laya (routes/laya_settings). Voice reads this through ``laya_status``, a read-only tool (ring 0).

Credit: the "escalate-only router with a first-class off switch" framing comes from a LinkedIn post about the "Jev"
router. No code was taken.
"""
from __future__ import annotations

import json
import logging
from datetime import datetime
from pathlib import Path
from typing import List, Optional

_log = logging.getLogger("friday.laya_status")

TURNS_NAME = "routed_turns.jsonl"
RESET_NAME = "status_reset.json"
OFF_NAME = "off_switch.jsonl"

#: What one press turns down: each setting she acts on, with its narrowest value. Whole-file writes may narrow
#: these without an owner flag (core._save_settings_locked); turning any back up is that job's own control.
OFF_SETTINGS = {"voice_tool_routing": "model", "chat_tool_routing": "model", "laya_safe_writes": "off",
                "laya_tool_head": "off", "voice_live_reflex": "off"}
#: Kept on: they can only add caution (laya_settings.modes): a second opinion that can add a check and never
#: approve, learning that can only make her more careful, and scoring that never changes a decision.
OFF_KEEPS = ("approval_check", "personal_learning", "calibration")
#: The receipt's label for what turned her off: the owner's press on the page, or (L2b) the owner's own voice
#: turn. It is a label, not a check: what keeps a model from calling this is that it is no tool and its route
#: needs the owner's press on screen. It would be harmless anyway, since it only ever narrows.
OFF_BY = ("press", "voice")
LAST_SHOWN = 8

#: Router decisions, as the status readout groups them.
HANDLED, ASKED, HANDED_ON = ("tool",), ("ask",), ("defer", "no_tool")
#: Turns where she was not sure: she asked her one question, or her best guess was under the floor.
UNSURE = ("ask", "defer")

#: The settings this readout reads, with the values Friday ships (core.DEFAULT_SETTINGS).
_SHIPPED = {"chat_tool_routing": "", "voice_tool_routing": "laya", "laya_tool_head": "shadow"}

ESTIMATE_BASIS = ("One model round per typed turn where Laya ran the tool for a cloud model, since the model did not "
                  "have to choose and call it. Tokens and cost are not measured.")


def _dir() -> Path:
    from agent_friday.services import laya_router
    return laya_router.log_path().parent


def turns_path() -> Path:
    return _dir() / TURNS_NAME


def reset_path() -> Path:
    return _dir() / RESET_NAME


def off_path() -> Path:
    return _dir() / OFF_NAME


def _stamp(d: Optional[datetime] = None) -> str:
    return (d or datetime.now()).strftime("%Y-%m-%dT%H:%M:%S")


# ── writing ──────────────────────────────────────────────────────────────────

def note_turn(tr, outcome: str) -> None:
    """Count one routed typed turn: its seat and what came of it. Never the text."""
    r = tr.route
    row = {"at": _stamp(), "surface": "chat", "seat": "cloud" if tr.cloud else "local", "action": tr.action,
           "outcome": str(outcome), "decision": getattr(r, "decision", None), "layer": getattr(r, "layer", None)}
    p = turns_path()
    p.parent.mkdir(parents=True, exist_ok=True)
    with open(p, "a", encoding="utf-8") as f:
        f.write(json.dumps(row) + "\n")


def reset(now: Optional[datetime] = None) -> str:
    """Start the counts again from now. The logs are kept."""
    at = _stamp(now)
    p = reset_path()
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps({"at": at}), encoding="utf-8")
    return at


def _off_view(settings: dict, bars_mode: str) -> dict:
    return dict({k: settings.get(k) for k in OFF_SETTINGS}, bars_mode=bars_mode)


def turn_off(by: str) -> dict:
    """Turn down everything Laya acts on, in one step, and leave a receipt. Only ever narrows."""
    if by not in OFF_BY:
        raise ValueError("Laya is turned off by the owner's press or the owner's own voice, never by a model.")
    from agent_friday import core
    from agent_friday.services import laya_settings
    cur = core._load_settings() or {}
    bars_before = str((laya_settings.load_bars() or {}).get("mode") or "shadow")
    before = _off_view(cur, bars_before)
    change = {k: v for k, v in OFF_SETTINGS.items() if cur.get(k) != v}
    if change:
        core._save_settings(change)
    bars_after = bars_before
    if bars_before != "shadow":
        res = laya_settings.set_bars(None, "shadow", actor="owner:off", may_loosen=False)
        if res.get("ok"):
            bars_after = "shadow"
    after = _off_view(core._load_settings() or {}, bars_after)
    # "off" only when every setting and the bars landed at their narrowest: a refused bars change or a dropped
    # write never reads as off.
    landed = all(after.get(k) == v for k, v in OFF_SETTINGS.items()) and after.get("bars_mode") == "shadow"
    rec = {"at": _stamp(), "by": by, "before": before, "after": after, "kept": list(OFF_KEEPS), "off": landed}
    p = off_path()
    p.parent.mkdir(parents=True, exist_ok=True)
    with open(p, "a", encoding="utf-8") as f:
        f.write(json.dumps(rec) + "\n")
    _log.info("Laya turned off by %s: %d settings narrowed", by, len(change) + (bars_after != bars_before))
    return rec


def _last_off() -> Optional[dict]:
    try:
        lines = off_path().read_text(encoding="utf-8").splitlines()
    except OSError:
        return None
    for line in reversed(lines):
        try:
            r = json.loads(line)
        except ValueError:
            continue
        if isinstance(r, dict) and isinstance(r.get("at"), str):
            return {"at": r["at"], "by": r.get("by")}
    return None


def _since() -> Optional[str]:
    try:
        at = json.loads(reset_path().read_text(encoding="utf-8")).get("at")
    except (OSError, ValueError, AttributeError):
        return None
    return at if isinstance(at, str) else None


# ── reading ──────────────────────────────────────────────────────────────────

def _settings(settings: Optional[dict]) -> dict:
    if settings is None:
        try:
            from agent_friday.core import _load_settings
            settings = _load_settings() or {}
        except Exception:
            settings = {}
    return {**_SHIPPED, **{k: settings[k] for k in _SHIPPED if k in settings}}


def routing(settings: Optional[dict] = None) -> dict:
    from agent_friday.services import chat_tool_routing, laya_router_head
    s = _settings(settings)
    typed = chat_tool_routing.mode(s)
    spoken = "laya" if str(s.get("voice_tool_routing") or "laya") == "laya" else "model"
    head = laya_router_head.configured_mode(s)
    head_said = {"off": "off", "shadow": "in shadow: it only watches and logs, and changes nothing",
                 "on": "on"}[head]
    typed_said = {"laya": "routed by her",
                  "shadow": "the model's own choice while she watches: nothing she picks runs"}.get(typed,
                                                                                         "the model's own choice")
    summary = ("Laya routes %s. Typed tools are %s. Her trained tool head is %s." % (
        "spoken tools" if spoken == "laya" else "no spoken tools (the model calls its own)", typed_said, head_said))
    return {"typed": typed, "spoken": spoken, "tool_head": head, "summary": summary}


def _window(rows: List[dict], since: Optional[str], now: datetime) -> List[dict]:
    end = _stamp(now)
    return [r for r in rows if isinstance(r.get("at"), str) and (since is None or r["at"] >= since)
            and r["at"] <= end]


def _shadow_counts(rows: List[dict]) -> dict:
    """Her shadow picks beside the model's own calls. Counts only."""
    out = {"turns": len(rows), "would_run": 0, "agreed": 0, "model_other": 0, "model_none": 0,
           "would_ask": 0, "would_hand_on": 0}
    for r in rows:
        would = r.get("would")
        if would == "run":
            out["would_run"] += 1
            called = r.get("model_tools") or []
            if r.get("tool") in called:
                out["agreed"] += 1
            elif called:
                out["model_other"] += 1
            else:
                out["model_none"] += 1
        elif would == "ask":
            out["would_ask"] += 1
        else:
            out["would_hand_on"] += 1
    return out


def status(settings: Optional[dict] = None, now: Optional[datetime] = None) -> dict:
    from agent_friday.services import laya_settings
    now = now or datetime.now()
    since = _since()
    rows = _window(laya_settings._read_log(), since, now)
    dec = [str(r.get("decision") or "") for r in rows]
    by_surface: dict = {}
    for r in rows:
        k = str(r.get("surface") or "other")
        by_surface[k] = by_surface.get(k, 0) + 1
    turns = {"decisions": len(rows), "handled": sum(d in HANDLED for d in dec),
             "asked": sum(d in ASKED for d in dec), "handed_on": sum(d in HANDED_ON for d in dec),
             "unsure": sum(d in UNSURE for d in dec), "by_surface": by_surface}
    typed = _window(laya_settings._read_log(turns_path()), since, now)
    seats = {"ran_local": 0, "ran_cloud": 0, "model_local": 0, "model_cloud": 0, "asked": 0}
    for t in typed:
        o, seat = t.get("outcome"), t.get("seat")
        if o == "asked":
            seats["asked"] += 1
        elif o in ("ran", "model") and seat in ("local", "cloud"):
            seats["%s_%s" % (o, seat)] += 1
    from agent_friday.services import chat_tool_routing
    shadow = _shadow_counts(_window(laya_settings._read_log(chat_tool_routing.shadow_path()), since, now))
    last = [{k: r.get(k) for k in ("at", "surface", "decision", "tool", "layer", "confidence")}
            for r in reversed(rows[-LAST_SHOWN:])]
    return {"routing": routing(settings), "since": since, "turns": turns, "typed_seats": seats,
            "estimate": {"cloud_rounds_avoided": seats["ran_cloud"], "label": "estimate", "basis": ESTIMATE_BASIS},
            "shadow": shadow, "last": last, "last_off": _last_off()}


# ── voice: a read-only tool ──────────────────────────────────────────────────

def spoken(st: dict) -> str:
    t, s, e = st["turns"], st["typed_seats"], st["estimate"]
    out = [st["routing"]["summary"],
           "Since %s: %d decisions. She handled %d, asked %d, and handed %d on; %d were unsure." % (
               st["since"] or "her log began", t["decisions"], t["handled"], t["asked"], t["handed_on"], t["unsure"])]
    if any(s.values()):
        out.append("Typed turns: she ran the tool for %d on this PC and %d for a cloud model; the model took %d "
                   "locally and %d in the cloud." % (s["ran_local"], s["ran_cloud"], s["model_local"],
                                                     s["model_cloud"]))
        out.append("Estimate: %d cloud model rounds avoided." % e["cloud_rounds_avoided"])
    sh = st.get("shadow") or {}
    if sh.get("turns"):
        out.append("In shadow she would have run a tool on %d typed turns; the model called the same one on %d of %d."
                   % (sh["would_run"], sh["agreed"], sh["would_run"]))
    if st["last"]:
        r = st["last"][0]
        out.append("Her last decision: %s%s (%s)." % (r["decision"], " " + r["tool"] if r.get("tool") else "",
                                                       r["surface"]))
    return " ".join(out)


def tool_laya_status(inp=None) -> str:
    try:
        return spoken(status())
    except Exception as e:
        _log.warning("laya status could not be read: %s", e)
        return "I could not read Laya's status just now."


TOOLS = [
    {"name": "laya_status",
     "description": ("Laya's status, read only: what she routes (spoken and typed tools, her trained tool head off, "
                     "shadow or on), how many turns she handled, asked about or handed on, and which seat took "
                     "typed turns, since the owner last reset the counts. Changes nothing."),
     "input_schema": {"type": "object", "properties": {}}},
]
RINGS = {"laya_status": 0}
HANDLERS = {"laya_status": tool_laya_status}


def register(claude_tools, handlers, rings):
    known = {t["name"] for t in claude_tools}
    for t in TOOLS:
        if t["name"] not in known:
            claude_tools.append(t)
    handlers.update(HANDLERS)
    rings.update(RINGS)

