"""The owner's switch for a factuality check: off, watching (shadow) or on (act), with a recommended setting.

Build plan F1-F3 (ftv/program/reference/awesome_llm_apps_gap_audit_2026-11-29_BUILD_PLAN.md). Each check is one
decision head (services/decision_heads). Every check ships WATCHING: it reads and records, and changes nothing
anyone sees. This module is the one place a check is turned on or off, by chat or by voice (the
``set_setting`` row ``settings.laya.check.<name>``; there is no Settings page row yet), and it says what Friday
recommends and why. It is not a Laya module: Laya never promotes herself (decision_heads A4).

The rules, which are decision_heads' own:
  * ON (bolder) only by Stephen's PRESS on screen: this raises a ``laya_threshold`` card whose payload is
    exactly ``decision_heads.card_payload`` for the change and whose title is ``card_text``; a spoken or typed
    yes never approves it (approvals.SCREEN_ONLY_KINDS). The card's decision hook applies it, once.
  * WATCHING from ON, and OFF, are stricter, but Friday still never changes a setting on her own word: asked
    by a model (the tool), they go through ``setting_proposals.hold`` like every other settings tool, one card
    waiting for the owner's Yes, and are carried out only on that Yes, recorded as ``owner:setting_card``.
    Back to shipped is ``undo``; off is ``tighten``. OFF back to WATCHING is bolder: a press, like ON.
  * The actor is always said truthfully; nothing here defaults to the owner.
"""
from __future__ import annotations

import logging
from typing import Dict, Optional

_log = logging.getLogger("friday.head_switch")

#: The owner's words for a head's modes.
WORDS = {"off": "off", "watch": "shadow", "watching": "shadow", "shadow": "shadow", "on": "act", "act": "act"}
SAID = {"off": "off", "shadow": "watching (it records, and changes nothing you see)", "act": "on"}

#: check name -> the head, the plain label, what ON does, the recommended mode and why.
CHECKS: Dict[str, dict] = {
    "library_evidence": {
        "head": "evidence.sufficient",
        "label": "Check the Library's evidence before answering",
        "on_does": ("When the passages found for a Library question don't answer it, Friday searches once more "
                    "with just its key words, adds what that finds, and says plainly if she still couldn't find it. "
                    "The Library's own Answer button then refuses instead of writing from weak passages, and an "
                    "answer whose quoted words are not in the passage it cites gets a line saying so. She never "
                    "removes a passage or a word, and never searches the web for this."),
        "recommended": "act",
        "why": ("Recommended: on. On the bench, 96% of Library passages this check marks 'search more' did not "
                "fully answer the question (77% on reworded questions), and the only thing it can do is add one "
                "more search and an honest 'I couldn't find that'. Conversation memory stays watching: the check "
                "was fitted on Library passages, not past chats."),
    },
    "citation_support": {
        "head": "evidence.supports",
        "label": "Say when a cited source doesn't seem to back its sentence",
        "on_does": ("After a chat reply that cites a web page or a Library passage, Friday checks each cited "
                    "sentence against the passage it cites and, when one doesn't seem to say it, adds one line "
                    "asking you to check. The reply's words and its footnotes are never changed."),
        "recommended": "shadow",
        "why": ("Recommended: watching. This check's scoring was fitted for questions against passages, not for "
                "claims against their sources, so for now it only records what it would have flagged. Turn it on "
                "if you want the line anyway; refit it from what it records before relying on it."),
    },
}

PATH_PREFIX = "settings.laya.check."


def check_of(name: str) -> Optional[dict]:
    return CHECKS.get(str(name or "").strip().lower().replace(" ", "_").replace("-", "_"))


def _dh():
    from agent_friday.services import decision_heads
    return decision_heads


def current(name: str) -> str:
    c = check_of(name)
    if not c:
        return "off"
    eff = _dh().effective(c["head"])
    return str((eff or {}).get("mode") or "off")


def rows() -> list:
    """One row per check for Settings and voice: mode in force, the recommended mode, and why."""
    out = []
    for name, c in CHECKS.items():
        out.append({"check": name, "path": PATH_PREFIX + name, "head": c["head"], "label": c["label"],
                    "mode": current(name), "recommended": c["recommended"], "recommended_label": "Recommended",
                    "why": c["why"], "on_does": c["on_does"]})
    return out


def _clear_head_caches() -> None:
    for mod in ("evidence_heads", "citation_heads"):
        try:
            m = __import__("agent_friday.services." + mod, fromlist=["clear_cache"])
            getattr(m, "clear_cache", lambda: None)()
        except Exception:  # noqa: BLE001
            pass


def request_on(name: str) -> dict:
    """Raise the screen-only card that would turn a check on. Nothing changes until it is pressed."""
    c = check_of(name)
    if not c:
        return {"ok": False, "text": "There is no check called %r." % name}
    dh = _dh()
    hid = c["head"]
    cur = dh.effective(hid)
    if cur is None:
        return {"ok": False, "text": "That check is not usable in this build."}
    if cur.get("mode") == "act":
        return {"ok": True, "text": "%s is already on." % c["label"]}
    change = {"mode": "act", "thresholds": dict(cur["thresholds"])}
    title, desc = dh.card_text(hid, change=change)
    from agent_friday.services import approvals
    rec = approvals.create_approval(
        kind=dh.APPROVAL_KIND, subject_type="decision_head", subject_id=hid, title=title, force_gate=True,
        description="%s %s %s" % (c["on_does"], c["why"], desc),
        action_description="turn on the %s check" % hid, action_class="internal",
        payload=dh.card_payload(hid, change=change), requested_by="owner")
    return {"ok": True, "approval_id": rec.get("approval_id"), "status": rec.get("status"),
            "text": ("SETTING_NEEDS_PRESS: a card to turn on '%s' is on your screen. Only a press there turns it "
                     "on; nothing has changed yet." % c["label"])}


def _request_back(c: dict) -> dict:
    """The card that puts a check back to how it shipped (watching) when that is bolder than now (from off)."""
    dh = _dh()
    hid = c["head"]
    title, desc = dh.card_text(hid, undo=True)
    from agent_friday.services import approvals
    rec = approvals.create_approval(
        kind=dh.APPROVAL_KIND, subject_type="decision_head", subject_id=hid, title=title, force_gate=True,
        description="%s Watching records what the check would do and changes nothing you see. %s" % (c["label"], desc),
        action_description="put the %s check back to watching" % hid, action_class="internal",
        payload=dh.card_payload(hid, undo=True), requested_by="owner")
    return {"ok": True, "approval_id": rec.get("approval_id"), "status": rec.get("status"),
            "text": ("SETTING_NEEDS_PRESS: a card to put '%s' back to watching is on your screen. Only a press there "
                     "changes it." % c["label"])}


def set_mode(name: str, word: str, *, actor: str) -> dict:
    """Turn a check on (raises the press card), to watching, or off. ``actor`` is who asks: ``"model"`` for a tool
    call, whose stricter change waits for the owner's Yes on a setting card; an ``owner...`` actor only for a path
    the owner took themselves."""
    c = check_of(name)
    if not c:
        return {"ok": False, "text": "There is no check called %r. The checks: %s." % (name, ", ".join(CHECKS))}
    want = WORDS.get(str(word or "").strip().lower())
    if want is None:
        return {"ok": False, "text": "Say on, watching or off."}
    have = current(name)
    if want == have:
        return {"ok": True, "text": "%s is already %s." % (c["label"], SAID[have])}
    if want == "act":
        return request_on(name)
    dh = _dh()
    hid = c["head"]
    if have in dh.MODES and dh.MODES.index(want) > dh.MODES.index(have):
        return _request_back(c)                      # off -> watching is bolder: a press, like on
    if not str(actor or "").startswith("owner"):
        from agent_friday.services import setting_proposals as sp
        then = ("record what it would do and change nothing you see" if want == "shadow" else "do nothing at all")
        held = sp.hold("laya_check", {"action": "set", "check": name, "mode": str(word)},
                       old=SAID[have], new=SAID[want], label="the check '%s'" % c["label"],
                       consequence="It would then %s." % then)
        if held:
            return {"ok": False, "text": held}
        actor = "owner:setting_card"                 # carried out on the owner's approved setting card
    try:
        eff = dh.effective(hid) or {}
        if eff.get("source") == "override":
            dh.undo(hid, actor=actor)                # back to shipped (watching): stricter, no card
        if want == "off" and current(name) != "off":
            dh.tighten(hid, {"mode": "off"}, actor=actor, reason="the owner turned the check off")
    except dh.HeadChangeRefused as e:
        return {"ok": False, "text": "Not changed: %s." % e}
    _clear_head_caches()
    return {"ok": True, "text": "Done. %s is now %s." % (c["label"], SAID[current(name)])}


def _on_decision(record: dict) -> None:
    """A pressed card for one of these checks: apply it, once. Anything else is not ours."""
    p = (record or {}).get("payload") or {}
    dh = _dh()
    if record.get("kind") != dh.APPROVAL_KIND or p.get("origin") != dh.CARD_ORIGIN:
        return
    hid = p.get("decision_head")
    if hid not in {c["head"] for c in CHECKS.values()}:
        return
    if str(record.get("status") or "").lower() != "approved" or record.get("decided_by") != dh.PRESS:
        return
    try:
        if p.get("undo"):
            dh.undo(hid, actor="owner:ui", card_id=record.get("approval_id"))
        else:
            dh.apply_owner_change(hid, p.get("change") or {}, card_id=record.get("approval_id"),
                                  reason="the owner turned the check on")
        _clear_head_caches()
    except Exception as e:  # noqa: BLE001
        _log.warning("check card %s was not applied: %s", record.get("approval_id"), e)


def register_hooks() -> None:
    from agent_friday.services import approvals
    dh = _dh()
    hooks = getattr(approvals, "_HOOKS", {}).get(dh.APPROVAL_KIND, [])
    if _on_decision not in hooks:
        approvals.register_decision_hook(dh.APPROVAL_KIND, _on_decision)


# ── the tool (reached by voice through set_setting) ─────────────────────────

def _tool_laya_check(inp) -> str:
    inp = inp if isinstance(inp, dict) else {}
    action = str(inp.get("action") or "status").strip().lower()
    name = str(inp.get("check") or "").strip()
    if action == "status" or not inp.get("mode"):
        key = name.lower().replace(" ", "_").replace("-", "_")
        rs = [r for r in rows() if r["check"] == key] or rows()
        return " ".join("%s: %s. %s" % (r["label"], SAID.get(r["mode"], r["mode"]), r["why"]) for r in rs)
    return set_mode(name, str(inp.get("mode") or ""), actor="model")["text"]


TOOLS = [
    {"name": "laya_check",
     "description": ("Friday's factuality checks (Library evidence; citation support). action=status says each check's setting "
                     "and the recommended one; action=set with check and mode on|watching|off changes it. "
                     "On raises a card only a press on screen approves."),
     "input_schema": {"type": "object", "properties": {
         "action": {"type": "string", "enum": ["status", "set"]},
         "check": {"type": "string", "enum": sorted(CHECKS)},
         "mode": {"type": "string", "enum": ["on", "watching", "off"]}},
         "required": ["action"]}},
]
RINGS = {"laya_check": 1}
HANDLERS = {"laya_check": _tool_laya_check}


def register(claude_tools, handlers, rings):
    known = {t["name"] for t in claude_tools}
    for t in TOOLS:
        if t["name"] not in known:
            claude_tools.append(t)
    handlers.update(HANDLERS)
    rings.update(RINGS)
    register_hooks()
