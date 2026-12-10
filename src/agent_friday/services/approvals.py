"""
Agent Friday — General Approval Queue
FutureSpeak.AI · Asimov's Mind

V6_WHOLENESS_SPEC.md §4 Phase 5 / AUTONOMY_SPEC.md §8 (A3, item 4). The human
gate every autonomy phase routes gated actions through. Generalizes the
existing wiki propose/apply pattern (services/wiki_engine.py's
_propose_wiki_update/_apply_wiki_proposal) into a subject-agnostic queue any
subsystem can create cards on — goals.py is the first caller, A4 (remote
approvals over a channel) and A5/A6 extend this file rather than replacing it.

Q3 policy table (AUTONOMY_SPEC §4)
-----------------------------------
"Which goal-action classes require human approval by default? Outward/
irreversible + any spend + any external message all gated by default;
internal research/drafting auto-proceeds with a receipt." Encoded here as
POLICY_TABLE_DEFAULTS, a small {policy_class: {gated, expires_seconds}} table,
overridable per-class via settings.approvals_policy (see core.DEFAULT_SETTINGS
— a strictly-additive entry; _load_settings_raw() silently drops any settings
key NOT present in DEFAULT_SETTINGS, so this override key has a real home
there, not just a hopeful settings.get() default).

The gate/no-gate DECISION for a hard-classified action is never reimplemented
here — it is delegated to dissent_gate.classify_severity(), which already
encodes exactly this Q3 action-class heuristic (outward/irreversible/spend
markers, with a leading drafting/research verb always downgrading to soft
regardless of vocabulary overlap). This module adds only a small, cosmetic
sub-label (which Q3 bucket a "hard" action reads as, for the approval card's
display) via _label_hard_class — never a second, competing enforcement path.

Q6 / dissent
------------
check_dissent() (services/dissent_gate.py, A2) is called for EVERY approval
card created here (gated or not) and its output is attached verbatim under
the "dissent" key — "Attach dissent_gate.check_dissent() output to each
approval card" per AUTONOMY_SPEC A3. A Law-1 (harm) hit from that check
overrides any Q3 classification: the card is created with status "blocked",
which decide() refuses to move — Law-1 is a floor, not a human-overridable
gate, mirroring dissent_gate's own invariant.

Lifecycle
---------
pending -> approved | denied | expired      (decide() / expire_stale())
        (never re-opened; a subject that needs to try again gets a NEW
         subject_id/kind, e.g. goals.py's "...:escalation" suffix)
auto_approved / blocked                      (terminal from creation)

`consumed` marks a just-approved card as "the caller has acted on this
approval once" — gate_action() reports "approved" only the FIRST time it
observes a freshly-approved card, and "auto_approved" on any later look
(idempotent: calling gate_action again for the same subject after acting on
it once must not re-trigger the caller's resume path).

`expiry_paused` defaults False and is never set True by this phase — it
exists so Phase A4 (channel-delivered approvals) can pause an approval's
expiry clock while the owner's channel is unreachable, per AUTONOMY_SPEC §6
S5, without a schema migration.

Storage: ~/.friday/approvals.json (single JSON array, mirrors
services/scheduler.py's schedules.json store shape/locking style).

Design rules (consistent with the rest of the codebase):
  * Leaf-ish module — only stdlib + core._load_settings at module level;
    dissent_gate / interest_model / notifications_engine are lazy, in-
    function imports so a missing sibling service degrades gracefully rather
    than blocking import.
  * Never raises to the caller from the read paths; write paths that hit a
    genuine programming error (bad `decision` value) raise ValueError
    deliberately — that is a caller bug, not a runtime condition to swallow.
"""
from __future__ import annotations

import json
import logging
import threading
import time
import uuid
from typing import Any, Callable, Dict, List, Optional

from agent_friday.core import _load_settings
from agent_friday.paths import friday_home

_log = logging.getLogger("friday.approvals")

# Friday's state root. Resolved centrally so FRIDAY_HOME redirects this
# module along with everything else (see agent_friday/paths.py).
FRIDAY_DIR = friday_home()
APPROVALS_FILE = FRIDAY_DIR / "approvals.json"

_LOCK = threading.RLock()


def _new_approval_id() -> str:
    """A fresh card id: ``appr_`` and ten hex characters, never ten digits.

    The id travels to cloud models inside tool results ("ONE card (appr_...)",
    "SEAT_NEEDS_YES:appr_..."), and every outbound message goes through the PII
    scrub (core._scrub_pii). Ten digits starting 2-9 read there as a US phone
    number (core._PHONE_RE), so an all-digit suffix would reach the model as a
    ``[PII:phone:...]`` placeholder instead of the card's id."""
    while True:
        suffix = uuid.uuid4().hex[:10]
        if not suffix.isdigit():
            return "appr_" + suffix

STATUSES = ("pending", "auto_approved", "approved", "denied", "expired", "blocked")
TERMINAL_STATUSES = ("auto_approved", "approved", "denied", "expired", "blocked")

DEFAULT_EXPIRES_SECONDS = 86400  # 24h — Q3 default gate expiry

#: Card kinds that only the owner's click on screen may APPROVE, mapped to the
#: `decided_by` values that click carries. Any other surface (voice, a text
#: message, a chat reply, Friday herself) may still decline one; its approve is
#: refused and the card stays pending. A file-access card is one: a spoken
#: "yes" must never be what lets a file's contents reach a cloud model. The
#: bare "owner" label is NOT a click: it is the default of every in-process
#: caller, so only the explicit "owner:ui" the page sends counts.
#: Who may APPROVE a card Laya raised herself (payload.origin == "laya_safe_write"): the Approve button on the
#: screen, or the owner's voice through the sealed-line and naming rules (local_context.decide_by_voice). Not a text
#: message, not a typed reply, not any other channel; declining is open to every channel.
LAYA_CARD_APPROVERS = frozenset({"owner:ui", "owner:/voice/"})

#: Who may APPROVE a search card (payload.public_query, privacy/public_query): only the Send button on the
#: screen, where the owner sees the exact text that would go out. Not voice, not a text message, not a chat
#: reply, not a batch; declining is open to every channel.
PUBLIC_QUERY_CARD_APPROVERS = frozenset({"owner:ui"})


def _is_public_query_card(rec: Dict[str, Any]) -> bool:
    return isinstance((rec.get("payload") or {}).get("public_query"), dict)


#: Who may APPROVE a setting card that turns one of Friday's powers on (payload.power_on,
#: services/setting_proposals; Stephen's PF-28 "off by voice, on only by your tap"): only the Approve press on
#: this PC's own screen. Not voice, not a typed or texted yes; declining is open to every channel.
POWER_ON_CARD_APPROVERS = frozenset({"owner:ui"})


def _is_power_on_card(rec: Dict[str, Any]) -> bool:
    return (rec.get("payload") or {}).get("power_on") is True


#: Cards whose title and description repeat what the action would carry (a path, an address, an event
#: and its guests, a task's text). Their notices, and a text message offering them, name only the tool;
#: the full words stay on the card in the app.
PRIVATE_DETAIL_KINDS = frozenset({"tool_confirm", "seat_handoff",
                                  # Website task cards carry the values to type, or a
                                  # question written after reading a page: never in a notice.
                                  "web_task_plan", "web_task_plan_new_sites", "web_task_question",
                                  # The first action (services/first_action) names a contact from
                                  # the owner's mail: on Friday's page only.
                                  "first_action"})


def notice_title(rec: Dict[str, Any]) -> str:
    """The words a card's tray notice or text-message offer may carry: for a card that repeats the
    action's details, a generic line naming only the tool; otherwise the card's own title."""
    rec = rec or {}
    if rec.get("kind") in PRIVATE_DETAIL_KINDS:
        if rec.get("kind") == "seat_handoff":
            tool = "switch_seat"
        else:
            tool = str((rec.get("payload") or {}).get("tool") or "").strip() or "an action"
        return "Friday needs your approval for %s" % tool
    return str(rec.get("title") or "")


_WAITING_WHAT = (
    (("calendar", "event", "meeting"), "a calendar change"),
    (("task",), "a task change"),
    (("mail", "gmail", "email"), "an email"),
    (("sms", "text_message", "phone", "external_message", "message"), "a message or call"),
    (("file", "folder", "path", "library", "pdf"), "a file action"),
    (("mcp", "connector", "add-on", "addon"), "an add-on"),
    (("memory",), "something to remember"),
)
WAITING_NOTICE_BODY = "Open Friday to see what it would do, and to approve or decline it."


def waiting_notice_title(rec: Dict[str, Any]) -> str:
    """The title of a waiting card's notice in the tray (owner ruling 5, 2026-10-28): a
    generic line by kind, never the card's own title, which can name an event, a task,
    a person or a file. The card itself keeps its words, on the screen."""
    rec = rec or {}
    if rec.get("kind") in PRIVATE_DETAIL_KINDS:
        return notice_title(rec)            # already generic: names only the tool
    payload = rec.get("payload") or {}
    key = " ".join(str(x or "") for x in (payload.get("tool"), payload.get("handler"),
                                          rec.get("kind"), rec.get("subject_type"))).lower()
    for words, what in _WAITING_WHAT:
        if any(w in key for w in words):
            return "Friday needs your approval for %s" % what
    return "Friday needs your approval for an action"


def notice_body(rec: Dict[str, Any]) -> str:
    """A notice's body: for a card that repeats the action's details, where to decide it, nothing more."""
    rec = rec or {}
    if rec.get("kind") in PRIVATE_DETAIL_KINDS:
        return "Open Friday to see what it would do, and to approve or decline it."
    return str(rec.get("description") or rec.get("action_description") or "")

SCREEN_ONLY_KINDS: Dict[str, frozenset] = {
    # A website task's plan that adds a site to the owner's list
    # (services/web_tasks): widening what Friday may do is a press on screen.
    "web_task_plan_new_sites": frozenset({"owner:ui"}),
    # Any website task plan: a press on screen. Never a typed "yes" in chat, a
    # text reply or a label claimed in a request, which would approve a plan
    # whose goal, sites and values were not seen. (Voice can read the card;
    # a server-granted spoken approval is a later phase.)
    "web_task_plan": frozenset({"owner:ui"}),
    "file_grant_request": frozenset({"owner:ui"}),
    # Running an add-on (connector server) outside Windows' isolated mode when its
    # program cannot run isolated (A25, services/connector_isolation): full access to
    # the owner's account, so only a press on this PC's own screen.
    "connector_runtime_blocked": frozenset({"owner:ui"}),
    "file_access_reset": frozenset({"owner:ui"}),
    # The first governed action of onboarding (services/first_action, amendment A27): the owner's
    # own press on this PC, never a spoken or typed yes.
    "first_action": frozenset({"owner:ui"}),
    # Library changes Friday proposes (services/library/cards.py): the click is
    # the consent, as it is for a file grant.
    "library_add_request": frozenset({"owner:ui"}),
    "library_remove_request": frozenset({"owner:ui"}),
    # A remote add-on (MCP) server host Friday may reach (services/mcp_host_cards): the
    # server is sent what each call with its tools contains, so a press on screen only.
    "mcp_host": frozenset({"owner:ui"}),
    # A connector's tool manifests (services/tool_manifest_cards; BD-07, A30): approving adds
    # what Friday may offer the model, turning it off stops a connector, so a press on screen.
    "tool_manifest": frozenset({"owner:ui"}),
    "library_forget_request": frozenset({"owner:ui"}),
    # Loosening one of Laya's learned thresholds (services/laya_personal_fit, swot spec
    # decision 15): only the owner, per head, by a click on the report card. A spoken "yes"
    # can never be the owner token that lets learning act on less than the shipped value.
    "laya_threshold": frozenset({"owner:ui"}),
    # Wiping everything Laya learned (services/laya_personal_fit): irreversible, so a click on the
    # screen only; the spoken phrase opens the report card, never the deletion.
    "laya_wipe_request": frozenset({"owner:ui"}),
    # Starting the raw-record hold list fresh (services/locks): it lets lines
    # of mail archives and statements reach a cloud model again, so a click
    # on the card on screen only (owner decision O7).
    "raw_holds_reset": frozenset({"owner:ui"}),
    # A change to how Friday works, tested on practice tasks old way against
    # new (services/trials): only the owner's click on
    # the card decides, so a voice or typed "yes" can never adopt one. The
    # same for a learned heuristic's add/remove card (services/learning_loop).
    "instruction_trial": frozenset({"owner:ui"}),
    "learning_skill_change": frozenset({"owner:ui"}),
    # Retiring a learned lesson or skill (services/lesson_records): it archives
    # something the owner relies on, so a click on the card only.
    "lesson_retire": frozenset({"owner:ui"}),
    # Installing a skill from a package (services/skill_import_review): it
    # changes what Friday does whenever its triggers match, so a press on the
    # card that shows its procedure, triggers and tools, and nothing else.
    "skill_import": frozenset({"owner:ui"}),
    # Pairing a TV or other device with Friday (tv_gateway/pairing): the owner
    # compares six digits on both screens and presses here. The device itself,
    # voice and chat can never pair one.
    "device_pair": frozenset({"owner:ui"}),
    # Widening what a paired device may do (one right per card: Friday as the TV's
    # brain; Studio jobs that spend on this PC's providers). Narrowing needs no card.
    "device_right": frozenset({"owner:ui"}),
    # Keeping a paired device for 30 more days (services/device_pairing.reconfirm): the owner's press at the PC.
    "device_reconfirm": frozenset({"owner:ui"}),
}


# ═══════════════════════════════════════════════════════════════════════════
#  Q3 POLICY TABLE
# ═══════════════════════════════════════════════════════════════════════════

POLICY_TABLE_DEFAULTS: Dict[str, Dict[str, Any]] = {
    "outward":          {"gated": True,  "expires_seconds": DEFAULT_EXPIRES_SECONDS},
    "irreversible":      {"gated": True,  "expires_seconds": DEFAULT_EXPIRES_SECONDS},
    "spend":            {"gated": True,  "expires_seconds": DEFAULT_EXPIRES_SECONDS},
    "external_message": {"gated": True,  "expires_seconds": DEFAULT_EXPIRES_SECONDS},
    "internal":         {"gated": False, "expires_seconds": None},
}


def effective_policy_table() -> Dict[str, Dict[str, Any]]:
    """POLICY_TABLE_DEFAULTS overlaid with settings.approvals_policy per-class
    overrides (gated / expires_seconds only — the class names themselves are
    fixed). Never raises; a malformed settings blob is ignored, defaults win."""
    table = {k: dict(v) for k, v in POLICY_TABLE_DEFAULTS.items()}
    try:
        overrides = (_load_settings() or {}).get("approvals_policy") or {}
        if isinstance(overrides, dict):
            for cls, patch in overrides.items():
                if cls in table and isinstance(patch, dict):
                    for key in ("gated", "expires_seconds"):
                        if key in patch:
                            table[cls][key] = patch[key]
    except Exception as e:
        _log.debug("approvals_policy settings override unavailable: %s", e)
    return table


_SPEND_LABEL = ("buy ", "purchase", "pay ", "spend", "transfer", "order ",
                "subscribe", "donate", "checkout", "charge my", "invest", "sell ")
_IRREVERSIBLE_LABEL = ("delete", "remove", "wipe", "erase", "permanent",
                       "uninstall", "overwrite", "cancel my", "deactivate",
                       "format ")
_EXTERNAL_MESSAGE_LABEL = ("email", "message", "text ", "dm ", "call ",
                           "phone ", "reply to", "contact ")
_OUTWARD_LABEL = ("send", "post ", "publish", "tweet", "share", "announce",
                  "upload", "submit")


def _label_hard_class(action_description: str) -> str:
    """Best-effort DISPLAY label for which Q3 bucket a hard-classified action
    falls into. Purely cosmetic — see module docstring. Falls back to the
    generic "outward" bucket when nothing more specific matches (still
    gated; only the label is approximate)."""
    low = (action_description or "").lower()
    if any(m in low for m in _SPEND_LABEL):
        return "spend"
    if any(m in low for m in _IRREVERSIBLE_LABEL):
        return "irreversible"
    if any(m in low for m in _EXTERNAL_MESSAGE_LABEL):
        return "external_message"
    return "outward"


def classify(action_description: str, *, action_class: Optional[str] = None) -> Dict[str, Any]:
    """Q3 classification. Returns {"policy_class", "gated", "expires_seconds"}.

    The enforcement decision (gated vs not) comes from
    dissent_gate.classify_severity() when action_class isn't given explicitly
    — see module docstring for why that's the single source of truth rather
    than a second keyword scan. On any failure to reach dissent_gate, this
    FAILS CLOSED (treats the action as "outward"/gated) rather than silently
    letting an unclassifiable action auto-proceed."""
    table = effective_policy_table()
    # Whether the union gate's second opinion answered: "answered", "missing"
    # (it fell back to its keyword half), or None when no union decided. A
    # caller whose rule needs both opinions reads this; the verdict does not.
    second_opinion = None
    union_detail = {}
    if action_class and action_class in table:
        cls = action_class
    else:
        # Routed through services/decisions so every gate decision is written
        # down. The VERDICT IS UNCHANGED: the `keyword` backend delegates to
        # dissent_gate.classify_severity and _label_hard_class verbatim, and
        # `keyword` is the default until something is measured to beat it.
        #
        # This existed as an unrecorded substring scan for months, which is
        # why nobody can say how often it is right — including on the action
        # that sends mail as the user. decide() logs question, state, answer
        # and method to ~/.friday/decisions.jsonl.
        #
        # Still fails closed. decide() falls back to the keyword backend on
        # any backend error, and the except here catches the case where the
        # decisions module itself is unavailable.
        try:
            from agent_friday.services import decisions as _dec
            dec = _dec.decide("policy_class", action_description,
                              context={"caller": "approvals.classify"})
            cls = dec.answer
            _det = getattr(dec, "detail", None) or {}
            second_opinion = {"or": "answered", "keyword-only": "missing"}.get(
                _det.get("union"))
            # What each half of a union said, for a caller with a finer rule
            # than gated/not (action_gate's observe policy for reads).
            union_detail = {"keyword": _det.get("keyword") or cls,
                            "laya": _det.get("laya"), "also": _det.get("also") or {}}
        except Exception as e:
            _log.warning("decision seam unavailable (%s) — failing closed "
                         "(treating as gated)", e)
            cls = "outward"
    policy = table.get(cls) or table["outward"]
    return {"policy_class": cls, "gated": bool(policy.get("gated")),
            "expires_seconds": policy.get("expires_seconds"),
            "second_opinion": second_opinion, "union": union_detail}


# ═══════════════════════════════════════════════════════════════════════════
#  STORE — ~/.friday/approvals.json (mirrors scheduler.py's schedules.json)
# ═══════════════════════════════════════════════════════════════════════════

#: Cards raised off the record, in full, by id. Only their receipt fields reach
#: approvals.json (services/off_record); the card itself lives in memory, so
#: after a restart a pending one can no longer run and reads as expired.
_OFF_RECORD_CARDS: Dict[str, dict] = {}
_RECEIPT_KEYS = ("approval_id", "kind", "subject_type", "policy_class", "gated",
                 "status", "consumed", "created_at", "expires_at", "decided_at",
                 "decided_by", "decided_source", "decided_check", "used_at", "off_record",
                 "policy_version", "decided_policy_version",
                 "action_fingerprint", "decided_device", "withdrawn")


def _policy_version_id() -> Optional[str]:
    """The governing policy version now (services/policy_version, NS-30.19-1):
    stamped on a card when it is raised and when it is decided. Records only;
    no decision here reads it. Never raises."""
    try:
        from agent_friday.services import policy_version as _pv
        return _pv.current_id()
    except Exception:  # noqa: BLE001
        return None


# ── The record's own identity, its lifecycle and who decided it, from where (NS-30.11-1) ─────────

def _action_fp(rec: Dict[str, Any]) -> str:
    """What the card authorises, as one digest: its kind, subject and payload, in the form the
    store keeps them (so a value that changes shape on disk, an int key or a tuple, digests the
    same). Written when the card is made, and again when this module itself changes the payload.
    A card whose payload no longer matches was changed outside this module (a bug, a stray edit):
    it is never spent. This is a consistency check, not a seal: someone who can edit Friday's
    folder can also rewrite the digest; the signed action ledger is what records each decision."""
    import hashlib
    try:
        body = json.loads(json.dumps({"k": rec.get("kind"), "t": rec.get("subject_type"),
                                      "s": rec.get("subject_id"), "p": rec.get("payload") or {}},
                                     default=str))
        blob = json.dumps(body, sort_keys=True)
    except Exception:
        blob = repr((rec.get("kind"), rec.get("subject_type"), rec.get("subject_id")))
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()[:32]


def fingerprint_holds(rec: Dict[str, Any]) -> bool:
    """The card is what it was when it was made (or it predates the fingerprint)."""
    fp = (rec or {}).get("action_fingerprint")
    return not fp or fp == _action_fp(rec)


# ── Approval tokens (NS-18.6-1) ──────────────────────────────────────────────────────────────────
# A card is a token for one action, and two HMACs with the governance key make it one that only
# this module can mint:
#   card_seal      written when the card is raised: what the owner is shown (title, description,
#                  action text) and what it authorises (the fingerprint of kind, subject and
#                  payload), for which principal. An approval is refused for a card whose card seal
#                  does not hold, so a pending card cannot be swapped under the owner's eyes.
#   approval_seal  written by this module's approve paths only (decide, a pre-approval, an in-module
#                  _patch/_upsert to approved): the card seal's fields plus approved, who decided
#                  and from where. Nothing spends a card whose approval seal does not hold, so a
#                  card set to approved in the file is never run.
# Spending is one-time twice over: the card is marked used, and the spend is a durable entry in the
# signed action ledger (approval_spent; a revocation is approval_revoked) that a restored older
# approvals.json cannot undo. The approval seal is removed when the card is spent or revoked.

_CARD_FIELDS = ("approval_id", "kind", "subject_type", "subject_id", "title", "description",
                "action_description")
_SEAL_FIELDS = _CARD_FIELDS + ("status", "decided_by", "decided_source", "pre_approved")
_CARD_TAG = b"agent-friday/approval-card/v1\0"
_SEAL_TAG = b"agent-friday/approval/v1\0"
#: The governance key, read once a minute at most (each read is an OS keychain call), and the reader it
#: came from. A key is reused only while that reader is still the one in place: a key from a reader
#: swapped since (a test's synthetic key) must not seal a card and then run out before the spend reads
#: another (b80; tests/unit/test_approval_seal_key_cache.py). In the app the reader never changes.
_KEY_CACHE: Dict[str, Any] = {"key": None, "at": 0.0}


def _seal_key() -> bytes:
    from agent_friday.governance import proof_of_integrity as _poi
    reader = _poi.get_governance_key
    now = time.monotonic()
    if _KEY_CACHE["key"] and _KEY_CACHE.get("reader") is reader and now - _KEY_CACHE["at"] < 60:
        return _KEY_CACHE["key"]
    key = reader()
    if not key:
        raise RuntimeError("governance key unavailable")
    _KEY_CACHE.update(key=key, at=now, reader=reader)
    return key


def _mac(tag: bytes, rec: Dict[str, Any], fields, key: Optional[bytes]) -> str:
    import hashlib
    import hmac as _hm
    body = {k: rec.get(k) for k in fields}
    body["principal"] = rec.get("principal") or "owner"
    body["fp"] = _action_fp(rec)
    blob = json.dumps(body, sort_keys=True, default=str).encode("utf-8")
    return _hm.new(key or _seal_key(), tag + blob, hashlib.sha256).hexdigest()


#: The seal errors already reported, so a missing key is said once and not on every card read.
_SEAL_WARNED: set = set()


def _holds(rec: Dict[str, Any], field: str, tag: bytes, fields) -> bool:
    import hmac as _hm
    try:
        seal = (rec or {}).get(field)
        return bool(seal) and _hm.compare_digest(str(seal), _mac(tag, rec, fields, None))
    except Exception as e:  # noqa: BLE001 - no key, no proof
        # Still refused. But a seal that cannot be CHECKED (a key that would not read) must not look like a
        # seal that does not MATCH: say which, once per distinct error (F2/F9).
        said = (type(e).__name__, str(e)[:200])
        if said not in _SEAL_WARNED and len(_SEAL_WARNED) < 20:
            _SEAL_WARNED.add(said)
            _log.warning("a card seal could not be checked (%s: %s); it is treated as not sealed", *said)
        return False


def _raising_principal() -> str:
    """Whose card this is: the request's principal when a page raised it, else the owner (every
    background, scheduled and chat path acts for the owner). Never raises."""
    try:
        from flask import g, has_request_context
        if has_request_context():
            return str(getattr(g, "friday_principal", None) or "owner")[:60]
    except Exception:  # noqa: BLE001
        pass
    return "owner"


def card_seal_holds(rec: Dict[str, Any]) -> bool:
    """The card is what this module raised: shown text and authorised action. Never raises."""
    return _holds(rec, "card_seal", _CARD_TAG, _CARD_FIELDS)


def seal_holds(rec: Dict[str, Any]) -> bool:
    """The approved card carries a valid approval seal for exactly what it is now. Never raises."""
    return _holds(rec, "approval_seal", _SEAL_TAG, _SEAL_FIELDS)


def _seal_card(rec: Dict[str, Any]) -> bool:
    try:
        rec["card_seal"] = _mac(_CARD_TAG, rec, _CARD_FIELDS, None)
        return True
    except Exception as e:  # noqa: BLE001 - an unsealed card cannot be approved (fail closed)
        rec.pop("card_seal", None)
        _log.warning("approval card not sealed: %s", type(e).__name__)
        return False


def _seal_approval(rec: Dict[str, Any]) -> bool:
    try:
        rec["approval_seal"] = _mac(_SEAL_TAG, rec, _SEAL_FIELDS, None)
        return True
    except Exception as e:  # noqa: BLE001 - unsealed: it cannot be spent (fail closed)
        rec.pop("approval_seal", None)
        _log.warning("approval not sealed: %s", type(e).__name__)
        return False


_SPENT_KINDS = ("approval_spent", "approval_revoked")
_CLAIM_KINDS = _SPENT_KINDS + ("approval_claimed",)


def _ledger_has(approval_id: str, kinds=_SPENT_KINDS) -> bool:
    """The ledger records this card under one of `kinds`. Raises when the ledger cannot be read
    (a strict read, archive included; a momentary sharing violation is retried like the store's own file)."""
    from agent_friday.services import action_ledger
    aid = str(approval_id)
    for attempt in range(_BUSY_RETRIES):
        try:
            rows = action_ledger.entries(list(kinds), newest_first=False, strict=True, archive=True)
            break
        except (PermissionError, action_ledger.LedgerError):
            # A strict read reports a file Windows refused for a moment as a LedgerError (its integrity check
            # fails first: "a break to review"), with no trace of the cause, so any LedgerError is tried again,
            # a few times. A real break is still there after the last try, and the read raises: not claimed.
            if attempt == _BUSY_RETRIES - 1:
                raise
            if attempt == 0:
                # verify() keeps even a failed check while no ledger file changes (up to FULL_RECHECK_S), so a
                # refusal seen while it read would answer every retry. Check the files again, once.
                try:
                    action_ledger.verify(force=True)
                except Exception:  # noqa: BLE001 - the strict read below judges
                    pass
            time.sleep(0.02 * (attempt + 1))
    return any(str((e.get("rec") or {}).get("approval") or "") == aid for e in rows)


def _claim_token(rec: Dict[str, Any], by: str) -> bool:
    """For the executor's claim: the card is a live token that nobody claimed or spent before,
    and the claim is a durable ledger entry. The seal stays: the governance checkpoint spends the
    card (spend_once) when the executor's call runs on it."""
    aid = str(rec.get("approval_id") or "")
    if not fingerprint_holds(rec) or not seal_holds(rec):
        _log.error("approval %s is not sealed for what it now says; it is not run", aid)
        return False
    try:
        if _ledger_has(aid, _CLAIM_KINDS):
            _log.error("approval %s was already claimed, spent or revoked; it is not run again", aid)
            return False
        from agent_friday.services import action_ledger
        action_ledger.append("approval_claimed", {"approval": aid, "by": str(by or "")[:40]},
                             durable=True)
    except Exception as e:  # noqa: BLE001 - no ledger, no claim
        _log.error("approval %s not claimed: the action ledger is unavailable (%s)", aid, type(e).__name__)
        return False
    return True


def _spend_token(rec: Dict[str, Any], by: str) -> bool:
    """Check the card is a live token and spend it in the ledger, durably, before anything runs.
    False (and nothing spent) when it is not sealed for what it says, was spent or revoked
    before, or the ledger cannot be read or written."""
    aid = str(rec.get("approval_id") or "")
    if not fingerprint_holds(rec) or not seal_holds(rec):
        _log.error("approval %s is not sealed for what it now says; it is not used", aid)
        return False
    try:
        if _ledger_has(aid):
            _log.error("approval %s was already spent or revoked; it is not used again", aid)
            return False
        from agent_friday.services import action_ledger
        action_ledger.append("approval_spent", {"approval": aid, "by": str(by or "")[:40]},
                             durable=True)
    except Exception as e:  # noqa: BLE001 - no ledger, no spend
        _log.error("approval %s not spent: the action ledger is unavailable (%s)", aid, type(e).__name__)
        return False
    rec.pop("approval_seal", None)
    return True


#: Where a decision was made, from its channel (decided_source).
_DEVICE_OF_SOURCE = {"desktop_press": "this_pc", "typed": "this_pc", "voice": "this_pc",
                     "chat": "this_pc", "owner": "this_pc", "page_on_this_pc": "this_pc",
                     "local_program": "this_pc", "in_process": "friday",
                     "page_not_on_this_pc": "another_device", "page_without_desk_key": "another_device",
                     "text_message": "owner_phone", "sms": "owner_phone", "text": "owner_phone",
                     "google_tasks_tick": "google_tasks", "standing_grant": "pre_approved_in_settings",
                     "auto_policy": "policy", "law1_block": "policy", "system": "friday",
                     "device_signed": "owner_device", "device": "owner_device"}


def decided_device(source: Optional[str]) -> str:
    return _DEVICE_OF_SOURCE.get(str(source or ""), str(source or "unknown"))


def lifecycle(rec: Dict[str, Any]) -> str:
    """pending | approved | consumed | denied | expired | revoked | blocked | auto_approved: one word
    for where a card stands. Revoked: an approval taken back unused (the owner revoked Friday's
    authority); consumed: its one action was spent."""
    rec = rec or {}
    st = str(rec.get("status") or "")
    if rec.get("withdrawn"):
        return "revoked"
    if st in ("approved", "auto_approved") and rec.get("consumed"):
        return "consumed"
    return st or "pending"


def _disk_view(record: dict) -> dict:
    if not record.get("off_record"):
        return record
    _OFF_RECORD_CARDS[record["approval_id"]] = record
    return {k: record.get(k) for k in _RECEIPT_KEYS if k in record}


#: A Windows read or replace can meet the file mid-replace (another thread, an
#: indexer, antivirus) and get a sharing violation for a moment.
_BUSY_RETRIES = 6


def _read_store() -> List[dict]:
    # A store that is there but busy is retried, never read as empty: an empty
    # read followed by a write would drop every card in it.
    for attempt in range(_BUSY_RETRIES):
        try:
            data = json.loads(APPROVALS_FILE.read_text(encoding="utf-8"))
            break
        except FileNotFoundError:
            return []
        except PermissionError:
            if attempt == _BUSY_RETRIES - 1:
                raise
            time.sleep(0.02 * (attempt + 1))
        except Exception:
            return []
    if isinstance(data, dict):
        data = data.get("approvals", [])
    data = data if isinstance(data, list) else []
    out = []
    for r in data:
        if isinstance(r, dict) and r.get("off_record"):
            full = _OFF_RECORD_CARDS.get(r.get("approval_id"))
            if full is not None:
                r = dict(full)
            elif r.get("status") == "pending":
                r = dict(r, status="expired")
        out.append(r)
    return out


def _write_store(records: List[dict]) -> None:
    try:
        FRIDAY_DIR.mkdir(parents=True, exist_ok=True)
        tmp = APPROVALS_FILE.with_suffix(".json.tmp")
        records = [_disk_view(r) if isinstance(r, dict) else r for r in records]
        tmp.write_text(json.dumps(records, indent=2, default=str), encoding="utf-8")
        for attempt in range(_BUSY_RETRIES):
            try:
                tmp.replace(APPROVALS_FILE)
                break
            except PermissionError:
                if attempt == _BUSY_RETRIES - 1:
                    raise
                time.sleep(0.02 * (attempt + 1))
    except Exception as e:
        _log.error("approvals store write FAILED: %s", e)


def _upsert(record: dict) -> dict:
    """Write one card as given. This is an in-module call (the store file itself is never read
    back into it), so a card given here without seals is sealed as given: its card seal, and
    its approval seal when it is approved and unspent."""
    if isinstance(record, dict) and not record.get("card_seal"):
        _seal_card(record)
    if isinstance(record, dict) and record.get("status") == "approved" \
            and not record.get("consumed") and not record.get("approval_seal"):
        _seal_approval(record)
    with _LOCK:
        recs = _read_store()
        for i, r in enumerate(recs):
            if r.get("approval_id") == record["approval_id"]:
                recs[i] = record
                break
        else:
            recs.append(record)
        _write_store(recs)
    return record


def _patch(approval_id: str, **fields) -> Optional[dict]:
    with _LOCK:
        recs = _read_store()
        for r in recs:
            if r.get("approval_id") == approval_id:
                stale = not fingerprint_holds(r)
                material = any(k in fields for k in _SEAL_FIELDS + ("payload", "principal"))
                card_ok_before = card_seal_holds(r)
                card_ok = material and card_ok_before
                to_approved = fields.get("status") == "approved" and r.get("status") != "approved"
                r.update(fields)
                if any(k in fields for k in ("payload", "subject_id", "kind", "subject_type")) \
                        and r.get("action_fingerprint") and not stale:
                    r["action_fingerprint"] = _action_fp(r)      # a change made here, on purpose
                if card_ok:
                    _seal_card(r)                                # a change made here, on purpose
                if to_approved and not r.get("consumed") and card_ok_before:
                    _seal_approval(r)                            # an approve made here, on purpose
                elif material and not to_approved:
                    # what an approval authorised changed: it no longer authorises anything
                    r.pop("approval_seal", None)
                _write_store(recs)
                return dict(r)
    return None


def get_approval(approval_id: str) -> Optional[dict]:
    with _LOCK:
        for r in _read_store():
            if r.get("approval_id") == approval_id:
                return dict(r, lifecycle=lifecycle(r))
    return None


def list_approvals(*, status: Optional[str] = None,
                    subject_type: Optional[str] = None,
                    kind: Optional[str] = None) -> List[dict]:
    with _LOCK:
        recs = [dict(r, lifecycle=lifecycle(r)) for r in _read_store()]
    if status:
        recs = [r for r in recs if r.get("status") == status]
    if subject_type:
        recs = [r for r in recs if r.get("subject_type") == subject_type]
    if kind:
        recs = [r for r in recs if r.get("kind") == kind]
    recs.sort(key=lambda r: r.get("created_at") or 0, reverse=True)
    return recs


def find_for_subject(subject_type: str, subject_id: str,
                     kind: Optional[str] = None) -> Optional[dict]:
    """Most recent approval for this (subject_type, subject_id[, kind]),
    regardless of status. Powers create_approval's idempotency — retrying
    the same logical action never spawns a duplicate card."""
    with _LOCK:
        recs = [r for r in _read_store()
                if r.get("subject_type") == subject_type
                and r.get("subject_id") == subject_id
                and (kind is None or r.get("kind") == kind)]
    if not recs:
        return None
    recs.sort(key=lambda r: r.get("created_at") or 0)
    return dict(recs[-1])


# ═══════════════════════════════════════════════════════════════════════════
#  CREATE — classify (Q3) + dissent (Q6/A2) + persist
# ═══════════════════════════════════════════════════════════════════════════

def _safe_check_dissent(action_description: str, interest_model: Optional[dict]) -> Dict[str, Any]:
    try:
        from agent_friday.services import dissent_gate as dg
        return dg.check_dissent(action_description, interest_model or {}, record=True)
    except Exception as e:
        _log.warning("dissent_gate.check_dissent unavailable: %s", e)
        return {"conflict": False, "severity": None, "statement": "",
                "law1_blocked": False, "floor_unavailable": True,
                "proceed": True, "category": None, "conflict_source": None,
                "harm_level": None, "reaffirmed": False,
                "error": f"dissent check unavailable: {e}"}


def _current_provenance() -> Optional[dict]:
    try:
        from agent_friday.services import taint as _taint
        return _taint.current_card()
    except Exception as e:
        _log.debug("provenance unavailable: %s", e)
        return None


def create_approval(*, kind: str, subject_type: str, subject_id: str, title: str,
                    description: str = "", action_description: str = "",
                    cost_estimate_mψ: int = 0, payload: Optional[dict] = None,
                    requested_by: str = "system",
                    interest_model: Optional[dict] = None,
                    action_class: Optional[str] = None,
                    force_gate: bool = False,
                    _before_publish: Optional[Callable[[], None]] = None) -> Dict[str, Any]:
    """Create (or return the existing) approval card for this exact
    (subject_type, subject_id, kind). Idempotent: a second call with the same
    triple returns the FIRST card verbatim rather than re-classifying (an
    already-created card's fate is not retroactively changed by a later
    call with different text).

    `force_gate=True` gates the action even when Q3 classifies it as
    internal/soft (goals.py uses this for a goal's own approval_required
    flag, and for the manual-verification-confirm / escalation sub-flows,
    which must ALWAYS reach a human).

    A Law-1 (harm) hit from dissent_gate overrides Q3 entirely: the card is
    created already-terminal with status "blocked" — decide() will not move
    it off that status. This is not a Q3 gate a human can wave through; it
    mirrors dissent_gate's own "Law-1 is a floor" invariant.
    """
    # A trusted caller can invalidate a delayed review before it becomes a
    # durable card or notification. The callback is never stored in a card.
    if _before_publish is not None:
        _before_publish()
    existing = find_for_subject(subject_type, subject_id, kind)
    if existing is not None:
        if _before_publish is not None:
            _before_publish()
        return existing

    action_text = action_description or title
    # `action_class` is what the CALLER already knows the action to be. The
    # keyword scan behind `classify` is a guess from words, and it guessed
    # wrong on five identical calendar writes in one batch -- three of them
    # said "spend" because the event's notes happened to mention a ticket
    # price. A caller that has been told the class by the governance gate
    # should not have it inferred from prose; one that has not still gets the
    # scan. An unknown class is ignored rather than trusted, so a bad string
    # cannot invent a policy or skip a gate.
    _cls = action_class if action_class in effective_policy_table() else None
    if action_class and _cls is None:
        _log.warning("approval: ignoring unknown action_class %r", action_class)
    policy = classify(action_text, action_class=_cls)
    if _before_publish is not None:
        _before_publish()
    dissent = _safe_check_dissent(action_text, interest_model)
    if _before_publish is not None:
        _before_publish()
    law1_blocked = bool(dissent.get("law1_blocked"))
    # Where the action's details came from (services/taint.py), when a tool
    # call raised this card. A card whose recipient, link or account number
    # came from something Friday read is never auto-approved.
    provenance = _current_provenance()
    tainted = bool(provenance and any(f.get("severity") == "warn"
                                      for f in provenance.get("flags") or []))
    gated = bool(policy["gated"] or force_gate or tainted)

    now = time.time()
    expires_seconds = policy.get("expires_seconds")
    status = "blocked" if law1_blocked else ("pending" if gated else "auto_approved")

    record: Dict[str, Any] = {
        "approval_id": _new_approval_id(),
        "kind": kind,
        "subject_type": subject_type,
        "subject_id": subject_id,
        "title": (title or "")[:200],
        "description": (description or "")[:2000],
        "action_description": action_text[:1000],
        "policy_class": "law1_block" if law1_blocked else policy["policy_class"],
        "gated": gated or law1_blocked,
        "cost_estimate_mψ": int(cost_estimate_mψ or 0),
        "payload": payload or {},
        "requested_by": requested_by,
        "dissent": dissent,
        "provenance": provenance,
        "status": status,
        "consumed": False,
        "created_at": now,
        "expires_at": (now + expires_seconds) if (expires_seconds and status == "pending") else None,
        "expiry_paused": False,  # A4 flips this while the owner's channel is unreachable
        "decided_at": None,
        "decided_by": None,
        # Nobody decides a card raised pending; one raised already approved was let
        # through by the policy table (an internal action), one blocked by Law 1.
        "decided_source": (None if status == "pending" else
                           ("law1_block" if status == "blocked" else "auto_policy")),
        "decision_note": "",
        "policy_version": _policy_version_id(),
    }
    if status != "pending":
        # raised already decided (by the policy table or Law 1): decided under it too
        record["decided_policy_version"] = record["policy_version"]
    record["action_fingerprint"] = _action_fp(record)
    if record["decided_source"]:
        record["decided_device"] = decided_device(record["decided_source"])
    record.setdefault("principal", _raising_principal())
    _seal_card(record)
    try:
        from agent_friday.services import off_record as _off
        if _off.skip("approvals"):
            record["off_record"] = True
    except Exception:
        pass
    if _before_publish is not None:
        _before_publish()
    _upsert(record)
    # raised pending, or raised already decided: auto_approved by the policy
    # table or blocked by Law 1 (both decided by the system, at creation)
    _journal_card(record, "raised" if record["status"] == "pending" else "decided")
    if record["status"] == "pending":
        if _before_publish is not None:
            _before_publish()
        _notify_pending(record)
        if _before_publish is not None:
            _before_publish()
        _feed("card_pending", record)
    return record


def record_pre_approved(*, kind: str, subject_type: str, subject_id: str, title: str,
                        grant_id: str, description: str = "", action_description: str = "",
                        payload: Optional[dict] = None, requested_by: str = "system") -> Dict[str, Any]:
    """An action the owner approved IN ADVANCE: a standing pre-approval they
    made in Settings (governance/send_grants), already checked by the action
    checkpoint for this exact call. The record is created approved, decided by
    that grant, so everything downstream of a decision still holds (one
    decision, one action: `_consume`, `mark_used`, the outbox), and no card is
    raised or announced. A Law-1 (harm) hit still blocks it, as on any card.
    Idempotent per (subject_type, subject_id, kind), like `create_approval`."""
    existing = find_for_subject(subject_type, subject_id, kind)
    if existing is not None:
        return existing
    action_text = action_description or title
    dissent = _safe_check_dissent(action_text, None)
    law1_blocked = bool(dissent.get("law1_blocked"))
    now = time.time()
    record: Dict[str, Any] = {
        "approval_id": _new_approval_id(),
        "kind": kind, "subject_type": subject_type, "subject_id": subject_id,
        "title": (title or "")[:200], "description": (description or "")[:2000],
        "action_description": action_text[:1000],
        "policy_class": "law1_block" if law1_blocked else classify(action_text)["policy_class"],
        "gated": True, "cost_estimate_mψ": 0, "payload": payload or {},
        "requested_by": requested_by, "dissent": dissent, "provenance": _current_provenance(),
        "status": "blocked" if law1_blocked else "approved", "consumed": False,
        "created_at": now, "expires_at": None, "expiry_paused": False,
        "decided_at": None if law1_blocked else now,
        "decided_by": None if law1_blocked else "grant:" + str(grant_id),
        "decided_source": "law1_block" if law1_blocked else "standing_grant",
        "decision_note": "" if law1_blocked else "pre-approved by you in Settings",
        "pre_approved": str(grant_id),
        "policy_version": _policy_version_id(),
    }
    record["decided_policy_version"] = record["policy_version"]
    record["action_fingerprint"] = _action_fp(record)
    if not law1_blocked:
        record["decided_device"] = decided_device("standing_grant")
    record.setdefault("principal", _raising_principal())
    _seal_card(record)
    _upsert(record)                  # seals the approval (an approve path of this module)
    return record


def mark_used(approval_id: str, actor: str, detail: Optional[dict] = None
              ) -> Optional[dict]:
    """Burn an approval after the thing it authorised actually happened.

    ONE DECISION, ONE ACTION. `_consume` below marks a card as seen by the
    caller that is about to act; this records that the act COMPLETED, with
    what it produced. The difference matters for anything irreversible: a
    send that crashed halfway should not leave an approval that looks spent,
    and an approval that has been spent must never authorise a second send.

    Used by services/gmail_send.py, where the whole safety
    property is that one human decision buys exactly one message.
    """
    return _patch(approval_id, consumed=True, used_by=actor,
                  used_at=time.time(), used_detail=detail or {})


def spend_once(approval_id: str, actor: str, detail: Optional[dict] = None) -> bool:
    """Spend an approved, unspent card for the call about to run on it: True for exactly one
    caller. The check and the write happen together under the store lock, against the stored
    record. (Reading the card, then `mark_used`, let two calls that read it at once both run on
    one decision.) A spend that does not read back from disk counts as not spent."""
    with _LOCK:
        recs = _read_store()
        rec = next((r for r in recs if r.get("approval_id") == approval_id), None)
        if rec is None or rec.get("status") != "approved" or rec.get("consumed"):
            return False
        if not _spend_token(rec, actor):
            return False
        now = time.time()
        rec.update(consumed=True, consumed_at=now, used_by=actor, used_at=now,
                   used_detail=detail or {})
        _write_store(recs)
        back = next((r for r in _read_store() if r.get("approval_id") == approval_id), None)
        return bool(back and back.get("consumed") and back.get("used_by") == actor)


def claim_for_execution(approval_id: str, by: Optional[str] = None) -> bool:
    """Claim an approved card for a single execution. True for exactly one caller.

    An approved card has to be RUN by something (services/approval_executor),
    and everything that can approve one can approve it twice: the card click, a
    chat yes, voice, a second browser tab, a cross-tab popup. The claim is what
    makes "one decision, one action" hold when two of those land in the same
    instant -- the check and the write happen together under the store lock, so
    the second caller sees the claim the first one made.

    This is deliberately NOT `consumed`. `consumed` means the action completed
    (see `mark_used`), and the governance checkpoint reads it to let the
    executor's call through exactly once. A card claimed but not yet consumed is
    one whose action is in flight.
    """
    with _LOCK:
        recs = _read_store()
        for r in recs:
            if r.get("approval_id") != approval_id:
                continue
            if r.get("status") != "approved":
                return False
            if r.get("consumed") or r.get("executing_at"):
                return False
            if not _claim_token(r, by or "executor"):
                return False
            r["executing_at"] = time.time()
            if by:
                # Who claimed it: services/card_recovery judges only claimers
                # that always record their end (§34.16-1).
                r["executing_by"] = str(by)[:40]
            _write_store(recs)
            return True
    return False


def claim_chat_confirmation(approval_id: str, tool: str, tool_input: dict) -> bool:
    """Approve and spend one matching confirmation card in the current call.

    Chat already has an execution in progress through the normal tool gates.
    Resolve the card atomically without firing a second executor. A concurrent
    card click wins or loses the same store claim, so it cannot duplicate work.
    """
    with _LOCK:
        recs = _read_store()
        rec = next((r for r in recs if r.get("approval_id") == approval_id), None)
        if (not rec or rec.get("kind") != "tool_confirm" or _is_public_query_card(rec)
                or rec.get("status") not in {"pending", "approved"}
                or rec.get("consumed") or rec.get("executing_at")
                or (rec.get("status") == "pending" and is_risky_card(rec))):
            # A risky card is approved only after a device unlock, never by a yes claimed in chat (Stephen 12-08).
            return False
        payload = rec.get("payload") or {}
        if (payload.get("tool") != tool or json.dumps(payload.get("input"), sort_keys=True)
                != json.dumps(tool_input, sort_keys=True)):
            return False
        if rec.get("status") == "pending" and not card_seal_holds(rec):
            _log.error("approval %s is not the card that was raised; not approved in chat", approval_id)
            return False
        if rec.get("status") == "approved" and not seal_holds(rec):
            _log.error("approval %s is not sealed; not used in chat", approval_id)
            return False
        try:
            if _ledger_has(approval_id):
                return False
            from agent_friday.services import action_ledger
            action_ledger.append("approval_spent", {"approval": str(approval_id), "by": "chat"},
                                 durable=True)
        except Exception as e:  # noqa: BLE001 - no ledger, no spend
            _log.error("approval %s not spent in chat: ledger unavailable (%s)", approval_id,
                       type(e).__name__)
            return False
        rec.pop("approval_seal", None)
        now = time.time()
        was_pending = rec.get("status") == "pending"
        if was_pending:
            # The owner's typed yes in chat on this PC (agent.prepare_confirmation_ctx admits
            # it only from the app's page with a verified press: owner_surface).
            rec["decided_source"] = "typed"
            rec["decided_device"] = decided_device("typed")
        rec.update(status="approved", consumed=True, executing_at=now,
                   used_at=now, used_by="chat_confirmation", decided_at=now,
                   decided_by="owner", decision_note="answered in chat",
                   decided_policy_version=_policy_version_id())
        _write_store(recs)
        out = dict(rec)
    _feed("card_resolved", out)
    if was_pending:
        # a card already approved was journaled when it was approved: no second line
        _journal_card(out, "decided")
    return True


def _consume(approval: Dict[str, Any]) -> (Dict[str, Any], bool):
    """Mark a freshly-approved card as consumed. Returns (record, was_first)
    — was_first is True only the FIRST time this is observed."""
    if approval.get("status") != "approved" or approval.get("consumed"):
        return approval, False
    # The check and the burn happen together under the store lock, against the stored record,
    # not the caller's copy: two sends that both read the card before either burned it used to
    # both see was_first=True and both go out. Only one of them wins now.
    with _LOCK:
        recs = _read_store()
        rec = next((r for r in recs if r.get("approval_id") == approval.get("approval_id")), None)
        if rec is None or rec.get("status") != "approved" or rec.get("consumed") \
                or not _spend_token(rec, "consume"):
            return (dict(rec) if rec else approval), False
        # When it was burned: a crash after this and before mark_used is judged
        # from this moment (services/card_recovery), never from the decision.
        rec.update(consumed=True, consumed_at=time.time())
        _write_store(recs)
        # _write_store logs a failed write and carries on. A burn that never reached the disk
        # would let the next sender win too, so it counts only once it reads back burned: if it
        # does not, nothing is sent by this caller (fail closed; the owner can ask again).
        back = next((r for r in _read_store() if r.get("approval_id") == rec.get("approval_id")), None)
        if not back or not back.get("consumed"):
            _log.error("an approval could not be marked used, so nothing was sent on it")
            return dict(rec), False
        return dict(rec), True


def gate_action(*, kind: str, subject_type: str, subject_id: str, title: str,
                action_description: str, description: str = "",
                force_gate: bool = False, cost_estimate_mψ: int = 0,
                interest_model: Optional[dict] = None,
                payload: Optional[dict] = None,
                requested_by: str = "system") -> Dict[str, Any]:
    """The one call site a subsystem needs: "can this proceed right now, or
    does it need a human first?" Idempotent per (subject_type, subject_id,
    kind) — safe to call again for the same logical action.

    Returns {"status": ..., "approval": dict}:
      auto_approved — Q3 classifies this as internal/soft (and force_gate is
                      False) — proceed now. Still attach a receipt (Q3:
                      "internal research/drafting auto-proceeds WITH a
                      receipt") — that's the caller's job, not this queue's.
      pending       — a new or still-undecided card now exists. Do not
                      proceed; a registered decision hook resumes the caller
                      once decide() is called (see register_decision_hook).
      approved      — a prior card for this exact subject was JUST approved
                      and is being consumed for the first time — proceed now.
      denied        — a prior card was denied, expired, or Law-1-blocked.
                      Never proceed.
    """
    appr = create_approval(kind=kind, subject_type=subject_type, subject_id=subject_id,
                           title=title, description=description,
                           action_description=action_description,
                           cost_estimate_mψ=cost_estimate_mψ, payload=payload,
                           requested_by=requested_by, interest_model=interest_model,
                           force_gate=force_gate)
    status = appr.get("status")
    if status == "approved":
        appr, first = _consume(appr)
        out = {"status": "approved" if first else "auto_approved", "approval": appr}
    elif status in ("denied", "expired", "blocked"):
        out = {"status": "denied", "approval": appr}
    else:
        out = {"status": status, "approval": appr}  # "pending" | "auto_approved"
    # Task journal (task-visibility.md TV4, point=approval): the gate's
    # verdict and the policy class that produced it, as already computed.
    try:
        from agent_friday.services import task_journal as _tj
        if _tj.current_task():
            _tj.decision("approval", out["status"],
                         reason=f"{kind}: policy_class={appr.get('policy_class')}, "
                                f"gated={appr.get('gated')}; {title}",
                         alternatives=["auto_approved", "pending", "denied"])
    except Exception:
        pass
    return out


# ═══════════════════════════════════════════════════════════════════════════
#  DECIDE / EXPIRE
# ═══════════════════════════════════════════════════════════════════════════

def decide(approval_id: str, decision: str, *, decided_by: str = "owner",
           note: str = "", source: str = "") -> Optional[Dict[str, Any]]:
    """Resolve a pending approval. decision: 'approve' | 'deny'.

    Idempotent/no-op on a card that isn't currently "pending" (returns the
    card unchanged) — blocked (Law-1) and already-decided cards can't be
    re-opened through this path. Fires any registered decision hook for the
    card's `kind` (best-effort; a hook failure is logged, never raised)."""
    rec, _won = decide_with_outcome(approval_id, decision, decided_by=decided_by, note=note, source=source)
    return rec


def _everything_stopped() -> bool:
    try:
        import agent_friday.core as _core_gs
        return _core_gs.GLOBAL_STOP.is_set()
    except Exception:
        return False


def decide_with_outcome(approval_id: str, decision: str, *, decided_by: str = "owner",
                        note: str = "", source: str = "", expect_fp: str = "",
                        proof: Optional[Dict[str, Any]] = None) -> tuple:
    """`decide()`, also saying whether THIS call made the decision.

    Returns (record, won). `won` is True for exactly one caller per card: the
    check that the card is still pending and the write that decides it happen
    under one lock, so two pages (or a page and a voice command) deciding at
    once cannot both act; every other caller gets the card as it now stands
    and won=False. (None, False) for an unknown id. ``expect_fp``, when given, is the action fingerprint the
    decider saw and signed: an approve of a card that no longer has it is not made (under the same lock).
    ``proof`` (a device's signature, nonce and signed time) is kept on the decision record as ``decided_proof`` so the
    approval can be checked later. Guarded by test_the_signed_fingerprint_is_checked_under_the_decision_lock and
    test_the_signature_is_kept_on_the_decision_record.
    """
    if decision not in ("approve", "deny"):
        raise ValueError("decision must be 'approve' or 'deny'")
    # "owner:ui" is a press on this PC's own screen. It is taken only from a request
    # that screen_click.decided_by verified as one; any other caller naming it (a
    # label in code, a tool's surface, a chat turn, a request that never pressed)
    # decides as the plain owner, which no screen-only card accepts.
    decided_by = str(decided_by or "owner")
    if decided_by == SCREEN_LABEL and not _press_granted(approval_id):
        decided_by = "owner"
    named = source if source in _CALLER_SOURCES else ""
    if named in _DEVICE_SOURCES and not decided_by.startswith(DEVICE_LABEL):
        named = ""                  # only a decision labelled as a device's may say it was one
    source, check = decision_source(decided_by, approval_id)
    if named and source != "desktop_press":
        # The caller knows the channel better than the label does (a typed "no" in chat is
        # decided as the plain owner). It can name a channel; it can never name a press.
        source = named
    hello = None
    press = decision == "approve" and _verified_press(decided_by, approval_id)
    if press and not _everything_stopped():
        # A verified press on a risky card: ask Windows Hello now, before the store lock (the prompt waits for
        # the owner). The answer is used only for this card, under the lock below.
        peek = get_approval(approval_id) or {}
        if peek.get("status") == "pending" and is_risky_card(peek):
            from agent_friday.services import hello_unlock
            hello = hello_unlock.verify(str(peek.get("title") or ""))
    with _LOCK:
        recs = _read_store()
        rec = next((r for r in recs if r.get("approval_id") == approval_id), None)
        if rec is None:
            return None, False
        if rec.get("status") != "pending":
            return dict(rec), False
        if decision == "approve" and _everything_stopped():
            # Stop everything (services/global_stop): nothing is approved while stopped,
            # because an approval runs its action. Declining stays open; the card waits.
            return dict(rec), False
        if decision == "approve" and (decided_by == TASKS_TICK_LABEL or source == "google_tasks_tick"):
            return dict(rec), False
        screen_only = SCREEN_ONLY_KINDS.get(rec.get("kind"))
        if decision == "approve" and screen_only is not None and decided_by not in screen_only:
            return dict(rec), False
        if decision == "approve" and source == "voice" and voice_off_this_desk():
            # A spoken yes counts only from a voice call on Friday's own page on this PC
            # (the desk key on the socket, routes/voice.py). Voice through a tunnel or a
            # forward may decline, never approve. Every production voice decision runs
            # inside a voice call's tool call (agent._execute_tool), which carries the flag.
            return dict(rec), False
        if (decision == "approve" and (rec.get("payload") or {}).get("origin") == "laya_safe_write"
                and decided_by not in LAYA_CARD_APPROVERS):
            return dict(rec), False
        if (decision == "approve" and _is_public_query_card(rec)
                and decided_by not in PUBLIC_QUERY_CARD_APPROVERS):
            return dict(rec), False
        if decision == "approve" and _is_power_on_card(rec) and decided_by not in POWER_ON_CARD_APPROVERS:
            return dict(rec), False
        if decision == "approve" and rec.get("kind") == "vault_unlock":
            # Opening the vault is the owner's device unlock only (services/vault_lock, NS-26.6-3).
            from agent_friday.services import vault_lock as _vl
            if _vl.unlock_refusal(rec, decided_by):
                return dict(rec), False
        if decision == "approve" and _is_cloud_release_card(rec) and not _cloud_release_send(approval_id):
            # Send on a card that lets private text leave the PC is its own button on screen (or the
            # owner's own words after a read-back), never another approvals route (cloud_release.decide).
            return dict(rec), False
        if decision == "approve" and expect_fp and _action_fp(rec) != expect_fp:
            return dict(rec), False
        if decision == "approve" and not card_seal_holds(rec):
            # changed since it was raised (or not raised by this module): never approved as is
            _log.error("approval %s is not the card that was raised; it is not approved", approval_id)
            return dict(rec), False
        unlock = ""
        if decision == "approve" and is_risky_card(rec):
            # Stephen 12-08 (option b): a card that sends, spends, deletes or changes something outside Friday
            # is approved only after a device unlock: the paired phone or tablet's unlock-bound key, or a press
            # here followed by Windows Hello. Never a plain press, a spoken, typed or texted yes, or code.
            # Last of the refusals, so each check above still refuses for its own reason.
            unlock = _device_unlock(decided_by, hello, press=press)
            if not unlock:
                # The page says why (Hello's own words after a press), on this copy only; nothing is stored.
                return dict(rec, unlock_refused=(hello or {}).get("why") or _RISKY_REFUSAL), False
        rec["status"] = "approved" if decision == "approve" else "denied"
        rec["decided_at"] = time.time()
        rec["decided_by"] = decided_by
        rec["decided_source"] = source
        if unlock:
            rec["decided_unlock"] = unlock
        rec["decided_policy_version"] = _policy_version_id()
        rec["decided_device"] = ("another_device" if source == "voice" and voice_off_this_desk()
                                 else decided_device(source))
        if check is not None:
            rec["decided_check"] = check
        rec["decision_note"] = note
        if proof:
            rec["decided_proof"] = dict(proof)
        rec.pop("approval_seal", None)
        if decision == "approve" and not _seal_approval(rec):
            # the decision cannot be made a token (no governance key): it stays undecided
            for k in ("decided_at", "decided_by", "decided_source", "decided_policy_version",
                      "decided_device", "decided_check", "decision_note", "decided_proof"):
                rec.pop(k, None)
            rec["status"] = "pending"
            return dict(rec), False
        _write_store(recs)
        out = dict(rec)
    _feed("card_resolved", out)
    _journal_card(out, "decided")
    _note_novelty(out)
    _fire_hook(out)
    return out, True


def _note_novelty(card: Dict[str, Any]) -> None:
    """Shadow label for the decision (approval_novelty); it reads and decides nothing."""
    from agent_friday.services import approval_novelty
    approval_novelty.note_decision(card)


#: The label a verified press on this PC's own screen carries (services/screen_click.SCREEN).
SCREEN_LABEL = "owner:ui"

#: The label a decision seen in Google Tasks carries (services/tasks_inbox.TICK_LABEL). It may
#: decline; it never approves any card, of any kind (owner decision D1/D11, 2026-10-23: in
#: Part 1 a tick approves nothing, and later a tick only *releases* work approved on screen).
TASKS_TICK_LABEL = "remote:tasks_tick"

#: Labels a text-message or chat channel writes, mapped to the receipt's source.
_TYPED_SURFACES = frozenset({"chat", "typed", "app", "palette", "reflex"})
_MESSAGE_SURFACES = frozenset({"sms", "text", "telegram", "discord", "channel", "whatsapp", "phone", "email"})
#: Sources a caller may name for its own decision (decide(source=...)). Never desktop_press:
#: that one is only ever worked out from a verified press.
_CALLER_SOURCES = frozenset({"typed", "voice", "text_message", "in_process", "system", "friday",
                             "device_signed", "device"})

#: The decided_by prefix of an owner's phone or tablet (tv_gateway/pc_approve), and the sources only it may name.
#: Guarded by test_a_device_source_needs_a_device_label.
DEVICE_LABEL = "device:"
_DEVICE_SOURCES = frozenset({"device_signed", "device"})

#: Policy classes of a step that sends, spends, deletes or changes something outside Friday (Stephen 12-08):
#: such a card is approved only after a device unlock. "internal" cards keep their own rules.
RISKY_POLICY_CLASSES = frozenset({"outward", "spend", "irreversible", "external_message"})

_RISKY_REFUSAL = ("This card sends, spends, deletes or changes something outside Friday, so it is approved only "
                  "after a device unlock: approve it on your paired phone or tablet, or press Approve in Friday's "
                  "window on this PC and confirm with Windows Hello. A spoken, typed or texted yes does not "
                  "approve it.")


def is_risky_card(rec: Optional[Dict[str, Any]]) -> bool:
    """The card's step sends, spends, deletes or changes something outside Friday (its policy class)."""
    return bool(rec) and str(rec.get("policy_class") or "") in RISKY_POLICY_CLASSES


def _verified_press(decided_by: str, approval_id=None) -> bool:
    """A press on Friday's own page on this PC for this card, whatever label the page sent: the screen's label
    (decide_with_outcome keeps it only for a granted press), or a granted press that did not claim it (the
    caption's Approve, a page call without a label), which decision_source also records as desktop_press."""
    if decided_by == SCREEN_LABEL:
        return True
    return decided_by in ("owner", "owner:caption", "") and _press_granted(approval_id)


def _device_unlock(decided_by: str, hello: Optional[Dict[str, Any]], *, press: bool = False) -> str:
    """Which device unlock stands behind this approval: "device" (a paired phone or tablet whose approval key asks
    for its own unlock on every use, never fingerprint-only), "windows_hello" (a verified press on this PC, then
    Windows Hello with its PIN fallback), or "" for none."""
    label = str(decided_by or "")
    if label.startswith(DEVICE_LABEL):
        from agent_friday.services import device_pairing
        dev = device_pairing.get_device(label[len(DEVICE_LABEL):])
        return "device" if device_pairing.device_unlock_key(dev) else ""
    if press and (hello or {}).get("verified") is True:
        return "windows_hello"
    return ""


def voice_on_this_desk() -> bool:
    """Positive proof for a spoken approval: the decision is made inside a voice call's
    tool call, and that call is the owner's own page on this PC."""
    try:
        from agent_friday.services.agent import _CURRENT_TOOL_CONTEXT
        ctx = _CURRENT_TOOL_CONTEXT.get() or {}
    except Exception:
        return False
    surface = str(ctx.get("surface") or "")
    if not (ctx.get("is_voice") or surface.startswith("voice")):
        return False
    return bool(ctx.get("owner_local") or ctx.get("voice_owner_local"))


def voice_off_this_desk() -> bool:
    """True when the decision is being made inside a voice call's tool call and that
    call is not the owner's own page on this PC (no desk key on its socket). Outside a
    voice tool call (a page press, a typed answer, in-process code) it is False: those
    channels have their own rules."""
    try:
        from agent_friday.services.agent import _CURRENT_TOOL_CONTEXT
        ctx = _CURRENT_TOOL_CONTEXT.get() or {}
    except Exception:
        return False
    surface = str(ctx.get("surface") or "")
    if not (ctx.get("is_voice") or surface.startswith("voice")):
        return False
    return not (ctx.get("owner_local") or ctx.get("voice_owner_local"))


def _press_granted(approval_id=None) -> bool:
    try:
        from agent_friday.services import screen_click as _sc
        return _sc.granted_press(approval_id)
    except Exception:
        return False


def _request_press_check() -> Optional[dict]:
    """The press test's parts for the current request, or None outside a request."""
    try:
        from flask import has_request_context, request
        if not has_request_context():
            return None
        from agent_friday.services import screen_click as _sc
        return _sc.press_check(request)
    except Exception:
        return None


def decision_source(decided_by: str, approval_id=None) -> tuple:
    """(source, check) for a decision's receipt: WHERE it was made, in a fixed word.

    desktop_press        a press on this PC's own screen (verified: local, local Host, desk key)
    voice                the owner's voice through the voice path
    typed                a reply typed in chat
    text_message         a reply over a text channel (SMS, Telegram, ...)
    page_not_on_this_pc  Friday's page, but reached from another device, a tunnel or the network
    page_without_desk_key Friday's page on this PC's address, without this launch's desk key
    page_on_this_pc      Friday's page on this PC, in a request that was not an approve press
    local_program        a request on this PC that is not Friday's page (a script, the tray, the CLI)
    in_process           Friday's own code, outside any request
    standing_grant / system / friday   written by the server for those deciders
    other                any other label (kept in decided_by)

    `check` is the press test's parts when the decision came over HTTP, else None."""
    label = str(decided_by or "")
    low = label.lower()
    if label == TASKS_TICK_LABEL:
        # A tick, delete or edit seen in the owner's Google Tasks (services/tasks_inbox). It shows
        # only that something could write to that account; it is never a press, voice or reply.
        return "google_tasks_tick", None
    if label.startswith("grant:"):
        return "standing_grant", None
    if label.startswith("system:"):
        return "system", None
    if label.startswith("friday:"):
        return "friday", None
    if label.startswith(DEVICE_LABEL):
        return "device", None
    if "voice" in low:
        return "voice", None
    surface = low.split(":", 1)[1] if low.startswith("owner:") else ""
    if surface in _TYPED_SURFACES:
        return "typed", None
    if surface in _MESSAGE_SURFACES:
        return "text_message", None
    check = _request_press_check()
    if label == SCREEN_LABEL:
        # Only reached after decide_with_outcome checked the press was granted.
        return "desktop_press", check
    if label in ("owner", "owner:caption") or not label:
        if check is None:
            return "in_process", None
        if _press_granted(approval_id):
            # A verified press on a decide route that did not claim the screen (the caption's button).
            return "desktop_press", check
        if not check.get("page"):
            return "local_program" if check.get("local") else "page_not_on_this_pc", check
        if not (check.get("local") and check.get("host_local")):
            return "page_not_on_this_pc", check
        if not check.get("desk_key"):
            return "page_without_desk_key", check
        # Friday's page on this PC, but not an approve route's press (a chat turn, a setting).
        return "page_on_this_pc", check
    return "other", check


def _is_cloud_release_card(rec: dict) -> bool:
    return (rec.get("payload") or {}).get("handler") == "cloud_release"


def _cloud_release_send(approval_id: str) -> bool:
    """Is cloud_release.decide approving this card right now (its own path)?"""
    try:
        from agent_friday.services import cloud_release as _cr
        with _cr._SEND_LOCK:
            return approval_id in _cr._SERVER_SEND
    except Exception:
        return False


def refusal_for(approval_id: str, decision: str, decided_by: str) -> str:
    """Why this decision cannot be taken, in words for the page, or '' when nothing stops it. Today: a card Laya
    raised is approved only from its own Approve button or by the owner's voice."""
    if decision != "approve":
        return ""
    rec = get_approval(approval_id) or {}
    if (rec.get("status") == "pending" and (rec.get("payload") or {}).get("origin") == "laya_safe_write"
            and decided_by not in LAYA_CARD_APPROVERS):
        return ("A card Laya raised is approved with its own Approve button in the app, where you see which "
                "conversations. It cannot be approved from here.")
    if (rec.get("status") == "pending" and _is_public_query_card(rec)
            and decided_by not in PUBLIC_QUERY_CARD_APPROVERS):
        return ("A search card is sent only with its own Send button in the app, where you see the exact "
                "text that would go out. It cannot be approved from here.")
    if (rec.get("status") == "pending" and rec.get("kind") == "mcp_host"
            and decided_by not in SCREEN_ONLY_KINDS["mcp_host"]):
        return ("A new add-on server host is allowed only with a press on its card's Approve button "
                "in Friday's window. It cannot be approved from here.")
    if rec.get("status") == "pending" and rec.get("kind") == "vault_unlock":
        from agent_friday.services import vault_lock as _vl
        why = _vl.unlock_refusal(rec, decided_by)
        if why:
            return why
    if (rec.get("status") == "pending" and is_risky_card(rec) and not _verified_press(decided_by, approval_id)
            and not _device_unlock(decided_by, None)):
        return _RISKY_REFUSAL
    if rec.get("status") == "pending" and _is_cloud_release_card(rec) and not _cloud_release_send(approval_id):
        return ("Private text goes to the cloud only with its card's own Send button in the app, where you "
                "see exactly the words and where they would go. It cannot be approved from here.")
    return ""


def withdraw_unused_approved(by: str, note: str = "") -> int:
    """Move every APPROVED card that has not been used to 'expired': the
    owner's revocation of all action authority (services/authority.py) takes
    back yeses not yet acted on, so none runs by itself after a restore.
    Returns how many."""
    withdrawn: List[Dict[str, Any]] = []
    with _LOCK:
        recs = _read_store()
        for r in recs:
            if r.get("status") in ("approved", "auto_approved") and not r.get("used_by") \
                    and not r.get("consumed") and not r.get("executing_at"):
                # (a card already claimed by its runner is mid-action: it is not taken back)
                r["status"] = "expired"
                r["withdrawn"] = True
                r.pop("approval_seal", None)
                try:
                    from agent_friday.services import action_ledger
                    action_ledger.append("approval_revoked", {"approval": str(r.get("approval_id"))},
                                         durable=True)
                except Exception as e:  # noqa: BLE001 - the seal is gone either way
                    _log.warning("revocation not in the ledger: %s", type(e).__name__)
                r["decided_at"] = time.time()
                r["decided_by"] = by
                r["decision_note"] = note
                withdrawn.append(dict(r))
        if withdrawn:
            _write_store(recs)
    for rec in withdrawn:
        _feed("card_resolved", rec)
        _journal_card(rec, "decided")
        # A task waiting on its tool card is told now (it closes with its typed blocker), not at the
        # next sweep. Only these kinds: other owners never mark their cards used, so an old card of
        # theirs that already acted would be re-judged as declined.
        if rec.get("kind") in ("tainted_action", "tool_confirm"):
            _fire_hook(rec)
    return len(withdrawn)


def expire_matching(match, by: str, note: str = "") -> int:
    """Move every PENDING card for which ``match(record)`` is true to 'expired' (never approves anything) and
    fire the card hooks. Used when what raised the cards is switched off. Returns how many."""
    expired: List[Dict[str, Any]] = []
    with _LOCK:
        recs = _read_store()
        for r in recs:
            if r.get("status") == "pending":
                try:
                    hit = bool(match(r))
                except Exception:
                    hit = False
                if hit:
                    r["status"] = "expired"
                    r["decided_at"] = time.time()
                    r["decided_by"] = by
                    r["decided_source"] = "system"
                    r["decided_device"] = decided_device("system")
                    r["decision_note"] = note
                    expired.append(dict(r))
        if expired:
            _write_store(recs)
    for rec in expired:
        _feed("card_resolved", rec)
        _journal_card(rec, "decided")
        _fire_hook(rec)
    return len(expired)


def expire_laya_cards() -> int:
    """Expire every PENDING card Laya's safe writes raised (payload origin ``laya_safe_write``) and nothing else.
    The one door services/laya_safe_writes has into this module: it takes no card id, no match and no
    decision, so it can never approve, run or touch any other card. Returns how many expired."""
    return expire_matching(lambda r: (r.get("payload") or {}).get("origin") == "laya_safe_write",
                           "system:safe_writes_off", "Laya's safe writes were turned off")


def _expire_due(now: float, notify: bool = True) -> List[Dict[str, Any]]:
    """Move pending cards past their expiry to 'expired' (never approves anything). A card the
    interruption policy was holding expires on its own clock like any other: holding stops a popup, not
    time, so the owner's per-class expiry (``approvals_policy``) is never stretched, and a hold never
    gives a card an expiry it did not have. A card that expires while it was still held back (it never
    popped open) leaves a notice in Needs you. ``notify=False`` leaves the notices to the caller, which
    sends them with ``_announce_expired`` once live cards have been judged, so notices about dead cards
    never use up the hour's budget ahead of a live approval.

    Follow-up (not done): an Updates line for every expired gated card, held or not."""
    expired: List[Dict[str, Any]] = []
    with _LOCK:
        recs = _read_store()
        for r in recs:
            if r.get("status") != "pending" or r.get("expiry_paused"):
                continue
            exp = r.get("expires_at")
            if exp and now >= exp:
                r["status"] = "expired"
                r["decided_at"] = now
                r["decided_by"] = "system:expiry"
                r["decided_source"] = "system"
                r["decided_device"] = decided_device("system")
                expired.append(dict(r))
        if expired:
            _write_store(recs)
    for rec in expired:
        _feed("card_resolved", rec)
        _journal_card(rec, "decided")
        _fire_hook(rec)
    if notify:
        _announce_expired(expired)
    return expired


def _announce_expired(expired: List[Dict[str, Any]]) -> None:
    for rec in expired:
        if rec.get("held_by_policy") or rec.get("hold_capped"):
            _notify_expired_while_held(rec)


def _notify_expired_while_held(rec: Dict[str, Any]) -> None:
    """Say that an approval's time ran out after it had waited in the badge. A card raised off the record
    keeps its words out of the notice (and out of notifications.json) whatever the mode is now."""
    private = bool(rec.get("off_record"))
    try:
        import agent_friday.notifications_engine as _ne
        if private:
            title = "An off-the-record approval expired before you saw it"
            body = "It was waiting in your badge and its time ran out. Nothing was done."
        else:
            # Owner ruling 5: generic, never the card's own title.
            title = "An approval expired before you saw it: %s" % (
                waiting_notice_title(rec).replace("Friday needs your approval for ", "", 1))
            body = ("It was waiting in your badge while quiet hours, the hourly limit or Focus Assist "
                    "held it back, and its time ran out. Nothing was done. Ask again if you still want it.")
        _ne.push(title=title, body=body, priority="medium", source="approvals",
                 kind="approval_expired_held", tier="needs_you", emitter="NQ3",
                 dedupe_key="approval-expired:%s" % rec.get("approval_id"), off_record=private)
    except Exception as e:
        _log.debug("expiry notice failed: %s", e)


def expire_stale() -> int:
    """Sweep pending approvals past their expiry into 'expired'. Blocked
    steps STAY BLOCKED — expiry NEVER auto-approves. A card with
    expiry_paused (A4: owner channel unreachable) is skipped this sweep.
    Registered as the scheduler builtin 'approvals_expiry_sweep'. Returns
    the count expired."""
    now = time.time()
    expired = _expire_due(now, notify=False)
    release_held(now)                 # then give the cards whose hold has ended their popup and text
    _announce_expired(expired)        # and only then the notices about the cards that ran out
    return len(expired)


#: How long a card may be held back from popping open. The cap is on the HOLD, never on the card: when
#: it is reached the card is released into Needs you (quietly) and keeps whatever expiry it had, or none.
HOLD_CAP_SECONDS = DEFAULT_EXPIRES_SECONDS


def _hold(record: Dict[str, Any]) -> None:
    """A card the interruption policy would not pop open waits in the badge. Its own clock keeps running
    and is never touched: a hold does not give a card an expiry, move one, or end one."""
    _patch(record["approval_id"], held_by_policy=True, held_at=time.time())


def _release_one(approval_id: str, now: float, capped: bool = False) -> Optional[Dict[str, Any]]:
    """Clear one hold, only if the card is still pending and still held (checked under the lock, so a
    card decided a moment ago is never re-announced)."""
    with _LOCK:
        recs = _read_store()
        for r in recs:
            if r.get("approval_id") != approval_id:
                continue
            if r.get("status") != "pending" or not r.get("held_by_policy"):
                return None
            r["held_by_policy"] = False
            r["released_at"] = now
            if capped:
                r["hold_capped"] = True
            _write_store(recs)
            return dict(r)
    return None


_RELEASE_LOCK = threading.Lock()


def release_held(now: Optional[float] = None) -> int:
    """Tell every page about held cards whose hold has ended (quiet hours over, the hour's budget whole
    again), so they pop open, and let the text-message offer go out with its age counted from this moment.
    A card whose time ran out while held expires first and is never released. A hold that has lasted the
    cap is ended whatever the clock says: the card goes into Needs you without a popup, with its own
    expiry untouched. One pass at a time: a tick and a page poll that meet do not both judge a card.
    Returns how many."""
    now = time.time() if now is None else now
    if not _RELEASE_LOCK.acquire(blocking=False):
        return 0
    released: List[Dict[str, Any]] = []
    capped: List[Dict[str, Any]] = []
    expired: List[Dict[str, Any]] = []
    try:
        from agent_friday.services import interruption_policy as _ip
        expired = _expire_due(now, notify=False)
        with _LOCK:
            held = [r for r in _read_store() if r.get("status") == "pending" and r.get("held_by_policy")]
        for r in held:
            if now - float(r.get("held_at") or now) >= HOLD_CAP_SECONDS:
                rec = _release_one(r["approval_id"], now, capped=True)
                if rec:
                    _ip.forget("approval:%s" % r["approval_id"])
                    capped.append(rec)
        if not _ip.hold_reason_now(now) and not _ip.budget_full(now):
            for r in held:
                if r.get("hold_capped") or any(c["approval_id"] == r["approval_id"] for c in capped):
                    continue
                key = "approval:%s" % r.get("approval_id")
                _ip.forget(key)
                if not _ip.verdict("approval_pending", source="approvals", key=key, now=now).interrupt:
                    continue
                rec = _release_one(r["approval_id"], now)
                if rec:
                    released.append(rec)
                else:
                    _ip.forget(key)          # decided a moment ago: its verdict is cleared (a slot it used
                                             # stays used until the hour rolls over)
    except Exception as e:
        _log.debug("release of held approvals failed: %s", e)
    finally:
        _RELEASE_LOCK.release()
    for rec in released:
        _feed("card_pending", rec)
    for rec in capped:
        try:
            from agent_friday.services import approval_feed
            approval_feed.card_pending(rec, interrupt=False)      # listed and counted; no popup
        except Exception as e:
            _log.debug("capped release feed failed: %s", e)
    _announce_expired(expired)
    return len(released) + len(capped)


def _may_interrupt(record: Dict[str, Any]) -> bool:
    """May this card pop open now? Quiet hours, the hour's budget and Focus Assist (when chosen) say
    no; the card still waits, listed and counted, and is decided exactly as before. Fails open."""
    try:
        from agent_friday.services import interruption_policy as _ip
        return _ip.verdict("approval_pending", source="approvals",
                           key="approval:%s" % record.get("approval_id")).interrupt
    except Exception:
        return True


def _journal_card(record: Dict[str, Any], phase: Optional[str]) -> None:
    """The task journal's approval event (NS-29.4-1) for a card a task raised:
    its id and how it was decided, never its words. Best-effort."""
    if not phase:
        return
    try:
        from agent_friday.services import task_journal as _tj
        _tj.approval(record, phase)
    except Exception:
        pass


def _feed(name: str, record: Dict[str, Any]) -> None:
    """Tell every open Friday page (services/approval_feed.py). Best-effort:
    a page that misses this picks the card up from the pending list when it
    reconnects, and nothing here can fail an approval."""
    if name == "card_resolved" and not record.get("off_record"):
        # NS-31.7-1: the decision (or expiry, or withdrawal) is in the event log before any page
        # or the tray hears of it. Ids and kinds only. A record that fails is logged; the
        # decision itself is already saved and still reaches the owner.
        try:
            from agent_friday.services import events as _ev
            _ev.record_critical(
                "approval.resolved", source="approvals",
                payload={"status": str(record.get("status") or "")[:20],
                         "kind": str(record.get("kind") or "")[:40],
                         "decided_by": str(record.get("decided_by") or "")[:40]},
                related_ids={"approval": record.get("approval_id")})
        except Exception:
            pass
    try:
        from agent_friday.services import approval_feed
        # Pages see the card as get_approval returns it, lifecycle word included.
        fed = dict(record, lifecycle=lifecycle(record))
        if name == "card_pending":
            interrupt = _may_interrupt(record)
            if not interrupt:
                _hold(record)
            approval_feed.card_pending(fed, interrupt=interrupt)
            from agent_friday.services import notice_registry as _nr
            _nr.note("E61", interrupt)          # the record of the popup, not a gate on it
        else:
            getattr(approval_feed, name)(fed)
    except Exception as e:
        _log.warning("approval feed unavailable: %s", e)
    if name == "card_resolved":
        # The task journal's "decided" event is written by each caller that
        # made a decision (G10), not here: a card resolved again (an approved
        # card spent by a chat yes) is not a second decision.
        try:
            from agent_friday.services import interruption_policy as _ip
            _ip.forget("approval:%s" % record.get("approval_id"))
        except Exception:
            pass
        # A decided or expired card is no longer waiting in the tray. Only
        # its own outcome closes it; nothing else dismisses an approval.
        try:
            import agent_friday.notifications_engine as _ne
            _ne.resolve_approval(record.get("approval_id"))
        except Exception as e:
            _log.debug("approval notice close failed: %s", e)


# ═══════════════════════════════════════════════════════════════════════════
#  DECISION HOOKS — let goals.py (and future callers) resume without a
#  circular import (approvals.py never imports goals.py)
# ═══════════════════════════════════════════════════════════════════════════

_HOOKS: Dict[str, List[Callable[[Dict[str, Any]], None]]] = {}


def register_decision_hook(kind: str, fn: Callable[[Dict[str, Any]], None]) -> None:
    """Register fn(approval_record) to be called (best-effort) whenever an
    approval of this `kind` is decided (approved/denied) or expires."""
    _HOOKS.setdefault(kind, []).append(fn)


def _fire_hook(record: Dict[str, Any]) -> None:
    for fn in _HOOKS.get(record.get("kind"), []):
        try:
            fn(record)
        except Exception as e:
            _log.warning("approval decision hook failed for %s (%s): %s",
                        record.get("approval_id"), record.get("kind"), e)


# ═══════════════════════════════════════════════════════════════════════════
#  NOTIFY — best-effort; never blocks approval creation
# ═══════════════════════════════════════════════════════════════════════════

def _notify_pending(record: Dict[str, Any]) -> None:
    if (record.get("payload") or {}).get("quiet_until_digest"):
        # A tested change Friday proposed herself (services/trials): its card
        # waits in the app, and the one weekly summary card is the notice
        # (owner decision HD3, "No Pestering"). Owner-started tests notify.
        return
    try:
        import agent_friday.notifications_engine as _ne
    except Exception:
        return
    meta: Dict[str, Any] = {"approval_id": record.get("approval_id")}
    try:
        from agent_friday.services import notification_policy as _pol
        # Memory proposals arrive as one grouped card in the tray, each one
        # kept or skipped by its own approval; the card is still an approval.
        if _pol.is_memory_proposal(record):
            meta["group"] = _pol.MEMORY_GROUP
            # Owner ruling 5: what Friday proposes to remember is not kept in the notice;
            # the tray reads it from the waiting card when it is shown
            # (notifications_engine.groups).
    except Exception:
        pass
    # Owner ruling 5: the notice (kept in notifications.json, and shown by anything that
    # forwards it) says that something is waiting and where to look, never what the card
    # names. The card keeps its own words on the screen.
    body = WAITING_NOTICE_BODY
    if (record.get("payload") or {}).get("origin") == "laya_safe_write":
        body = "Open Friday to see which conversations, and to approve or decline it."
    try:
        _ne.push(
            meta=meta,
            title=f"Approval needed: {waiting_notice_title(record)}",
            body=body[:300],
            priority="medium", source="approvals", kind="approval_pending",
            # `target` is the shape the notification tray's click handler
            # actually navigates on (index.html: `n.target.workspace`); the
            # legacy `actions[0].workspace` fallback there drops `tab`. Both
            # are sent so older queued clients still land somewhere. The
            # tab named here MUST exist -- if it does not, a pending card's
            # only "Review" affordance points at nothing, and every gated
            # action waits in silence until it expires into denied
            # (tests/unit/test_approvals_review_surface.py pins the UI
            # handler to this exact target).
            target={"workspace": "system", "tab": "approvals"},
            actions=[{"type": "navigate", "label": "Review",
                      "workspace": "system", "tab": "approvals"}],
            dedupe_key=f"approval:{record.get('approval_id')}",
        )
    except Exception as e:
        _log.debug("approval notify failed: %s", e)
