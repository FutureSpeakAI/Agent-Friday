"""Settings by sentence: a change to a setting is shown as a diff and waits for the owner's Yes.

HIG section 6.3 and 6.4: the voice or chat tool that changes a setting says what it would change (the row,
the old value, the new one, what it means for the owner) and raises ONE card. Nothing is applied before the
Yes; a conditional yes ("yes if it is cheaper") is not a Yes (the card's own decision path rules that, as for
every card); on the Yes the change is made, with a line of provenance and thirty days of Undo.

How it fits the tools. A tool that changes a setting asks `hold(...)` at the moment before it would write.
`hold` returns None when the write may go ahead (the owner already approved exactly this, or it is the
approved card being carried out) and a line to say otherwise: SETTING_NEEDS_YES (a card was raised) or
SETTING_UNCHANGED (it already reads that way). On the Yes the card's decision hook runs the same tool again
with the approval in effect, so there is one write path per setting, never two.

What is gated and what is not (the owner's rulings, per tool, are in the table below): changing how a
setting reads. Not gated: showing something (the start screen's cluster), a one-off measurement the owner asks
for (the hologram's calibrate), and standing back for a call now (a act, not a setting).
"""
from __future__ import annotations

import contextvars
import json
import logging
import threading
import time
from pathlib import Path

_log = logging.getLogger(__name__)

HANDLER = "setting_change"
#: The only tools a setting card may run: each settings tool that holds its
#: change for a Yes (`hold`), and the one the dock change runs as.
SETTINGS_TOOLS = frozenset({
    "switch_model", "set_workspace_layout", "show_my_day", "big_mode", "hologram_window",
    "call_mode", "live_laya", "podcast_format", "podcast_length", "set_setting", "tv_memory",
    # Factuality checks (services/head_switch): never holds a setting card; turning a check ON raises its own
    # laya_threshold card, which only a press on screen approves.
    "laya_check",
})
APPROVAL_KIND = "governed_action"
UNDO_DAYS = 30
HISTORY_MAX = 200

_APPROVED: contextvars.ContextVar[bool] = contextvars.ContextVar("setting_change_approved", default=False)
_LOCK = threading.Lock()


def approved() -> bool:
    """True while the tool is carrying out a change the owner approved on its card."""
    return _APPROVED.get()


class Refused(Exception):
    pass


# ── The rows ────────────────────────────────────────────────────────────────

#: path -> (the tool that writes it, plain label, what it means, the settings keys it writes)
#: One home per setting (HIG 6.2): these paths are the Settings rows' keys (`settings.<page>.<key>`).
TOOL_OF = {
    "settings.models.chat_model": "switch_model",
    "settings.display.workspace_layout": "set_workspace_layout",
    "settings.display.start_screen": "show_my_day",
    "settings.accessibility.big_mode": "big_mode",
    "settings.hologram.window": "hologram_window",
    "settings.calls.stand_back": "call_mode",
    "settings.podcasts.format": "podcast_format",
    "settings.podcasts.length": "podcast_length",
    "settings.laya.live_reflex": "live_laya",
    "settings.display.dock": "dock_visibility",
    "settings.tv.memory_access": "tv_memory",
    "settings.laya.check": "laya_check",
    "settings.spending.provider_cap": "provider_cap",
    "settings.privacy.research_retention": "research_retention",
    "settings.home.priorities": "priority_weights",
}
KEYS_OF = {
    "switch_model": ("capability_routing", "orchestrator_model"),
    "set_workspace_layout": ("workspace_layouts",),
    "show_my_day": ("landing_mode",),
    "big_mode": ("big_mode",),
    "hologram_window": ("tracking",),
    "call_mode": ("call_mode",),
    "podcast_format": ("podcasts",),
    "podcast_length": ("podcasts",),
    "live_laya": ("voice_live_reflex",),
    "dock_visibility": ("dock_custom",),
    "tv_memory": ("tv_memory_access",),
    # A factuality check's mode lives in its signed decision-head file, not in settings: nothing to snapshot.
    "laya_check": (),
    "provider_cap": ("spending_caps",),
    "research_retention": ("research",),
    "priority_weights": ("priority_weights",),
}
#: Rows whose change the thirty-day Undo cannot put back honestly: turning a factuality check back ON needs
#: the owner's press on its own card (services/head_switch), never a settings Undo.
NO_SETTINGS_UNDO = {"laya_check": "Turning a check back on needs your press on its own card: ask for it to be turned on.",
                    "research_retention": "Research already removed cannot be brought back: ask for the period "
                                          "you want from now on, and it waits for your Yes."}
#: Each row's class (NS-44.2-2; Stephen's PF-28: "off by voice, on only by your tap"):
#:   preference  how something looks or runs; a change by voice or chat waits for the owner's Yes, as before.
#:   power       something Friday may do on her own, or how far her reach goes. Turning it on, or up, is a card
#:               only the owner's press of Approve on this PC's own screen approves (approvals: power_on); turning
#:               it off, or down, by voice is made at once and kept for Undo, and that Undo is a press too.
#:   check       a factuality check: its own rule, a press to turn it on (services/head_switch).
#: Every tool in TOOL_OF and SETTINGS_TOOLS has one (tests/unit/test_setting_classes.py).
CLASS_OF = {
    "switch_model": "preference", "set_workspace_layout": "preference", "show_my_day": "preference",
    "big_mode": "preference", "hologram_window": "preference", "call_mode": "preference",
    "podcast_format": "preference", "podcast_length": "preference", "dock_visibility": "preference",
    "live_laya": "power", "tv_memory": "power",
    # Dispatch 2026-12-02 19:55: how much finished research Friday keeps is a power. Keeping more (a longer period,
    # or keeping everything) takes the press; keeping less may be asked by voice, and because it removes research
    # that cannot be brought back it still waits for the owner's Yes (_research_retention).
    "research_retention": "power",
    # NS-4.3-3: how Home's cards are ordered. A preference: it gives Friday no power.
    "priority_weights": "preference",
    "laya_check": "check",
}


def is_power(tool: str) -> bool:
    return CLASS_OF.get(tool) == "power"


LABELS = {
    "switch_model": "the chat model",
    "set_workspace_layout": "a workspace's layout",
    "show_my_day": "when the start screen shows your day",
    "big_mode": "big mode",
    "hologram_window": "the hologram window",
    "call_mode": "standing back for calls",
    "podcast_format": "who hosts a show",
    "podcast_length": "how long a show runs",
    "live_laya": "Laya acting on her own during cloud calls",
    "dock_visibility": "which workspaces the dock shows",
    "tv_memory": "what the TV may remember",
    "laya_check": "a factuality check",
    "provider_cap": "a provider's own daily spending cap",
    "research_retention": "how long finished research is kept",
    "priority_weights": "what Friday weighs when she orders Home",
}


def _path_of(tool: str) -> str:
    for p, t in TOOL_OF.items():
        if t == tool:
            return p
    return "settings." + tool


def _tell_pages(path: str) -> None:
    """An open Settings page re-reads its rows and its provenance lines."""
    try:
        from agent_friday.services import notice_registry as _nr
        _nr.bus_broadcast("E74", {"type": "settings_changed", "path": path}, kind="desktop")
    except Exception:
        pass


# ── The record of changes (thirty days of Undo) ─────────────────────────────

def _store() -> Path:
    from agent_friday import paths
    return paths.friday_home() / "setting_changes.json"


def _read() -> list:
    try:
        return json.loads(_store().read_text(encoding="utf-8")).get("changes") or []
    except Exception:
        return []


def _write(rows: list) -> None:
    p = _store()
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_suffix(".tmp")
    tmp.write_text(json.dumps({"changes": rows[-HISTORY_MAX:]}, ensure_ascii=False), encoding="utf-8")
    tmp.replace(p)


def _snapshot(keys) -> dict:
    from agent_friday.core import _load_settings
    cur = _load_settings() or {}
    return {k: cur.get(k) for k in keys}


def record_change(tool: str, *, label: str, old: str, new: str, snapshot: dict, by: str, card_id: str = "",
                  power_off: bool = False) -> dict:
    """`power_off`: this change turned a power off or down, so its Undo would turn it back on and needs the
    owner's press (routes/core_routes.api_setting_change_undo)."""
    row = {"id": "chg_%d_%s" % (int(time.time() * 1000), len(_read())), "tool": tool, "path": _path_of(tool),
           "label": label, "old": str(old)[:200], "new": str(new)[:200], "snapshot": snapshot,
           "by": by, "card_id": card_id, "at": time.time(), "undone": False}
    if power_off:
        row["power_off"] = True
    with _LOCK:
        rows = _read()
        rows.append(row)
        _write(rows)
    _ledger({"change": row["id"], "tool": tool, "path": row["path"], "by": by, "card_id": card_id})
    return row


def _ledger(rec: dict) -> None:
    """The one record of what Friday did (services/action_ledger): which setting
    changed, by whom and on which card; never its old or new value."""
    try:
        from agent_friday.services import action_ledger
        action_ledger.try_append("setting_change", rec)
    except Exception:
        pass


def changes(path: str = "", limit: int = 20) -> list:
    """The recent changes (newest first), each with whether Undo still holds. The snapshot stays out of it."""
    now = time.time()
    out = []
    for r in reversed(_read()):
        if path and r.get("path") != path:
            continue
        out.append({k: r.get(k) for k in ("id", "path", "label", "old", "new", "by", "at", "undone")}
                   | {"undoable": (not r.get("undone")) and r.get("tool") not in NO_SETTINGS_UNDO
                      and now - float(r.get("at") or 0) <= UNDO_DAYS * 86400})
        if len(out) >= limit:
            break
    return out


def undo_needs_press(change_id: str) -> bool:
    """True when undoing this change would turn a power back on (it was recorded power_off)."""
    return any(r.get("id") == change_id and r.get("power_off") for r in _read())


def last_change(path: str) -> dict | None:
    rows = changes(path, 1)
    return rows[0] if rows else None


def undo(change_id: str = "", path: str = "") -> dict:
    """Put a setting back as it was before a change, within thirty days. Only the newest change of a row can be
    undone, so an older Undo never overwrites a later choice."""
    from agent_friday.core import _save_settings
    with _LOCK:
        rows = _read()
        target = None
        for r in reversed(rows):
            if (change_id and r.get("id") == change_id) or (not change_id and path and r.get("path") == path and not r.get("undone")):
                target = r
                break
        if target is None:
            return {"ok": False, "text": "There is no change to undo."}
        if target.get("undone"):
            return {"ok": False, "text": "That change was already undone."}
        if target.get("tool") in NO_SETTINGS_UNDO:
            return {"ok": False, "text": NO_SETTINGS_UNDO[target.get("tool")]}
        if time.time() - float(target.get("at") or 0) > UNDO_DAYS * 86400:
            return {"ok": False, "text": "That change is more than %d days old, so it can no longer be undone." % UNDO_DAYS}
        later = [r for r in rows if r.get("path") == target.get("path") and r.get("at", 0) > target.get("at", 0) and not r.get("undone")]
        if later:
            return {"ok": False, "text": "It has been changed again since, so undoing this one would overwrite the newer choice."}
        _save_settings({k: v for k, v in (target.get("snapshot") or {}).items() if v is not None})
        target["undone"] = True
        _write(rows)
    _ledger({"change": target.get("id"), "path": target.get("path"), "undone": True})
    _tell_pages(target.get("path") or "")
    return {"ok": True, "text": "Put back: %s is %s again." % (target.get("label"), target.get("old")), "path": target.get("path")}


# ── The hold ────────────────────────────────────────────────────────────────

def hold(tool: str, inp: dict, *, old: str, new: str, consequence: str = "", label: str = "",
         run_as: str = "", power_on: bool | None = None) -> str | None:
    """Ask before a tool writes a setting. None means go ahead and write; a string is what to say instead.

    `old` and `new` are the words the owner will read ("Gemma 4 12B", "off"). The card lists exactly that
    change. The tool is re-run on the Yes with the approval in effect; the change is recorded as it is made.
    `run_as` names the model tool the Yes re-runs when the row has no tool of its own (the dock rows are
    written by set_setting itself); `tool` still names the row for its label, keys and record."""
    label = label or LABELS.get(tool, tool)
    keys = KEYS_OF.get(tool, ())
    if _APPROVED.get():
        record_change(tool, label=label, old=old, new=new, snapshot=_snapshot(keys), by="Friday, by a proposal you accepted")
        return None
    if str(old) == str(new):
        return "SETTING_UNCHANGED: %s already reads %s." % (label, new)
    from agent_friday.governance import action_gate
    from agent_friday.services import agent as _ag
    detail = {"handler": HANDLER, "tool": run_as or tool, "input": dict(inp or {}), "path": _path_of(tool), "label": label,
              "old": str(old)[:200], "new": str(new)[:200],
              "conversation_id": _ag._CURRENT_CONVERSATION.get() or ""}
    # A power's caller holds only a widening (a narrowing is made at once), unless it says which this is
    # (research retention holds both ways: power_on=False for keeping less).
    power_on = is_power(tool) if power_on is None else bool(power_on)
    if power_on:
        # the callers hold only a widening of a power (a narrowing is made at once): the card is press-only
        detail["power_on"] = True
    said = "%s: %s → %s." % (label[:1].upper() + label[1:], old, new)
    _press = (" Only your press of Approve on this PC's screen turns it on; a spoken or typed yes does not."
              if power_on else "")
    v = action_gate.authorize_external(
        "change setting: " + detail["path"], detail, requested_by="friday",
        title=("Friday wants to change %s" % label)[:200],
        description=("Nothing changes until you approve. %s %s%s You can undo it for %d days.\n"
                     % (said, consequence, _press, UNDO_DAYS)).strip()[:1800],
        action_description=("change the setting %s from %s to %s" % (label, old, new))[:1000])
    if v.action == "deny":
        return "SETTING_FAIL: Friday's governance check held this: %s" % v.reason
    if v.action == "allow":
        # An approved, unused card for exactly this change existed and the check used it: carry it out now,
        # the way the Yes does (the tool again, with the approval in effect), so the change's own result
        # closes the decision authorize_external wrote.
        ref = action_gate.decision_ref_of(v)
        handler = None
        try:
            handler = _ag.CLAUDE_TOOL_HANDLERS.get(detail["tool"])
        except Exception:
            handler = None
        if handler is None:
            # nothing to run it through here: the caller writes it, as before; nobody reports back
            record_change(tool, label=label, old=old, new=new, snapshot=_snapshot(keys), by="Friday, by a proposal you accepted")
            action_gate.close_external(ref, True, detail="setting_written_by_caller",
                                       outcome=action_gate.UNCONFIRMED)
            return None
        # As on the card's Yes (_on_decision): only one of the settings tools, classed
        # internal, ever runs here, whatever the caller named.
        try:
            _cls = action_gate.classify(detail["tool"], dict(inp or {}))[0]
        except Exception:  # noqa: BLE001 - a check that cannot run is not a yes
            _cls = None
        if detail["tool"] not in SETTINGS_TOOLS or _cls != action_gate.INTERNAL:
            action_gate.close_external(ref, False, detail="not_a_settings_tool")
            return "SETTING_FAIL: %s is not a settings change." % detail["tool"]
        ok, text = False, ""
        try:
            tok = _APPROVED.set(True)
            try:
                text = str(handler(dict(inp or {})))
            finally:
                _APPROVED.reset(tok)
            ok = _changed(text)
        except Exception as e:
            # the tool's own failure closes the decision; it never escapes hold(), and the answer is never
            # None (None would tell the caller to write the setting a second time)
            action_gate.close_external(ref, False, detail="setting_not_changed")
            return "SETTING_FAIL: %s could not be changed: %s: %s" % (label, type(e).__name__, str(e)[:300])
        except BaseException:
            action_gate.close_external(ref, False, detail="setting_not_changed")
            raise
        action_gate.close_external(ref, ok, detail="setting_changed" if ok else "setting_not_changed")
        return text or ("Done. %s" % said)
    if power_on:
        return ("SETTING_NEEDS_PRESS: %s %s Nothing has changed. This turns on something Friday may do on her own, "
                "so only the owner's press of Approve on the card on this PC's screen turns it on; a spoken or typed "
                "yes does not count. Turning it off can be asked for by voice." % (said, consequence)).strip()
    return ("SETTING_NEEDS_YES: %s %s Nothing has changed. The card is waiting for the owner's own yes; "
            "a conditional yes does not count." % (said, consequence)).strip()


# ── On the Yes ──────────────────────────────────────────────────────────────

def _changed(text: str) -> bool:
    """Did the tool's own answer say the setting changed?"""
    text = str(text or "")
    return not text.upper().startswith(("SWITCH_FAIL", "LAYOUT_FAIL", "DAY_FAIL", "SETTING_FAIL")) \
        and "error" not in text[:40].lower()


def _on_decision(record: dict) -> None:
    detail = record.get("payload") or {}
    if detail.get("handler") != HANDLER:
        return
    if (record.get("status") or "").lower() != "approved":
        return
    from agent_friday.governance import action_gate
    from agent_friday.services import approvals as ap
    from agent_friday.services import item_actions
    aid = record.get("approval_id")
    if not ap.claim_for_execution(aid):
        return
    name = "change setting: " + str(detail.get("path") or "")
    v = action_gate.authorize_external(name, detail, requested_by="owner approval", approval_id=aid)
    if v.action != "allow":
        ap.mark_used(aid, "setting_proposals", {"ok": False, "error": v.reason})
        item_actions._post_back(detail.get("conversation_id"),
                                "You approved it, but Friday's governance check held it: %s. Nothing changed." % v.reason, aid)
        return
    tool = str(detail.get("tool") or "")
    ok, text = False, ""
    try:
        from agent_friday.services import agent as _ag
        handler = _ag.CLAUDE_TOOL_HANDLERS.get(tool)
        if handler is None:
            raise Refused("the tool %s is not available" % tool)
        # A setting card runs one of the settings tools, never anything else,
        # whatever its payload names.
        if tool not in SETTINGS_TOOLS or \
                action_gate.classify(tool, dict(detail.get("input") or {}))[0] != action_gate.INTERNAL:
            raise Refused("the tool %s is not a settings change" % tool)
        tok = _APPROVED.set(True)
        try:
            text = str(handler(dict(detail.get("input") or {})))
        finally:
            _APPROVED.reset(tok)
        ok = _changed(text)
    except Exception as e:
        text = "%s: %s" % (type(e).__name__, e)
    # the change's own result closes the decision authorize_external wrote (BD-11a)
    action_gate.close_external((v.detail or {}).get("decision_ref"), ok,
                               detail="setting_changed" if ok else "setting_not_changed")
    try:
        ap.mark_used(aid, "setting_proposals", {"ok": ok, "summary": text[:300]})
    except Exception:
        pass
    said = ("Done. %s The Undo beside that row in Settings puts it back for %d days." % (text, UNDO_DAYS)) if ok else \
        "The approved change did not happen: %s" % text
    item_actions._post_back(detail.get("conversation_id"), said, aid)
    _tell_pages(str(detail.get("path") or ""))
    item_actions._tell_call(detail.get("conversation_id"), {"said": "the setting is changed", "undo": True} if ok else None, ok)


_REGISTERED = False


def register_hooks() -> None:
    global _REGISTERED
    if _REGISTERED:
        return
    try:
        from agent_friday.services import approvals as ap
        ap.register_decision_hook(APPROVAL_KIND, _on_decision)
        _REGISTERED = True
    except Exception as e:
        _log.warning("could not register the setting-change hook: %s", e)


register_hooks()


# ── The one tool: set a row by its path ─────────────────────────────────────

#: path prefix -> how to say it to the tool that owns the row. The path is the Settings row's key.
PATHS = ("settings.models.chat_model", "settings.display.workspace_layout.<workspace>", "settings.display.start_screen",
         "settings.accessibility.big_mode", "settings.hologram.window.<dial>", "settings.calls.stand_back",
         "settings.podcasts.format.<show>", "settings.podcasts.length.<show>",
         "settings.podcasts.hosts.<a|b>", "settings.laya.live_reflex", "settings.display.dock.<workspace> (show / hide; op=list lists them)",
         "settings.tv.memory_access (all, shareable or none)",
         "settings.laya.check.<check> (on, watching or off; no value says the setting and the recommended one)",
         "settings.spending.provider_cap.<provider> (an amount a day, or off; no value says the cap, today's spend "
         "and the recommendation)",
         "settings.privacy.research_retention (a number of days, or keep; no value says the setting)")
_LAYOUT_VALUES = ("normal", "fullscreen_chat")


def _route(path: str, value: str):
    """(tool, args) for a row path and a value, or an error string."""
    p = str(path or "").strip().lower().replace(" ", "_")
    v = str(value if value is not None else "").strip()
    if p == "settings.models.chat_model":
        return "switch_model", {"model": v}
    if p.startswith("settings.display.workspace_layout"):
        ws = p.split(".", 3)[3] if p.count(".") >= 3 else ""
        low = v.lower().replace(" ", "_").replace("-", "_")
        if low in ("normal", "off", "back"):
            args = {"fullscreen_chat": False}
        elif low in ("fullscreen_chat", "fullscreen", "on"):
            args = {"fullscreen_chat": True}
        else:
            args = {"position": low}
        if ws:
            args["workspace"] = ws
        return "set_workspace_layout", args
    if p == "settings.display.start_screen":
        return "show_my_day", {"mode": v}
    if p == "settings.accessibility.big_mode":
        return "big_mode", {"mode": v}
    if p == "settings.hologram.window":
        return "hologram_window", {"action": "reset"} if v.lower() == "reset" else "NOT DONE: say reset, or name a dial."
    if p.startswith("settings.hologram.window."):
        try:
            return "hologram_window", {"action": "set", p.rsplit(".", 1)[1]: float(v)}
        except ValueError:
            return "SETTING_FAIL: %s is a number." % p.rsplit(".", 1)[1]
    if p == "settings.calls.stand_back":
        return "call_mode", {"action": "set_mode", "mode": v}
    if p == "settings.laya.live_reflex":
        return "live_laya", {"action": "reflex", "mode": v.lower()}
    if p == "settings.tv.memory_access":
        return "tv_memory", {"mode": v}
    if p.startswith("settings.laya.check"):
        check = p.split(".", 3)[3] if p.count(".") >= 3 else ""
        if not v:
            return "laya_check", {"action": "status", "check": check}
        return "laya_check", {"action": "set", "check": check, "mode": v.lower()}
    if p.startswith("settings.podcasts.hosts"):
        host = p.split(".", 3)[3] if p.count(".") >= 3 else ""
        host = {"main": "a", "her": "a", "co_host": "b", "cohost": "b"}.get(host, host)
        if host not in ("a", "b"):
            return "SETTING_FAIL: say which host: settings.podcasts.hosts.a (the main host) or .b (the co-host)."
        # The name as said, not lower-cased: a blank one puts the default back.
        return "podcast_format", {"host": host, "name": str(value if value is not None else "").strip()}
    if p.startswith("settings.podcasts.format"):
        show = p.split(".", 3)[3] if p.count(".") >= 3 else "any"
        return "podcast_format", {"routine": show, "format": v}
    if p.startswith("settings.podcasts.length"):
        show = p.split(".", 3)[3] if p.count(".") >= 3 else "any"
        # "10" or "10 minutes" is a number of minutes; anything else is a length's name.
        mins = v.lower().replace("minutes", "").replace("minute", "").replace("min", "").strip()
        if mins.replace(".", "", 1).isdigit():
            return "podcast_length", {"routine": show, "minutes": float(mins)}
        return "podcast_length", {"routine": show, "length": v.lower()}
    return "SETTING_FAIL: no setting is called %r. The ones I can change: %s." % (path, "; ".join(PATHS))


#: Workspace ids folded into another one (index.html WS_ALIASES): a dock saved before the fold may still
#: name the old id, and dockArrangement() reads it this way. A test holds the two tables together.
DOCK_FOLDED = {"wiki": "knowledge", "draft": "media", "content": "media", "studio": "media"}
DOCK_PATH = "settings.display.dock"
_SHOW_WORDS = ("show", "on", "visible", "unhide", "true", "yes")
_HIDE_WORDS = ("hide", "off", "hidden", "false", "no")


def dock_state(settings: dict | None = None) -> dict:
    """The dock as the page's dockArrangement() draws it, read on the server: {ids, visible, hidden,
    configured}. `ids` is every workspace that can be in the dock (held ones never are), in dock order."""
    from agent_friday.services import workspace_registry as wr
    if settings is None:
        from agent_friday.core import _load_settings
        settings = _load_settings() or {}
    cust = settings.get("dock_custom") if isinstance(settings.get("dock_custom"), dict) else {}
    saved_order = [str(x) for x in (cust.get("order") or []) if x]
    saved_hidden = [str(x) for x in (cust.get("hidden") or []) if x]
    hidden = {DOCK_FOLDED.get(x, x) for x in saved_hidden}
    for old, new in DOCK_FOLDED.items():
        named = old in saved_order or old in saved_hidden
        if named and not (old in saved_hidden and new in saved_hidden):
            hidden.discard(new)
    configured = bool(saved_order or saved_hidden)
    real = [w for w in wr.workspaces()]
    by_id = {w["id"]: w for w in real}
    ids: list = []
    for x in [DOCK_FOLDED.get(x, x) for x in saved_order] + [w["id"] for w in real]:
        if x in by_id and x not in ids:
            ids.append(x)
    show_all = settings.get("show_all_workspaces") is not False
    if configured:
        visible = [i for i in ids if i not in hidden]
    else:
        visible = [i for i in ids if show_all or by_id[i].get("core")]
    return {"ids": ids, "visible": visible, "hidden": [i for i in ids if i not in visible], "configured": configured}


def _dock_list() -> str:
    from agent_friday.services import workspace_registry as wr
    st = dock_state()
    name = lambda i: "%s (%s)" % (wr.label(i), i)
    return ("DOCK: shown: %s. Hidden: %s." % (", ".join(name(i) for i in st["visible"]) or "none",
                                             ", ".join(name(i) for i in st["hidden"]) or "none"))


def _read_outside_content() -> bool:
    """Whether the tool call running now belongs to a conversation that recently read outside content
    (services/taint). Outside a governed tool call (no ledger key set) there is nothing to judge: False.
    A check that cannot run says True, so the change keeps its card.
    The window is the ledger's whole life (not the 30-minute memory window), and carried text written
    from outside content (a task's working notes, a workflow's previous result) counts too."""
    try:
        from agent_friday.services import taint as _taint
        key = _taint.CURRENT_KEY.get()
        return bool(key) and bool(_taint.recent_content(key, window=_taint.TTL_SECONDS,
                                                        for_grants=True))
    except Exception:
        return True


def _dock(inp: dict, path: str, value: str) -> str:
    """show, hide or list the dock's workspaces. A change is a diff the owner says Yes to, like every row."""
    from agent_friday.services import workspace_registry as wr
    words = value.lower().split()
    op = str(inp.get("op") or "").strip().lower()
    ws_word = path[len(DOCK_PATH) + 1:] if path.startswith(DOCK_PATH + ".") else ""
    if words and words[0] in _SHOW_WORDS + _HIDE_WORDS + ("list",) and not ws_word:
        ws_word = " ".join(words[1:])          # "show trust" given as the value
        words = words[:1]
    if op == "list" or (words[:1] == ["list"]) or (not ws_word and not words):
        return _dock_list()
    if not ws_word:
        return "SETTING_FAIL: say which workspace, e.g. settings.display.dock.trust with show or hide."
    ws = wr.resolve(ws_word.replace("_", " ")) or (ws_word if ws_word in wr.ids() else None)
    if ws is None:
        return ("SETTING_FAIL: no workspace is called %r. The dock's workspaces are: %s."
                % (ws_word, wr.tool_list()))
    want = words[0] if words else ""
    if want not in _SHOW_WORDS + _HIDE_WORDS:
        return "SETTING_FAIL: the dock row takes show or hide (or op=list)."
    show = want in _SHOW_WORDS
    st = dock_state()
    label = wr.label(ws)
    was = "shown" if ws in st["visible"] else "hidden"
    now = "shown" if show else "hidden"
    row_label = "whether %s is in the dock" % label
    # The owner's choice (Settings > Appearance: dock_by_asking): by default asking IS the decision, so
    # the change is made at once, recorded, and offered back with an Undo; "ask_first" keeps the card.
    # Asking is the decision only when the asking can be the owner's: a call made after this conversation
    # read outside content (an email, a page, a document) may be repeating it, so it keeps the card.
    from agent_friday.services import owner_choices as _oc
    direct = (_oc.dock_by_asking() == "apply_with_undo" and not _APPROVED.get()
              and not _read_outside_content())
    if direct:
        if was == now:
            return "SETTING_UNCHANGED: %s already reads %s." % (row_label, now)
    else:
        held = hold("dock_visibility", {"path": "%s.%s" % (DOCK_PATH, ws), "value": "show" if show else "hide"},
                    old=was, new=now, label=row_label, run_as="set_setting",
                    consequence=("%s gets its icon in the dock again." % label) if show else
                    ("%s leaves the dock; it still opens by name or from Settings." % label))
        if held:
            return held
    hidden = [i for i in st["hidden"] if i != ws] + ([] if show else [ws])
    # A COMPLETE arrangement, seeded from what the dock shows now (as the Dock panel writes it): once an
    # arrangement exists show_all_workspaces stops applying, so writing one id alone would reveal or hide others.
    from agent_friday.core import _save_settings
    change = None
    if direct:
        change = record_change("dock_visibility", label=row_label, old=was, new=now,
                               snapshot=_snapshot(KEYS_OF["dock_visibility"]), by=BY_ASKING)
    _save_settings({"dock_custom": {"order": list(st["ids"]), "hidden": [i for i in st["ids"] if i in hidden]}})
    _tell_pages("%s.%s" % (DOCK_PATH, ws))
    said = ("DOCK_SHOWN: %s is in the dock now." % label) if show else ("DOCK_HIDDEN: %s is out of the dock now." % label)
    if change is not None:
        _log.info("dock changed by asking: %s %s (change %s)", ws, now, change["id"])
        _offer_undo(change, label, now)
        said += (" Done straight away, as you asked; Undo puts it back (on the notice, beside the Dock row "
                 "in Settings, or say \"undo that\").")
    return said


#: Who made a change applied the moment the owner asked (no card): their own words were the decision.
BY_ASKING = "you, by asking"


PROVIDER_CAP_PATH = "settings.spending.provider_cap"
_OFF_WORDS = ("off", "none", "no", "remove", "no cap")


def _cap_amount(value: str):
    """A provider cap from what was said: None for off, a float for an amount, or "" when it is neither."""
    import math
    low = value.lower().strip()
    if low in _OFF_WORDS:
        return None
    for word in ("$", "dollars", "dollar", "usd", "a day", "per day", "/day", "each day"):
        low = low.replace(word, " ")
    try:
        fig = float(low.strip())
    except ValueError:
        return ""
    from agent_friday.services import spending_caps as sc
    if not math.isfinite(fig) or fig <= 0 or fig > sc.PROVIDER_CAP_MAX_USD:
        return ""
    return round(fig, 2)


def _provider_cap(inp: dict, path: str, value: str) -> str:
    """A provider's own daily spending cap: say it (no value), set it, change it or take it off. Money is never
    changed by asking alone: every change is a card the owner says Yes to, whatever the dock's by-asking choice.
    tests/unit/test_provider_cap_setting.py holds each rule."""
    from agent_friday.services import spend_guard as sg
    from agent_friday.services import spending_caps as sc
    word = path[len(PROVIDER_CAP_PATH) + 1:] if path.startswith(PROVIDER_CAP_PATH + ".") else ""
    names = ", ".join(sorted(sc.family_label(f) for f in sc.PROVIDER_FAMILIES if f not in sc.NOT_CAPPABLE))
    if not word:
        return ("SETTING_FAIL: say which provider, e.g. %s.google with an amount a day or off. Providers that can "
                "have a cap of their own: %s." % (PROVIDER_CAP_PATH, names))
    word = word.replace("_", "-")
    from agent_friday.services import seat_policy
    if seat_policy.is_local_provider_name(word) or not sg._is_cloud(word):
        return "SETTING_FAIL: %s runs on this computer, and models here are never capped." % word
    family = sc.provider_family(word)
    if family is None or family not in sc.PROVIDER_FAMILIES:
        return "SETTING_FAIL: no one provider is called %r. Providers that can have a cap of their own: %s." % (word, names)
    label = sc.family_label(family)
    if family in sc.NOT_CAPPABLE:
        return ("SETTING_FAIL: a cap on %s could not stop anything yet: %s. Your daily cap does not cover it either."
                % (label, sc.NOT_CAPPABLE[family]))
    from agent_friday.core import _load_settings, _save_settings
    s = _load_settings() or {}
    now = sc.provider_daily_caps(s).get(family)
    if not value:
        spent = sg.family_spend_today(family)
        return ("PROVIDER_CAP: %s: %s; spent today $%.2f. %s %s" % (
            label, sc.provider_cap_words(now), spent, sc.plain_words(s), sc.PROVIDER_CAP_RECOMMENDATION))
    want = _cap_amount(value)
    if want == "":
        return ("SETTING_FAIL: a provider's cap is an amount a day in dollars, like 1.50, or off (say off to take "
                "it off; a cap of $0 is not a cap).")
    old, new = sc.provider_cap_words(now), sc.provider_cap_words(want)
    held = hold("provider_cap", {"path": "%s.%s" % (PROVIDER_CAP_PATH, family), "value": "off" if want is None else str(want)},
                old=old, new=new, label="%s's own daily spending cap" % label, run_as="set_setting",
                consequence=("Paid calls to %s pause for the day once it has spent that much; the others keep "
                             "running." % label) if want is not None else
                ("%s is then held only by your daily cap, like every other provider." % label))
    if held:
        return held
    _save_settings(sc.provider_daily_delta(s, family, want))
    _tell_pages(PROVIDER_CAP_PATH)
    return "PROVIDER_CAP_SET: %s's own daily spending cap is %s now." % (label, new)


RESEARCH_RETENTION_PATH = "settings.privacy.research_retention"
_KEEP_WORDS = ("keep", "forever", "always", "off", "0", "never delete", "keep everything")


def _retention_words(days: int) -> str:
    return "kept until you delete it" if days <= 0 else "kept %d day%s" % (days, "" if days == 1 else "s")


def _research_retention(inp: dict, value: str) -> str:
    """How long finished research is kept: say it (no value), set a number of days, or keep everything. A shorter
    period removes research, so every change waits for the owner's Yes; on the Yes the commissions it covers are
    removed at once (services/research/objects.apply_retention).
    tests/unit/test_research_retention_setting.py holds each rule."""
    from agent_friday.services.research import objects as ro
    now = ro.retention_days()
    if not value:
        return ("RESEARCH_RETENTION: finished research is %s. A report Friday delivered is a page in your wiki and "
                "stays there until you delete the page." % _retention_words(now))
    low = value.lower().strip()
    if low in _KEEP_WORDS:
        want = 0
    else:
        num = low.replace("days", "").replace("day", "").strip()
        if not num.isdigit() or not 0 < int(num) <= ro.RETENTION_MAX_DAYS:
            return ("SETTING_FAIL: how long research is kept is a number of days (1 to %d), or keep."
                    % ro.RETENTION_MAX_DAYS)
        want = int(num)
    removed = len(ro.due_for_removal(want))
    # keeping more (0 is keep everything) is a power turned up: the press; keeping less waits for a Yes
    keeps_more = (want == 0 and now != 0) or (now != 0 and want > now)
    held = hold("research_retention", {"path": RESEARCH_RETENTION_PATH, "value": str(want) if want else "keep"},
                old=_retention_words(now), new=_retention_words(want), run_as="set_setting",
                consequence=("On the Yes, %d finished commission%s that ended more than %d days ago %s removed, and "
                             "the reports in your wiki stay." % (removed, "" if removed == 1 else "s", want,
                                                                  "is" if removed == 1 else "are"))
                if want else "Nothing is removed from then on.", power_on=keeps_more)
    if held:
        return held
    from agent_friday.core import _save_settings
    _save_settings({"research": {"retention_days": want}})
    _tell_pages(RESEARCH_RETENTION_PATH)
    gone = ro.apply_retention()
    return "RESEARCH_RETENTION_SET: finished research is %s now; %d commission%s removed." % (
        _retention_words(want), len(gone), "" if len(gone) == 1 else "s")


PRIORITIES_PATH = "settings.home.priorities"
_RESET_WORDS = {"recommended", "reset", "default", "defaults", "back"}


def _priorities(inp: dict, value: str) -> str:
    """settings.home.priorities by voice (NS-4.3-3): no value explains what Friday weighs; "recommended" puts the
    weights back, on the usual setting card. A single weight is changed in Settings, where every weight is shown."""
    from agent_friday.services import priority_weights as pw
    if not value:
        return "PRIORITIES: " + pw.explain()
    if value.lower() not in _RESET_WORDS:
        return ("SETTING_FAIL: by voice the priorities can be explained or put back to the recommended weights; "
                "a single weight is changed in Settings, Appearance.")
    now = pw.weights()
    if now == pw.RECOMMENDED:
        return "SETTING_UNCHANGED: the priorities already use the recommended weights."
    held = hold("priority_weights", {"path": PRIORITIES_PATH, "value": "recommended"}, old=pw.words(now),
                new="the recommended weights: " + pw.words(dict(pw.RECOMMENDED)), run_as="set_setting",
                consequence="Home's cards are then ordered the way Friday recommends.")
    if held:
        return held
    from agent_friday.core import _save_settings
    _save_settings({"priority_weights": dict(pw.RECOMMENDED)})
    _tell_pages(PRIORITIES_PATH)
    return "PRIORITIES_RESET: Home is ordered by the recommended weights again: " + pw.words(dict(pw.RECOMMENDED)) + "."


def _offer_undo(change: dict, label: str, now: str) -> None:
    """A notice with an Undo for a change applied without a card (POST /api/settings/changes/<id>/undo)."""
    try:
        import agent_friday.notifications_engine as _ne
        _ne.push(title="%s is %s in the dock" % (label, now),
                 body="Changed as you asked. Undo puts it back for %d days." % UNDO_DAYS,
                 priority="low", kind="info", source="settings", emitter="OC1",
                 dedupe_key="dock-change:%s" % change["id"],
                 target={"workspace": "settings", "tab": "appearance"},
                 actions=[{"label": "Undo", "method": "POST",
                           "url": "/api/settings/changes/%s/undo" % change["id"]}])
    except Exception as e:
        _log.debug("dock undo notice not shown: %s", e)


def tool(inp) -> str:
    """Tool handler: set exactly one Settings row by its path, as a diff the owner says Yes to. The row's own
    tool holds the change and raises the card. op=undo writes nothing: putting a setting back is a change to
    settings too, so Friday points to the row's own Undo, which is the owner's click."""
    inp = inp or {}
    _p = str(inp.get("path") or "").strip().lower().replace(" ", "_")
    if (_p == DOCK_PATH or _p.startswith(DOCK_PATH + ".")) and str(inp.get("op") or "").strip().lower() != "undo":
        return _dock(inp, _p, str(inp.get("value") if inp.get("value") is not None else "").strip())
    if _p == PROVIDER_CAP_PATH or _p.startswith(PROVIDER_CAP_PATH + "."):
        if str(inp.get("op") or "").strip().lower() == "undo":
            return ("SETTING_FAIL: a spending cap is put back by asking for the figure you want, on a card you say "
                    "Yes to; nothing has changed.")
        return _provider_cap(inp, _p, str(inp.get("value") if inp.get("value") is not None else "").strip())
    if _p == PRIORITIES_PATH and str(inp.get("op") or "").strip().lower() != "undo":
        return _priorities(inp, str(inp.get("value") if inp.get("value") is not None else "").strip())
    if _p == RESEARCH_RETENTION_PATH and str(inp.get("op") or "").strip().lower() != "undo":
        return _research_retention(inp, str(inp.get("value") if inp.get("value") is not None else "").strip())
    if str(inp.get("op") or "").strip().lower() == "undo":
        path = str(inp.get("path") or "").strip().lower().replace(" ", "_")
        if path.startswith(DOCK_PATH + "."):
            path = DOCK_PATH          # every dock change is one row's record
        row = next((r for r in reversed(_read()) if not r.get("undone") and (not path or r.get("path") == path)), None)
        if row is None:
            return "SETTING_FAIL: There is no change to undo."
        if row.get("tool") in NO_SETTINGS_UNDO:
            return "SETTING_FAIL: " + NO_SETTINGS_UNDO[row.get("tool")]
        if row.get("path") == DOCK_PATH and row.get("by") == BY_ASKING:
            # A dock change made because the owner asked is taken back the same way.
            res = undo(change_id=row.get("id"))
            return ("SETTING_UNDONE: " if res.get("ok") else "SETTING_FAIL: ") + str(res.get("text"))
        return ("SETTING_UNDO_ON_SCREEN: %s was changed to %s; the Undo beside that row in Settings puts it back "
                "to %s. Nothing has changed: Friday does not change a setting on her own word."
                % (row.get("label"), row.get("new"), row.get("old")))
    routed = _route(inp.get("path"), inp.get("value"))
    if isinstance(routed, str):
        return routed
    name, args = routed
    from agent_friday.services import agent as _ag
    handler = _ag.CLAUDE_TOOL_HANDLERS.get(name)
    if handler is None:
        return "SETTING_FAIL: that setting is not available here."
    from agent_friday.governance import action_gate
    if name not in SETTINGS_TOOLS or action_gate.classify(name, args)[0] != action_gate.INTERNAL:
        return "SETTING_FAIL: that setting is not available here."
    return str(handler(args))


# ── Where a row lives, for "take me to the wake word setting" ───────────────

#: row path -> (Settings tab id, the row's plain name, phrases that name it). Only rows that carry a
#: data-st-key on the page are listed here: a row the page cannot outline is not promised.
ROW_HOMES = {
    "settings.display.start_screen": ("appearance", "Show my day", ("show my day", "start screen", "landing screen", "my day on the start screen")),
    "settings.calls.stand_back": ("voice", "Calls", ("calls", "call mode", "stand back for calls", "standing back for calls")),
    "settings.laya.personal_learning": ("laya", "Laya learns from my corrections", ("laya learning", "personal learning", "learn from my corrections", "what laya learned")),
    "settings.accessibility.big_mode": ("voice", "Big mode", ("big mode", "large targets", "big buttons")),
    "settings.tv.memory_access": ("privacy", "What the TV may remember", ("tv memory", "tv memories", "what the tv may remember", "tv memory access")),
    "settings.hologram.window.depth_strength": ("voice", "Depth effect", ("depth effect", "depth strength", "hologram depth")),
    "settings.hologram.window.parallax_strength": ("voice", "Parallax strength", ("parallax", "parallax strength")),
    "settings.hologram.window.zoom_in_max": ("voice", "Lean in, at most", ("lean in", "zoom in")),
    "settings.hologram.window.zoom_out_max": ("voice", "Lean back, at most", ("lean back", "zoom out")),
    "settings.hologram.window.head_smoothing": ("voice", "Head smoothing", ("head smoothing",)),
    "settings.hologram.window.head_response": ("voice", "Head response", ("head response",)),
    "settings.hologram.window.holo_cues": ("voice", "Holographic cues", ("holographic cues", "holo cues")),
    "settings.hologram.window.viewing_distance_cm": ("voice", "Viewing distance", ("viewing distance",)),
    "settings.hologram.window.screen_width_cm": ("voice", "Screen width", ("screen width",)),
}


def match_row(phrase: str) -> tuple | None:
    """(path, tab, name) for the row a phrase names, by its path, its name or one of its phrases; None if none."""
    q = " ".join(str(phrase or "").lower().replace("_", " ").split())
    if not q:
        return None
    for path, (tab, name, phrases) in ROW_HOMES.items():
        if q == path or q == name.lower() or q in phrases:
            return path, tab, name
    for path, (tab, name, phrases) in ROW_HOMES.items():
        if any(p in q for p in phrases):
            return path, tab, name
    return None
