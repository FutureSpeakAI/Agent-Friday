"""Friday organizing the owner's things: mail, files and wiki pages.

The three kinds of item share one module so they keep the same rules:

* Every change writes a receipt (services/action_journal) that names each
  item, what happened to it, and what undo needs to put it back.
* Mail lives in Gmail, which reaches every device, so a change there is
  outward. Archive, trash, spam, restore and move wait for the owner's
  approval, on ONE card for the whole batch that lists what it will touch.
  The list is the change: approving it changes exactly the conversations found
  when the card was raised. A search is never run again later. Mark read or
  unread, star and label are the exception (EMAIL_NO_CARD): the owner ruled
  that changes which take nothing out of the inbox and undo at once run
  without a card, with a receipt. A batch made from the owner's ticked rows
  keeps those rows' refs, so the page can show them held, done or declined.
* Files and wiki pages are local and can be undone. One item changes at once.
  Two or more are a batch, and a batch waits for one card, like mail. A file
  change that reaches further than this PC waits for a card even when it is
  one file: moving into a folder a cloud client syncs, or touching the code
  projects.
* Nothing is deleted. Trash moves a file or page into Friday's own trash
  (action_journal.home_trash), and undo moves it back. Mail goes to Gmail's
  Trash, which keeps it for 30 days.
* Nothing is overwritten. A move or rename onto a name that is already taken
  is refused for that item, and the rest of the batch goes on.
* A card can be answered in words, typed or spoken (answer_card). The decision
  counts only if the owner's own words said yes or no, and only if they came
  after the card was raised: typed words by the chat gate's rule, spoken ones
  through the voice path's own (local_context.decide_by_voice).
* A result for the cloud voice model (QUIET) names counts and kinds, never a
  subject, sender, account, file or page Friday found
  (docs/reference/voice-tool-contract.md §5). The card lists them on screen.
"""
from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import threading
import time
from contextvars import ContextVar
from pathlib import Path, PurePosixPath

from agent_friday.services import action_journal as journal
from agent_friday.user_errors import UserFacingError, exception_text

_log = logging.getLogger("friday.item_actions")

#: The `handler` every organize card's payload carries; the decision hook acts
#: only on these.
HANDLER = "item_batch"
#: The checkpoint's own card kind for actions that are not a tool call.
APPROVAL_KIND = "governed_action"
#: A call naming this many items or more is a batch: one card for all of it.
BULK_FROM = 2
#: The owner's rule (2026-10): taking something away (trash, archive) waits for one card, even for one item.
TRASH_LIKE = ("trash", "archive")
#: The most items one call may change. A larger request is asked to narrow.
MAX_ITEMS = 500
#: How many items a card, a result or a spoken read-back names.
PREVIEW = 25
#: How long answer_card waits for an approved batch to finish before it says
#: the batch is still running. Voice has a hard limit per tool call.
WAIT_VOICE_S = 12.0
WAIT_CHAT_S = 45.0
#: How long the numbered choices an ambiguous page name gave can be picked
#: from by number (#2).
CHOICE_TTL_S = 900.0

#: True while a call's result goes to the cloud voice model. Its text then
#: names counts and kinds, never a subject, sender, account, file or page
#: Friday found (docs/reference/voice-tool-contract.md §5). The tool handlers
#: set it (agent._organize_call).
QUIET: ContextVar = ContextVar("item_actions_quiet", default=False)


def _quiet() -> bool:
    return bool(QUIET.get())


class Refused(UserFacingError):
    """Nothing was changed, for a reason that can be said to the owner."""


# ── Shared ──────────────────────────────────────────────────────────────────

def _plural(n: int, one: str, many: str | None = None) -> str:
    return "%d %s" % (n, one if n == 1 else (many or one + "s"))


def words_hash(text: str) -> str:
    """A short hash of the owner's words, kept on a card so an answer can be
    told apart from the words that raised it (no text is kept)."""
    return hashlib.sha256(re.sub(r"\s+", " ", str(text or "")).strip().lower()
                          .encode("utf-8")).hexdigest()[:12]


def _notify(title: str, body: str, kind: str = "info", priority: str = "") -> None:
    try:
        import agent_friday.notifications_engine as ne
        priority = priority or ("low" if kind == "info" else "medium")
        ne.push(title=title, body=body, priority=priority, kind=kind, source="actions",
                emitter="E49", dedupe_key="actions:%s:%s" % (kind, priority))
    except Exception as e:
        _log.info("could not notify (%s): %s", title, e)


def _tell_pages(domain: str, receipt_id: str) -> None:
    """News for the desktop: a list it shows may have changed."""
    try:
        from agent_friday.services import notice_registry as _nr
        _nr.bus_broadcast("E74", {"type": "items_changed", "domain": domain,
                                  "receipt_id": receipt_id}, kind="desktop")
    except Exception:
        pass


def _post_back(conversation_id: str | None, text: str, approval_id: str | None) -> None:
    """Put an approved batch's outcome in the conversation that asked for it."""
    cid = str(conversation_id or "").strip()
    if not cid:
        return
    try:
        from agent_friday.services import notice_registry as _nr
        _nr.transcript_add("E75", cid, {"role": "friday", "text": text, "ts": time.time(),
                                        "meta": {"kind": "approval_result", "approval_id": approval_id}})
    except Exception as e:
        _log.warning("could not post the outcome into %s: %s", cid, e)
        return
    try:
        from agent_friday.services import notice_registry as _nr
        _nr.bus_broadcast("E74", {"type": "approval_result", "conversation_id": cid,
                                  "approval_id": approval_id}, kind="chat")
    except Exception:
        pass


def _fingerprint(name: str, detail: dict) -> str:
    """The checkpoint's own fingerprint of an action (governance/action_gate)."""
    return hashlib.sha256(json.dumps({"a": name, "d": detail}, sort_keys=True,
                                     default=str).encode()).hexdigest()[:16]


def _action_name(domain: str, action: str) -> str:
    return "organize %s: %s" % (domain, action)


def _find_card(name: str, detail: dict) -> dict | None:
    """The newest card raised for exactly this change, whatever its state."""
    from agent_friday.services import approvals as ap
    prefix = "%s:%s" % (name, _fingerprint(name, detail))
    mine = [r for r in ap.list_approvals(kind=APPROVAL_KIND)
            if str(r.get("subject_id") or "") == prefix
            or str(r.get("subject_id") or "").startswith(prefix + ":")]
    mine.sort(key=lambda r: r.get("created_at") or 0)
    return mine[-1] if mine else None


#: What a card's own text may hold of its list: the store keeps 2000
#: characters of description. The page lists every item from the payload.
DESCRIPTION_BUDGET = 1700


def _listed(lines: list[str], budget: int = DESCRIPTION_BUDGET) -> str:
    out, used = [], 0
    for i, line in enumerate(lines):
        if used + len(line) + 1 > budget:
            out.append("\u2026and %d more" % (len(lines) - i))
            break
        out.append(line)
        used += len(line) + 1
    return "\n".join(out)


def _raise_card(domain: str, action: str, detail: dict, *, title: str, body: str,
                requested_by: str = "friday", replaces: str = "") -> dict:
    """Put a batch to the governance checkpoint. Normally that raises one card
    and nothing happens yet; the change runs when the owner approves it.

    `body` says what the action is in one short line (the harm check and the
    policy classifier read it); the items themselves ride in the payload as
    `lines`, which the card lists, and in the description for any surface
    that shows only text."""
    from agent_friday.governance import action_gate
    name = _action_name(domain, action)
    v = action_gate.authorize_external(
        name, detail, requested_by=requested_by or "friday", title=title[:200],
        description=("Nothing changes until you approve. Approving changes exactly "
                     "what this card lists, and the receipt keeps what undo needs.\n\n"
                     + _listed(detail.get("lines") or [])),
        action_description=body[:1000])
    if v.action == "deny":
        raise Refused("Friday's governance check held this: %s" % v.reason)
    card = _find_card(name, detail) or {}
    stopped = "stopped" in (v.reason or "")
    if v.action == "card" and (not card.get("approval_id") or (stopped and card.get("status") != "pending")):
        # The gate holds without a card while everything is stopped (and could in any other
        # case it waits): never tell the owner a card is waiting when none exists (BD-13).
        if stopped:
            raise Refused("everything is stopped (the owner pressed Stop), so nothing was proposed "
                          "and nothing changed; it can be asked again after they resume on "
                          "Friday's page")
        raise Refused("nothing was proposed: Friday's governance check made no card for this")
    if v.action == "allow":
        # An approved, unused card for exactly this change already existed and
        # the check just used it: run it now.
        _start(detail, card.get("approval_id"), action_gate.decision_ref_of(v))
        return {"status": "running", "approval_id": card.get("approval_id")}
    status = card.get("status") or "pending"
    out = {"status": "pending_approval" if status == "pending" else status,
           "approval_id": card.get("approval_id")}
    if replaces and status == "pending" and card.get("approval_id"):
        note = withdraw(replaces, card["approval_id"], detail.get("conversation_id"))
        if note:
            out["notes"] = [note]
    return out


def withdraw(card_id: str, by_card: str, conversation_id: str | None) -> str:
    """Withdraw one of Friday's pending organize cards that a changed card
    replaces, so only the owner's latest version can be approved. Nothing on
    the withdrawn card happens. Returns a note for the model ("" if there was
    nothing to withdraw)."""
    from agent_friday.services import approvals as ap
    cid = str(card_id or "").strip()
    if not cid or cid == by_card:
        return ""
    rec = ap.get_approval(cid)
    if not rec or (rec.get("payload") or {}).get("handler") != HANDLER:
        return "there was no organize card %s to withdraw" % cid
    asked_in = (rec.get("payload") or {}).get("conversation_id") or ""
    if conversation_id and asked_in and asked_in != conversation_id:
        return "card %s belongs to another conversation and was left alone" % cid
    if rec.get("status") != "pending":
        return "card %s was already %s" % (cid, rec.get("status"))
    _out, won = ap.decide_with_outcome(cid, "deny", decided_by="friday:withdrawn",
                                       note="replaced by %s, the changed request" % by_card)
    return ("the earlier card %s is withdrawn" % cid) if won else ""


# ── Mail ────────────────────────────────────────────────────────────────────

#: organize_email's actions: (gmail_mailbox's name for it, what the card asks
#: to do, what the receipt says was done).
EMAIL_ACTIONS = {
    "archive": ("archive", "archive", "archived"),
    "inbox": ("unarchive", "move back to the inbox", "moved back to the inbox"),
    "read": ("read", "mark as read", "marked read"),
    "unread": ("unread", "mark as unread", "marked unread"),
    "star": ("flag", "star", "starred"),
    "unstar": ("unflag", "unstar", "unstarred"),
    "label": ("label", "label", "labelled"),
    "unlabel": ("unlabel", "take the label off", "unlabelled"),
    "move": ("move", "move", "moved"),
    "trash": ("trash", "move to Trash", "moved to Trash"),
    "restore": ("untrash", "take out of Trash", "taken out of Trash"),
    "spam": ("spam", "report as spam", "reported as spam"),
    "not_spam": ("notspam", "mark as not spam", "marked not spam"),
}
_LABEL_ACTIONS = ("label", "unlabel", "move")
#: The owner's rule (2026-10): a change that is instantly undoable and takes nothing out of
#: the inbox runs at once, with a receipt and an Undo. Everything else about the mailbox
#: (archive, trash, spam, restore, move, back to the inbox) is one card per batch.
EMAIL_NO_CARD = ("read", "unread", "star", "unstar", "label", "unlabel")


def _mail_accounts(account: str = "") -> list[dict]:
    """The connected accounts with mail switched on, or the one `account` names
    (its id, label or address)."""
    from agent_friday.services import google_accounts as G
    recs = [r for r in G.list_accounts()
            if (r.get("services") or {}).get("gmail", True) and (r.get("mail") or {}).get("read")
            and (r.get("health") or {}).get("healthy", True)]
    want = str(account or "").strip().lower()
    if not want:
        return recs
    hit = [r for r in recs if want in (str(r.get("id") or "").lower(),
                                       str(r.get("label") or "").lower(),
                                       str(r.get("email") or "").lower())]
    if not hit:
        hit = [r for r in recs if want in str(r.get("email") or "").lower()
               or want in str(r.get("label") or "").lower()]
    if len(hit) > 1:
        if _quiet():
            raise Refused("%d accounts match %r; ask which one the user means" % (len(hit), account))
        raise Refused("more than one account matches %r: %s" % (
            account, ", ".join(r.get("label") or r.get("email") or r["id"] for r in hit)))
    return hit


def _account_name(rec: dict) -> str:
    return str(rec.get("label") or rec.get("email") or rec.get("id") or "an account")


def _search_threads(account_id: str, query: str, limit: int) -> tuple[list[str], bool]:
    """Conversation ids Gmail's own search matches, newest first, and whether
    there were more than `limit`."""
    from agent_friday.services import gmail_api
    from agent_friday.services import gmail_mailbox as gm
    svc = gm._read_svc(account_id)
    out, token = [], None
    while True:
        kw = {"userId": "me", "q": query, "maxResults": min(500, max(1, limit - len(out) + 1))}
        if token:
            kw["pageToken"] = token
        resp = gmail_api.execute(svc.users().threads().list(**kw))
        for t in resp.get("threads") or []:
            if t.get("id") and t["id"] not in out:
                out.append(t["id"])
        token = resp.get("nextPageToken")
        if len(out) > limit:
            return out[:limit], True
        if not token:
            return out, False


def _senders_of(msgs: list, cap: int = 3) -> tuple:
    """(names, lines) for the sender of each listed message: the distinct senders in order, up to ``cap``.
    ``names`` is what a readback, a spoken line or a chat history may carry; ``lines`` adds each address,
    for the card the owner reads on screen only (a display name is the sender's to choose)."""
    from email.utils import parseaddr
    seen, names, shown = set(), [], []
    for m in msgs:
        name, addr = parseaddr(str((m or {}).get("from") or ""))
        addr = _address(str((m or {}).get("from") or ""))
        who = _clean_row(name, 40) or _clean_row(addr.split("@")[0], 40) or "someone"
        if "@" in who:                     # a display name that is itself an address: the local part only
            who = _clean_row(who.split("@")[0], 40) or "a sender"
        key = addr or who.lower()
        if key in seen:
            continue
        seen.add(key)
        names.append(who)
        shown.append("%s <%s>" % (who, addr) if addr else "%s <address not shown>" % who)
        if len(names) >= cap:
            break
    return ", ".join(names), ", ".join(shown)


def _address(from_header: str) -> str:
    """The address in a From header, lower-cased, or '' when there is none that looks like one."""
    from email.utils import parseaddr
    addr = parseaddr(str(from_header or ""))[1].strip().lower()
    return addr[:120] if re.fullmatch(r"[^\s<>@,;]{1,64}@[^\s<>@,;]{1,120}", addr) else ""


def _thread_heads(account_id: str, tids: list[str]) -> dict:
    """{thread id: {"subject", "sender", "date"}} for a few conversations."""
    from agent_friday.services import gmail_api
    from agent_friday.services import gmail_mailbox as gm
    if not tids:
        return {}
    svc = gm._read_svc(account_id)
    got, _failed = gmail_api.batch_get(svc, tids, kind="threads", fmt="metadata",
                                       headers=["From", "Subject", "Date"])
    out = {}
    for tid, t in got.items():
        msgs = t.get("messages") or []
        first = msgs[0] if msgs else {}
        h = {x.get("name", "").lower(): x.get("value", "")
             for x in (first.get("payload") or {}).get("headers") or []}
        out[tid] = {"subject": (h.get("subject") or "(no subject)")[:140],
                    "sender": re.sub(r"\s*<[^>]*>\s*$", "", h.get("from") or "")[:80] or "someone",
                    "date": (h.get("date") or "")[:40], "messages": len(msgs)}
    return out


def _split_ids(thread_ids, accounts: list[dict]) -> dict:
    """{account id: [thread ids]} from ids that may carry their account
    ("account:thread"). An id without one belongs to the only account, or to
    whichever account has it."""
    from agent_friday.services import gmail_api
    from agent_friday.services import gmail_mailbox as gm
    by_key = {}
    for r in accounts:
        for k in (r.get("id"), r.get("label"), r.get("email")):
            if k:
                by_key[str(k).lower()] = r["id"]
    out: dict[str, list[str]] = {}
    loose = []
    for raw in thread_ids or []:
        s = str(raw or "").strip()
        if not s:
            continue
        head, sep, tail = s.rpartition(":")
        if sep and head.lower() in by_key and tail:
            out.setdefault(by_key[head.lower()], []).append(tail)
        else:
            loose.append(s)
    if loose and len(accounts) == 1:
        out.setdefault(accounts[0]["id"], []).extend(loose)
    elif loose:
        for tid in loose[:50]:
            for r in accounts:
                try:
                    svc = gm._read_svc(r["id"])
                    gmail_api.execute(svc.users().threads().get(userId="me", id=tid, format="minimal"))
                    out.setdefault(r["id"], []).append(tid)
                    break
                except Exception:
                    continue
    return {a: list(dict.fromkeys(t)) for a, t in out.items()}


#: A Laya card is bound to the messages shown; more than this many on one card goes the model's way.
MAX_LAYA_MESSAGES = 400


def _clean_row(value, limit: int) -> str:
    """A subject or sender as the card shows it: no control, bidi or zero-width characters
    (they can reorder or hide text so one row reads as another), one line, capped."""
    import unicodedata
    s = "".join(" " if unicodedata.category(c) in ("Zl", "Zp") else c
                for c in str(value or "") if unicodedata.category(c) not in ("Cc", "Cf", "Co", "Cn", "Cs")
                or c in "\t\n")
    return " ".join(s.split())[:limit]


def select_email(query: str = "", thread_ids=None, account: str = "",
                 limit: int = MAX_ITEMS) -> dict:
    """The conversations a request names, per account, with the first few
    described. Accounts that cannot be changed are named, not included."""
    query = str(query or "").strip()
    if not query and not thread_ids:
        raise Refused("say which mail: a Gmail search (from:, older_than:, label:) or conversation ids")
    accts = _mail_accounts(account)
    if not accts:
        raise Refused("no Gmail account is connected" if not account
                      else "no connected Gmail account matches %r" % account)
    from agent_friday.services import gmail_mailbox as gm
    per: dict[str, list[str]] = {}
    blocked, errors, truncated = [], [], False
    if thread_ids:
        per = _split_ids(thread_ids, accts)
    else:
        room = limit
        for r in accts:
            if room <= 0:
                truncated = True
                break
            try:
                tids, more = _search_threads(r["id"], query, room)
            except Exception as e:
                errors.append("%s: %s" % (_account_name(r), exception_text(e)))
                continue
            truncated = truncated or more
            if tids:
                per[r["id"]] = tids
                room -= len(tids)
    names = {r["id"]: _account_name(r) for r in accts}
    for acct in list(per):
        if not gm.can_modify(acct):
            blocked.append({"account": names.get(acct, acct), "count": len(per.pop(acct))})
    total = sum(len(t) for t in per.values())
    preview = []
    for acct, tids in per.items():
        if len(preview) >= PREVIEW:
            break
        want = tids[:PREVIEW - len(preview)]
        try:
            heads = _thread_heads(acct, want)
        except Exception:
            heads = {}
        for tid in want:
            h = heads.get(tid) or {}
            preview.append({"id": tid, "account_id": acct, "account": names.get(acct, acct),
                            "subject": _clean_row(h.get("subject"), 200) or "(conversation %s)" % tid,
                            "sender": _clean_row(h.get("sender"), 80), "date": h.get("date") or ""})
    return {"accounts": per, "count": total, "preview": preview, "blocked": blocked,
            "errors": errors, "truncated": truncated, "query": query}


def _senders(preview: list[dict], n: int = 3) -> list[tuple[str, int]]:
    counts: dict[str, int] = {}
    for p in preview:
        s = (p.get("sender") or "").strip()
        if s:
            counts[s] = counts.get(s, 0) + 1
    return sorted(counts.items(), key=lambda kv: (-kv[1], kv[0]))[:n]


def _email_words(action: str, label: str, count: int) -> tuple[str, str]:
    """(what to do, as a card title fragment) for an email action."""
    verb = EMAIL_ACTIONS[action][1]
    what = _plural(count, "conversation")
    if action == "label":
        return verb, "label %s \u201c%s\u201d" % (what, label)
    if action == "unlabel":
        return verb, "take the label \u201c%s\u201d off %s" % (label, what)
    if action == "move":
        return verb, "move %s to \u201c%s\u201d" % (what, label)
    return verb, "%s %s" % (verb, what)


def email_readback(sel: dict, action: str, label: str = "", room_mode: bool = False) -> str:
    """One sentence Friday can say about the batch before the owner decides.
    With several people in the room it names no sender and no subject: the
    list is on the owner's screen, and the room hears only the shape of it."""
    n = sel["count"]
    _verb, doing = _email_words(action, label, n)
    if room_mode or _quiet():
        return "I found %s; the list is on your screen. Shall I %s?" % (_plural(n, "conversation"), doing)
    who = _senders(sel["preview"])
    lead = ""
    if who:
        lead = ", mostly from " + " and ".join(s for s, _c in who[:2])
    subj = [p["subject"] for p in sel["preview"][:2] if p.get("subject")]
    like = (" \u2014 like \u201c%s\u201d" % "\u201d and \u201c".join(subj)) if subj else ""
    return "I found %s%s%s. Shall I %s?" % (_plural(n, "conversation"), lead, like, doing)


def _tell_held(detail: dict, state: str, receipt_id: str = "", card_id: str = "") -> None:
    """Tell the page which rows a screen-bound batch holds, and how it ended: `held` (a card
    waits for the owner), `done` (it ran; the receipt feeds the Undo) or `declined` (the
    ticks stay). Only batches made from the owner's on-screen selection carry refs. Never
    raises, never waits: the change has already happened or been refused."""
    refs = list(detail.get("refs") or [])
    if not refs:
        return
    try:
        from agent_friday.services import notice_registry as _nr
        from agent_friday.services import screen_stage
        _nr.bus_push("E71", [{"type": "held", "workspace": detail.get("stage_ws") or "messages", "card_id": card_id,
                              "refs": refs, "state": state, "action": detail.get("action") or "",
                              "receipt_id": receipt_id, "selection_id": detail.get("selection_id") or ""}])
        screen_stage.log_counts("held_" + state, detail.get("stage_ws") or "messages", len(refs))
    except Exception:
        pass


def propose_email(action: str, *, query: str = "", thread_ids=None, account: str = "",
                  label: str = "", why: str = "", conversation_id: str | None = None,
                  owner_words: str = "", requested_by: str = "friday", room_mode: bool = False,
                  replaces: str = "", refs=None, selection_id: str = "",
                  stage_rev: int = 0, rule: str = "", laya_card: bool = False,
                  viewed_at: float | None = None) -> dict:
    """Find the mail a request names and raise ONE card to change all of it.

    `refs` (with `selection_id` and `stage_rev`) bind the batch to what the owner saw ticked:
    `thread_ids` are exactly those conversations, nothing is searched, and the card keeps the
    refs so the page can hold those rows until the owner answers. A mark-read, star or label
    change (EMAIL_NO_CARD) runs at once and returns its receipt.

    `laya_card` (Laya's safe writes, services/laya_safe_writes) only ever ADDS: the change waits
    for ONE card even when it is a no-card kind, it must be on Laya's reversible list, and a label
    must already exist (Laya never makes one). Nothing here can skip a card."""
    action = str(action or "").strip().lower().replace(" ", "_").replace("-", "_")
    if action not in EMAIL_ACTIONS:
        raise Refused("organize_email can: " + ", ".join(EMAIL_ACTIONS))
    label = str(label or "").strip()[:225]
    if action in _LABEL_ACTIONS and not label:
        raise Refused("say which label")
    if laya_card:
        from agent_friday.services import laya_safe_writes as _lsw
        try:
            _lsw.guard_card(action, laya_card=True)
        except _lsw.Refusal as e:
            raise Refused(str(e))
        query = ""
    sel = select_email(query, thread_ids, account)
    if laya_card and action in _LABEL_ACTIONS:
        for acct in sel["accounts"]:
            if _label_id(acct, label, create=False)[0] is None:
                raise Refused("there is no label called \u201c%s\u201d in that mailbox; Laya does not make labels"
                              % label)
    messages, who_lines, newer_n = {}, {}, 0
    if laya_card:
        # The card is bound to the MESSAGES the owner could have seen, not the conversations: a reply
        # that arrives before the owner approves is not changed, a message that arrived after their
        # screen last showed the list is left out (and the card says so), and undo has an exact record.
        from agent_friday.services import gmail_mailbox as _gm
        since_ms = int(float(viewed_at) * 1000) if viewed_at else None
        keep = {}
        try:
            for acct, tids in sel["accounts"].items():
                snap = _gm.snapshot_messages(acct, tids)
                for tid in tids:
                    msgs = snap.get(tid) or []
                    old = [m for m in msgs if not (since_ms and m.get("ts") and m["ts"] > since_ms)]
                    newer_n += len(msgs) - len(old)
                    if not old:
                        continue                    # nothing in it was on the owner's screen: left out whole
                    messages.setdefault(acct, {})[tid] = [m["id"] for m in old]
                    who_lines[(acct, tid)] = _senders_of(old)
                    keep.setdefault(acct, []).append(tid)
        except Exception as e:
            raise Refused("Laya could not read those conversations message by message, so she did not "
                          "put a change on a card (%s)" % exception_text(e))
        if not keep:
            raise Refused("everything in those conversations arrived after your screen last showed them, "
                          "so Laya left them out; point at them again")
        if sum(len(v) for per in messages.values() for v in per.values()) > MAX_LAYA_MESSAGES:
            raise Refused("those conversations hold too many messages for Laya to put on one card; "
                          "the model path can take it")
        sel["accounts"] = keep
        sel["count"] = sum(len(t) for t in keep.values())
        sel["preview"] = [dict(p, sender=who_lines[(p["account_id"], p["id"])][0])
                          for p in sel["preview"] if (p["account_id"], p["id"]) in who_lines]
    n = sel["count"]
    notes = []
    if newer_n:
        notes.append("%s not included: %s arrived after your screen last showed the list"
                     % (_plural(newer_n, "newer message"), "it" if newer_n == 1 else "they"))
    for b in sel["blocked"]:
        notes.append("%s in %s left alone: that account has not allowed Friday to change "
                     "its mailbox (Settings \u2192 Connections: reconnect with sending)"
                     % (_plural(b["count"], "conversation"),
                        "one account" if _quiet() else b["account"]))
    if _quiet() and sel["errors"]:
        notes.append("%s could not be searched" % _plural(len(sel["errors"]), "account"))
    elif sel["errors"]:
        notes += ["%s could not be searched" % e for e in sel["errors"]]
    if n == 0:
        return {"status": "nothing", "count": 0, "notes": notes,
                "text": "Nothing to change: no conversation matches%s." % (
                    (" " + sel["query"]) if sel["query"] else "")
                + ("" if not notes else " " + "; ".join(notes) + ".")}
    def _who(p):
        if laya_card:       # the card on screen names each listed message's sender with the address; nothing
            return who_lines[(p["account_id"], p["id"])][1]     # spoken or stored in a chat does
        return p.get("sender") or ""
    lines = ["%s%s" % (p["subject"], (" \u2014 " + _who(p)) if _who(p) else "")
             for p in sel["preview"][:PREVIEW]]
    if n > len(lines):
        lines.append("\u2026and %d more" % (n - len(lines)))
    detail = {"handler": HANDLER, "domain": "email", "action": action, "label": label,
              "query": sel["query"], "accounts": sel["accounts"], "count": n,
              "preview": sel["preview"], "lines": lines, "conversation_id": conversation_id or "",
              "asked_with": words_hash(owner_words), "why": str(why or "").strip()[:300]}
    if refs:
        detail.update(refs=[str(r) for r in refs][:MAX_ITEMS], selection_id=str(selection_id or "")[:40],
                      stage_rev=int(stage_rev or 0))
    if laya_card:
        detail["messages"] = messages
        detail["newer_not_included"] = newer_n
        detail["origin"] = "laya_safe_write"
        detail["laya_rule"] = str(rule or "")[:80]
        requested_by = "laya:safe_write"        # the approval and the signed gate receipt say who asked
    _verb, doing = _email_words(action, label, n)
    if action in EMAIL_NO_CARD and not laya_card:
        rec = run_email(detail, card_free=True)
        _tell_held(detail, "done", receipt_id=rec.get("receipt_id") or "")
        _tell_pages("email", rec.get("receipt_id") or "")
        return {"status": rec.get("status") or "complete", "count": n, "receipt_id": rec.get("receipt_id"),
                "text": rec.get("said") or rec.get("summary") or "", "notes": notes,
                "readback": rec.get("said") or "", "truncated": sel["truncated"]}
    title = "Friday wants to " + doing
    said = [("Found with the Gmail search: " + sel["query"][:300]) if sel["query"]
            else "The conversations Friday named."]
    if sel["truncated"]:
        said.append("The search matched more than %d; only these %d are in this batch." % (MAX_ITEMS, n))
    if rule:
        said.append("Selected on screen: %s." % rule)
    if laya_card:
        said.append("This covers the %d messages in these conversations as they are now; a reply that "
                    "arrives before you approve is not changed." % sum(
                        len(m) for per in messages.values() for m in per.values()))
    if laya_card and newer_n:
        said.append("%s that arrived after your screen last showed this list %s left out."
                    % (_plural(newer_n, "newer message"), "is" if newer_n == 1 else "are"))
    if detail["why"]:
        said.append("Why (Friday's words): " + detail["why"])
    if laya_card:
        from agent_friday.services import laya_safe_writes as _lsw2
        if _lsw2.mode() != "on":
            raise Refused("Laya's safe writes were turned off while this card was being made, so there is none")
    card = _raise_card("email", action, detail, title=title, body=" ".join(said),
                       requested_by=requested_by, replaces=replaces)
    if laya_card:
        from agent_friday.services import laya_safe_writes as _lsw2
        if _lsw2.mode() != "on":            # turned off in the instant between the check and the store
            _lsw2.expire_pending_cards()
    if card.get("status") == "pending_approval":
        _tell_held(detail, "held", card_id=card.get("approval_id") or "")
    out = {**card, "count": n, "readback": email_readback(sel, action, label, room_mode),
           "preview": [{"subject": p["subject"], "sender": p["sender"]} for p in sel["preview"][:5]],
           "notes": notes + (card.get("notes") or []), "truncated": sel["truncated"]}
    return out


def _label_id(account_id: str, name: str, create: bool) -> tuple[str | None, bool]:
    """(label id, whether it was created now) for a label by name."""
    from agent_friday.services import gmail_mailbox as gm
    low = name.strip().lower()
    for lab in gm.list_labels(account_id):
        if str(lab.get("name") or "").strip().lower() == low:
            return lab["id"], False
    if not create:
        return None, False
    return gm.create_label(account_id, name)["id"], True


def run_email(detail: dict, approval_id: str | None = None, card_free: bool = False) -> dict:
    """Carry out an approved mail batch: exactly the conversations it lists. ``card_free`` marks a change the
    owner's rule lets run with no card (EMAIL_NO_CARD): its receipt says so and carries the turn id, the
    count and the message ids (never a subject), which the turn receipt then lists."""
    from agent_friday.services import gmail_mailbox as gm
    action = detail["action"]
    gm_action, _ask, past = EMAIL_ACTIONS[action]
    label = detail.get("label") or ""
    preview = {(p.get("account_id"), p.get("id")): p for p in detail.get("preview") or []}
    items, changed_all, created, created_ids = [], {}, [], {}
    for acct, tids in (detail.get("accounts") or {}).items():
        laya = detail.get("origin") == "laya_safe_write"
        # A card Laya raised changes only the messages it listed and only what it can put back exactly. A change
        # made with no card is held to the same exactness: a conversation that cannot be read message by message
        # first is refused, never run in a way Undo could not reverse.
        exact = ({"only": (detail.get("messages") or {}).get(acct) or {}, "exact_only": True} if laya
                 else ({"exact_only": True} if card_free else {}))
        try:
            if action in _LABEL_ACTIONS:
                # A card Laya raised never makes a label (a label that vanished while it waited fails).
                lid, made = _label_id(acct, label, create=(action != "unlabel"
                                                           and detail.get("origin") != "laya_safe_write"))
                if made:
                    created.append(label)
                    created_ids[acct] = lid
                if lid is None:
                    raise Refused("there is no label called \u201c%s\u201d" % label)
                if action == "unlabel":
                    res = gm.modify_threads(acct, tids, (), (lid,), **exact)
                else:
                    res = gm.modify_threads(acct, tids, (lid,), ("INBOX",) if action == "move" else (), **exact)
            else:
                res = gm.apply_action(acct, tids, gm_action, **exact)
        except Exception as e:
            why = getattr(e, "user_message", None) or exception_text(e)
            res = {"changed": {}, "failed": {t: why for t in tids}}
        changed = res.get("changed") or {}
        if changed:
            changed_all[acct] = changed
        for t in tids:
            p = preview.get((acct, t)) or {}
            items.append({"id": t, "account_id": acct, "subject": p.get("subject"),
                          "sender": p.get("sender"), "ok": t in changed,
                          "error": (res.get("failed") or {}).get(t)})
    n = len(items)
    ok = sum(1 for i in items if i["ok"])
    status = "complete" if ok == n else ("partial" if ok else "failed")
    summary = "%s %s" % (past[0].upper() + past[1:], _plural(ok, "conversation"))
    if action in _LABEL_ACTIONS:
        summary += " (\u201c%s\u201d)" % label
    if ok < n:
        summary += "; %d could not be changed" % (n - ok)
    said = "%s %s%s." % (past[0].upper() + past[1:], _plural(ok, "conversation"),
                         ("; %d could not be changed" % (n - ok)) if ok < n else "")
    if created:
        summary += "; made the label \u201c%s\u201d" % created[0]
    extra = {"query": detail.get("query") or "", "said": said, **_laya_receipt(detail)}
    undo_rec = {"email": changed_all} if changed_all else {}
    if created_ids:
        undo_rec["created_labels"] = created_ids
    if card_free:
        extra["card_free"] = True
        extra["labels_created"] = list(created)
        extra["turn_id"] = _current_turn_id()
        extra["count"] = ok
        extra["message_ids"] = {acct: {tid: sorted((ch.get("messages") or {}).keys())
                                       for tid, ch in per.items()} for acct, per in changed_all.items()}
    return journal.record("organize_email", action, "email", items=items, summary=summary + ".",
                          status=status, undo=undo_rec,
                          approval_id=approval_id, conversation_id=detail.get("conversation_id"),
                          extra=extra)


def _current_turn_id():
    try:
        from agent_friday.services import turn_plan
        return turn_plan.current_turn_id()
    except Exception:
        return None


def _laya_receipt(detail: dict) -> dict:
    """The journal's Laya receipt for a batch Laya proposed: who proposed it, on which rung,
    and how the rows were chosen. Nothing for a batch she did not."""
    if detail.get("origin") != "laya_safe_write":
        return {}
    return {"origin": "laya_safe_write",
            "laya": {"by": "laya:safe_write", "rung": "R0 rules", "rows_chosen": detail.get("laya_rule") or "",
                     "approved_by": "owner"}}


def undo_email(receipt: dict, approval_id: str | None = None) -> dict:
    """Reverse exactly what a mail receipt changed."""
    from agent_friday.services import gmail_mailbox as gm
    changed = (receipt.get("undo") or {}).get("email") or {}
    failed_n, inexact_n, total = 0, 0, 0
    for acct, ch in changed.items():
        total += len(ch)
        try:
            bad = (gm.undo(acct, ch) or {}).get("failed") or {}
            failed_n += len(bad)
            inexact_n += sum(1 for why in bad.values() if why == gm.UNDO_INEXACT)
        except Exception:
            failed_n += len(ch)
    back = total - failed_n
    # A conversation whose exact state was never recorded is not "put back": the owner is told
    # that undo cannot be exact for it, not that it failed at random.
    tail = ""
    if failed_n:
        tail = "; %d could not be" % failed_n
        if inexact_n:
            tail += " (%d can't be undone exactly)" % inexact_n
    # A label that change created goes with it when nothing is left in it; one that still holds mail stays,
    # and the owner is told.
    for acct, lid in ((receipt.get("undo") or {}).get("created_labels") or {}).items():
        try:
            gone = bool(gm.delete_label_if_empty(acct, lid))
        except Exception:
            gone = False
        tail += "; removed the label it created" if gone else "; the label it created was left in place"
    journal.update(receipt["receipt_id"], undone=failed_n == 0, undone_at=time.time(),
                   undo_failed=failed_n)
    return journal.record("undo_action", "undo", "email",
                          items=[{"receipt_id": receipt["receipt_id"]}],
                          summary="Put back %s%s." % (_plural(back, "conversation"), tail),
                          status="complete" if not failed_n else ("partial" if back else "failed"),
                          approval_id=approval_id,
                          conversation_id=(receipt.get("run") or {}).get("conversation_id"),
                          extra={"said": "Put back %s%s." % (_plural(back, "conversation"), tail)})


# ── Files ───────────────────────────────────────────────────────────────────

FILE_ACTIONS = ("move", "rename", "trash", "new_folder")

#: Folder names a cloud client keeps in sync with its servers.
_SYNCED = re.compile(r"(?i)^(onedrive( - .+)?|dropbox|google drive|my drive|icloud ?drive|box)$")


def _sf():
    from agent_friday.services import studio_files
    return studio_files


def _roots_words() -> str:
    return "Documents, Downloads, Desktop, Creations or Projects"


def file_ref(text: str) -> tuple[str, str]:
    """(root id, path inside it) for 'Documents/Taxes/w2.pdf',
    'documents:Taxes/w2.pdf' or a full path inside one of the folders."""
    sf = _sf()
    s = str(text or "").strip().strip('"').strip("'").strip()
    if not s:
        raise Refused("a file needs a name")
    rmap = sf.roots()
    p = Path(os.path.expanduser(s))
    if p.is_absolute():
        best = None
        for rid, root in rmap.items():
            try:
                rel = p.resolve(strict=False).relative_to(Path(root).resolve())
            except (ValueError, OSError):
                continue
            if best is None or len(rel.parts) < len(best[1].parts):
                best = (rid, rel)
        if best is None:
            raise Refused("%s is not in %s" % (p.name or s, _roots_words()))
        return best[0], PurePosixPath(*best[1].parts).as_posix() if best[1].parts else ""
    s = s.replace("\\", "/").strip("/")
    head, _sep, rest = s.partition("/")
    if ":" in head:
        head, _c, first = head.partition(":")
        rest = "/".join(x for x in (first, rest) if x)
    key = head.strip().lower()
    for rid in rmap:
        if key in (rid, sf.ROOT_LABELS.get(rid, rid).lower()):
            return rid, rest.strip("/")
    raise Refused("start the path with the folder it is in (%s): %s" % (_roots_words(), s))


def _root_synced(root_id: str) -> bool:
    try:
        root = Path(_sf().roots()[root_id]).resolve()
    except Exception:
        return False
    return any(_SYNCED.match(part) for part in root.parts)


def _dest_folder(dest: str) -> tuple[str, str, list[str]]:
    """(root, folder path, the folder names that do not exist yet) for a
    destination. Its nearest existing folder must be one Friday may show."""
    sf = _sf()
    rid, rel = file_ref(dest)
    parts = [x for x in rel.split("/") if x]
    missing: list[str] = []
    while True:
        try:
            got = sf.resolve(rid, "/".join(parts))
            if not got.is_dir():
                raise Refused("%s is a file, not a folder" % got.name)
            break
        except sf.Denied as e:
            if str(getattr(e, "user_message", "") or e) != "no such file" or not parts:
                raise Refused(str(getattr(e, "user_message", "") or e))
            missing.insert(0, parts.pop())
    for name in missing:
        _valid_name(name, is_dir=True)
    return rid, "/".join(parts + missing), missing


def _valid_name(name: str, *, is_dir: bool = False, old: Path | None = None) -> str:
    sf = _sf()
    try:
        name = sf._valid_new_name(name)
    except sf.Denied as e:
        raise Refused(str(getattr(e, "user_message", "") or e))
    if is_dir:
        from agent_friday.services import open_safety
        if open_safety._SHELL_JUNCTION.search(name):
            raise Refused("that folder name would make it a shell object")
        return name
    if old is not None and old.is_file():
        new_ext, old_ext = Path(name).suffix.lower(), old.suffix.lower()
        if not new_ext and old_ext:
            return name + old.suffix
        if new_ext != old_ext:
            from agent_friday.services import open_safety
            if new_ext not in open_safety.SAFE_OPEN_EXTENSIONS:
                raise Refused("renaming %s to %s would change what kind of file it is; "
                              "keep %s" % (old.name, name, old.suffix or "no extension"))
    return name


def _parse_moves(moves) -> list[tuple[str, str]]:
    out = []
    for m in moves or []:
        src, sep, dest = str(m or "").partition("=>")
        if not sep or not src.strip() or not dest.strip():
            raise Refused('each move reads "item => folder": %s' % m)
        out.append((src.strip(), dest.strip()))
    return out


def plan_files(action: str, items=None, to: str = "", new_name: str = "", moves=None) -> list[dict]:
    """The exact changes a request means, checked against the folders Friday
    may show. Raises Refused for anything it cannot plan."""
    sf = _sf()
    action = str(action or "").strip().lower()
    if action not in FILE_ACTIONS:
        raise Refused("organize_files can: " + ", ".join(FILE_ACTIONS))
    if action == "new_folder":
        if not to:
            raise Refused("say where the new folder goes, e.g. Documents/Taxes 2025")
        rid, rel, missing = _dest_folder(to)
        if not missing:
            raise Refused("that folder already exists")
        return [{"op": "folder", "root": rid, "path": rel, "name": missing[-1],
                 "make": missing}]
    pairs = _parse_moves(moves) if moves else [(i, to) for i in (items or [])]
    if not pairs:
        raise Refused("say which files")
    if len(pairs) > MAX_ITEMS:
        raise Refused("that is %d files; do at most %d at a time" % (len(pairs), MAX_ITEMS))
    if action == "rename" and len(pairs) != 1:
        raise Refused("rename one file at a time")
    ops, seen, landing = [], set(), set()
    for src, dest in pairs:
        rid, rel = file_ref(src)
        if not rel:
            raise Refused("a whole top-level folder cannot be changed")
        try:
            path = sf.resolve(rid, rel)
        except sf.Denied as e:
            raise Refused("%s: %s" % (src, getattr(e, "user_message", "") or e))
        key = (rid, rel.lower())
        if key in seen:
            continue
        seen.add(key)
        op = {"op": action, "root": rid, "path": rel, "name": path.name, "dir": path.is_dir()}
        if action == "move":
            if not dest:
                raise Refused("say which folder to move it to")
            drid, drel, missing = _dest_folder(dest)
            target_rel = "/".join(x for x in (drel, path.name) if x)
            if (drid, target_rel.lower()) == key:
                raise Refused("%s is already there" % path.name)
            if drid == rid and (drel.lower() + "/").startswith(rel.lower() + "/"):
                raise Refused("a folder cannot go inside itself")
            op.update(to_root=drid, to_path=target_rel, make=missing)
        elif action == "rename":
            name = _valid_name(new_name, is_dir=path.is_dir(), old=path)
            parent = str(PurePosixPath(rel).parent)
            op.update(to_root=rid, to_path=name if parent in ("", ".") else parent + "/" + name,
                      make=[])
        if action in ("move", "rename"):
            spot = (op["to_root"], op["to_path"].lower())
            if spot in landing:
                raise Refused("two items called %s would land in the same place"
                              % PurePosixPath(op["to_path"]).name)
            landing.add(spot)
            if not op.get("make") and _abs(op["to_root"], op["to_path"]).exists():
                folder = str(PurePosixPath(op["to_path"]).parent).strip(".") or \
                    sf.ROOT_LABELS.get(op["to_root"], op["to_root"])
                raise Refused("%s already has something called %s; nothing is overwritten"
                              % (folder, PurePosixPath(op["to_path"]).name))
        ops.append(op)
    return ops


def classify_files(args: dict) -> tuple[str, str]:
    """(INTERNAL|OUTWARD, why) for an organize_files call. One local change
    Friday can undo is internal; trashing (even one file), a batch, anything
    in the code projects, and a move into a folder a cloud client syncs wait
    for a card."""
    a = args or {}
    try:
        if str(a.get("action") or "").lower() in TRASH_LIKE:
            return "outward", "trashing a file waits for one card"
        n = len(_parse_moves(a.get("moves"))) if a.get("moves") else len(a.get("items") or [])
        if str(a.get("action") or "").lower() == "new_folder":
            n = 1
        if n >= BULK_FROM:
            return "outward", "a batch of %d waits for one card" % n
        places = []
        for s in list(a.get("items") or []) + [m.split("=>")[0] for m in a.get("moves") or []]:
            places.append(file_ref(s))
        dests = [file_ref(a["to"])] if a.get("to") else []
        dests += [file_ref(m.split("=>", 1)[1]) for m in a.get("moves") or [] if "=>" in m]
        roots = {r for r, _p in places} | {r for r, _p in dests}
        if "projects" in roots:
            return "outward", "it changes files in the code projects"
        if any(_root_synced(r) for r, _p in dests) and not all(_root_synced(r) for r, _p in places):
            return "outward", "it moves a file into a folder a cloud service syncs"
        return "internal", "one local change Friday can undo"
    except Exception as e:
        return "outward", "the change could not be classified (%s)" % e


def _file_words(ops: list[dict]) -> tuple[str, list[str]]:
    sf = _sf()
    lab = lambda r: sf.ROOT_LABELS.get(r, r)  # noqa: E731
    lines = []
    for o in ops:
        if o["op"] == "move":
            lines.append("- %s \u2192 %s/%s" % (o["name"], lab(o["to_root"]),
                                               str(PurePosixPath(o["to_path"]).parent).strip(".")))
        elif o["op"] == "rename":
            lines.append("- %s \u2192 %s" % (o["name"], PurePosixPath(o["to_path"]).name))
        elif o["op"] == "trash":
            lines.append("- %s (%s)" % (o["name"], lab(o["root"])))
        else:
            lines.append("- new folder %s/%s" % (lab(o["root"]), o["path"]))
    kinds = {o["op"] for o in ops}
    n = len(ops)
    if kinds == {"move"}:
        doing = "move %s" % _plural(n, "item")
    elif kinds == {"trash"}:
        doing = "move %s to Friday's trash" % _plural(n, "item")
    elif kinds == {"rename"}:
        doing = "rename %s" % ops[0]["name"]
    else:
        doing = "make a folder"
    return doing, lines


def _abs(root_id: str, rel: str) -> Path:
    root = Path(_sf().roots()[root_id]).resolve()
    return root.joinpath(*[x for x in rel.split("/") if x])


def run_files(ops: list[dict], *, approval_id: str | None = None,
              conversation_id: str | None = None, receipt_id: str | None = None) -> dict:
    """Carry out planned file changes, re-checking each path now: an approval
    covers a change to a file that is still one Friday may show."""
    sf = _sf()
    rid_receipt = receipt_id or journal.new_id()
    items = []
    for o in ops:
        it = {"op": o["op"], "root": o["root"], "path": o["path"], "name": o.get("name"), "ok": False}
        try:
            if o["op"] == "folder":
                parent = "/".join(o["path"].split("/")[:-len(o["make"])])
                base = sf.resolve(o["root"], parent)
                made = []
                cur = base
                for name in o["make"]:
                    cur = cur / _valid_name(name, is_dir=True)
                    cur.mkdir()
                    made.append(cur)
                it.update(ok=True, made=[str(PurePosixPath(parent, *o["make"][:i + 1]))
                                         for i in range(len(made))],
                          verified=all(m.is_dir() for m in made))     # read back (NS-4.6-1)
            else:
                src = sf.resolve(o["root"], o["path"])
                if o["op"] == "trash":
                    dst = journal.home_trash(rid_receipt) / "files" / o["root"] / o["path"]
                    journal.safe_move(src, dst)
                    it.update(ok=True, trash=dst.relative_to(journal.home_trash(rid_receipt)).as_posix(),
                              verified=dst.exists() and not src.exists())     # read back (NS-4.6-1)
                else:
                    folder = [x for x in o["to_path"].split("/")[:-1] if x]
                    made = []
                    if o.get("make"):
                        have = folder[:len(folder) - len(o["make"])]
                        cur = sf.resolve(o["to_root"], "/".join(have))
                        for name in o["make"]:
                            cur = cur / _valid_name(name, is_dir=True)
                            have = have + [name]
                            if not cur.exists():
                                cur.mkdir()
                                made.append("/".join(have))
                    dest_parent = sf.resolve(o["to_root"], "/".join(folder))
                    target = dest_parent / o["to_path"].split("/")[-1]
                    if target.exists():
                        raise Refused("%s already has something called %s" % (
                            dest_parent.name or o["to_root"], target.name))
                    if src.is_dir() and os.stat(src).st_dev != os.stat(dest_parent).st_dev:
                        raise Refused("a folder cannot move to another drive here; move its files")
                    journal.safe_move(src, target)
                    it.update(ok=True, to_root=o["to_root"], to_path=o["to_path"], made=made,
                              verified=target.exists() and not src.exists())     # read back (NS-4.6-1)
        except Exception as e:
            it["error"] = str(getattr(e, "user_message", "") or exception_text(e))[:200]
        items.append(it)
    ok = sum(1 for i in items if i["ok"])
    n = len(items)
    # A change the disk does not show is not done, whatever the move call returned (NS-4.6-1). It stays
    # in the undo list (the call may have changed something), but is named and the receipt is partial.
    unread = [i for i in items if i["ok"] and not i.get("verified")]
    doing, _lines = _file_words(ops)
    if unread:
        summary = "%d of %d done (%s); I could not confirm %s on disk" % (
            n - len(unread), n, doing, ", ".join(str(i.get("name") or i.get("path")) for i in unread[:5]))
    elif ok == n:
        summary = "Done: %s." % doing
    else:
        summary = "%d of %d done (%s); %s" % (ok, n, doing, next((i["error"] for i in items if not i["ok"]), ""))
    status = "complete" if ok == n and not unread else ("partial" if ok else "failed")
    op0 = ops[0]["op"] if ops else ""
    said = {"move": "Moved %s", "rename": "Renamed %s", "trash": "Moved %s to Friday's trash",
            "folder": "Made %s"}.get(op0, "Changed %s") % _plural(ok, "folder" if op0 == "folder" else "item")
    if ok < n:
        said += "; %d could not be changed (the reason is in System, Changes Friday made)" % (n - ok)
    if unread:
        said += "; %d could not be found on disk afterwards" % len(unread)
    said += "."
    return journal.record("organize_files", ops[0]["op"] if ops else "", "files", items=items,
                          summary=summary, status=status,
                          undo={"files": [i for i in items if i["ok"]]} if ok else {},
                          approval_id=approval_id, conversation_id=conversation_id,
                          receipt_id=rid_receipt, extra={"said": said})


def undo_files(receipt: dict) -> dict:
    """Put back what a file receipt did, newest change first. A place that has
    been taken since is left alone and named."""
    rid = receipt["receipt_id"]
    back, failed = 0, []
    for it in reversed((receipt.get("undo") or {}).get("files") or []):
        try:
            if it["op"] == "folder":
                for rel in reversed(it.get("made") or []):
                    p = _abs(it["root"], rel)
                    if p.is_dir() and not any(p.iterdir()):
                        p.rmdir()
                back += 1
                continue
            original = _abs(it["root"], it["path"])
            if it["op"] == "trash":
                current = journal.home_trash(rid) / it["trash"]
            else:
                current = _abs(it["to_root"], it["to_path"])
            if not current.exists():
                raise Refused("%s is no longer where Friday put it" % (it.get("name") or current.name))
            _sf().resolve(it["root"], "/".join(it["path"].split("/")[:-1]))
            journal.safe_move(current, original)
            for rel in reversed(it.get("made") or []):
                p = _abs(it.get("to_root") or it["root"], rel)
                if p.is_dir() and not any(p.iterdir()):
                    p.rmdir()
            back += 1
        except Exception as e:
            failed.append("%s: %s" % (it.get("name") or it.get("path"),
                                      str(getattr(e, "user_message", "") or exception_text(e))[:120]))
    journal.update(rid, undone=not failed, undone_at=time.time(), undo_failed=len(failed))
    return journal.record("undo_action", "undo", "files", items=[{"receipt_id": rid}],
                          summary="Put back %s.%s" % (_plural(back, "item"),
                                                      (" Not put back: " + "; ".join(failed[:3])) if failed else ""),
                          status="complete" if not failed else ("partial" if back else "failed"),
                          conversation_id=(receipt.get("run") or {}).get("conversation_id"),
                          extra={"said": "Put back %s%s." % (
                              _plural(back, "item"),
                              "; %d could not be" % len(failed) if failed else "")})


# ── Wiki ────────────────────────────────────────────────────────────────────

WIKI_ACTIONS = ("move", "rename", "tag", "untag", "archive", "trash")
ARCHIVE_DIR = "_archived"

_WIKILINK = re.compile(r"\[\[([^\]|#]+?)((?:[|#][^\]]*?)?)\]\]")
# The wiki graph's own link grammar (knowledge_graph/wiki_graph): a page name
# may hold spaces, "[x](../people/Dana Smith.md)".
_MDLINK = re.compile(r"(\[[^\]]*?\]\()([^)\n]+?\.md)((?:#[^)\n]*)?\))")
_FRONT = re.compile(r"\A---(\r?\n)(.*?)\r?\n---(?:\r?\n|\Z)", re.S)
_TAG_OK = re.compile(r"^[\w][\w\-/.]{0,48}$", re.U)


def _we():
    from agent_friday.services import wiki_engine
    return wiki_engine


def _wiki_root() -> Path:
    return Path(_we().WIKI_DIR).resolve()


def _slug(s: str) -> str:
    return str(s or "").strip().lower().replace(" ", "-").replace("_", "-")


def _pages() -> list[Path]:
    from agent_friday.services.knowledge_graph.wiki_graph import list_wiki_pages
    return list_wiki_pages(_wiki_root())


def _rel(p: Path) -> str:
    return p.resolve().relative_to(_wiki_root()).as_posix()


#: The pages an ambiguous name fitted, per conversation: (when, paths), so a
#: later "#2" names the second.
_CHOICES: dict[str, tuple[float, list[str]]] = {}


def _choice_key() -> str:
    try:
        from agent_friday.services import agent as _ag
        return str(_ag._CURRENT_CONVERSATION.get() or "")
    except Exception:
        return ""


def wiki_ref(text: str) -> str:
    """The page a name or path means, as its path in the wiki. A title that
    fits more than one page is refused with numbered choices, to ask about;
    "#2" then names the second of them."""
    s = str(text or "").strip().strip('"').replace("\\", "/").strip("/")
    if not s:
        raise Refused("say which page")
    pick = re.fullmatch(r"#\s*(\d{1,2})", s)
    if pick:
        when, paths = _CHOICES.get(_choice_key()) or (0.0, [])
        if not paths or time.time() - when > CHOICE_TTL_S:
            raise Refused("there are no numbered pages to choose from; say the page's name")
        n = int(pick.group(1))
        if not 1 <= n <= len(paths):
            raise Refused("choose a number from 1 to %d" % len(paths))
        return paths[n - 1]
    we = _we()
    direct = we._safe_wiki_path(s)
    if direct is not None and direct.is_file():
        return _rel(direct)
    want = _slug(PurePosixPath(s).stem if s.lower().endswith(".md") else s)
    hits = [p for p in _pages() if _slug(p.stem) == want]
    if not hits:
        hits = [p for p in _pages() if want and want in _slug(p.stem)]
    if len(hits) == 1:
        return _rel(hits[0])
    if not hits:
        raise Refused("no wiki page is called %r" % s)
    paths = [_rel(p) for p in hits[:9]]
    _CHOICES[_choice_key()] = (time.time(), paths)
    while len(_CHOICES) > 50:
        _CHOICES.pop(next(iter(_CHOICES)))
    numbered = ["%d. %s" % (i + 1, p) for i, p in enumerate(paths)]
    if _quiet():
        _notify("Which page did you mean?", "\n".join(numbered), priority="medium")
        raise Refused("%d pages fit %r. They are numbered on the user's screen: ask which "
                      "number, then give that page as #1, #2 and so on" % (len(paths), s))
    raise Refused("more than one page is called %r: %s. Which one? (Give it by path, or "
                  "as #1, #2 and so on.)" % (s, "; ".join(numbered)))


def _section(rel: str) -> str:
    return rel.split("/")[0].lower() if "/" in rel else ""


def _sensitive(rel: str) -> bool:
    return _section(rel) in _we()._wiki_encrypted_sections()


def _mirror_root() -> Path | None:
    try:
        return _we()._wiki_mirror_dir()
    except Exception:
        return None


def _mirror_sync(old_rel: str | None, new_rel: str | None) -> None:
    """Keep the owner's mirror folder in step: the old copy goes, the new one
    is the page's bytes (ciphertext for an encrypted section)."""
    root = _mirror_root()
    if root is None:
        return
    from agent_friday.paths import contained
    try:
        if old_rel:
            m = contained(root, old_rel)
            if m.is_file():
                m.unlink()
        if new_rel:
            src = _wiki_root() / new_rel
            m = contained(root, new_rel)
            m.parent.mkdir(parents=True, exist_ok=True)
            m.write_bytes(src.read_bytes())
    except Exception as e:
        _log.warning("wiki mirror not updated (%s -> %s): %s", old_rel, new_rel, e)


def _dirty(why: str) -> None:
    try:
        from agent_friday.services.knowledge_graph import mark_wiki_dirty
        mark_wiki_dirty(why)
    except Exception:
        pass


def _read_page(rel: str) -> str:
    we = _we()
    text = we.wiki_read_text(_wiki_root() / rel)
    if text == we.VAULT_LOCKED_PLACEHOLDER:
        raise Refused("%s is encrypted and the vault is locked" % rel)
    return text


def _write_page(rel: str, text: str) -> None:
    _we().wiki_write_text(_wiki_root() / rel, text)
    _mirror_sync(None, rel)


def _tags_edit(text: str, add=(), remove=()) -> tuple[str, list[str]]:
    """The page with its frontmatter tags changed, and which tags actually
    changed. Keeps the page's own newline and list style."""
    m = _FRONT.match(text)
    nl = m.group(1) if m else ("\r\n" if "\r\n" in text else "\n")
    fm = m.group(2) if m else ""
    lines = fm.split(nl) if fm else []
    tags, style, at, end = [], None, None, None
    for i, line in enumerate(lines):
        flow = re.match(r"^tags:\s*\[(.*)\]\s*$", line)
        if flow:
            tags = [t.strip().strip("'\"") for t in flow.group(1).split(",") if t.strip()]
            style, at, end = "flow", i, i + 1
            break
        if re.match(r"^tags:\s*$", line):
            j = i + 1
            while j < len(lines) and re.match(r"^\s+-\s+", lines[j]):
                tags.append(re.sub(r"^\s+-\s+", "", lines[j]).strip().strip("'\""))
                j += 1
            style, at, end = "block", i, j
            break
        single = re.match(r"^tags:\s*(\S.*)$", line)
        if single:
            tags = [t.strip().strip("'\"") for t in single.group(1).split(",") if t.strip()]
            style, at, end = "flow", i, i + 1
            break
    low = {t.lower() for t in tags}
    changed = []
    for t in add:
        if t.lower() not in low:
            tags.append(t)
            low.add(t.lower())
            changed.append(t)
    for t in remove:
        if t.lower() in low:
            tags = [x for x in tags if x.lower() != t.lower()]
            low.discard(t.lower())
            changed.append(t)
    if not changed:
        return text, []
    if style == "block":
        new = ["tags:"] + ["  - %s" % t for t in tags]
    else:
        new = ["tags: [%s]" % ", ".join(tags)]
    if at is None:
        lines = lines + new
    else:
        lines = lines[:at] + new + lines[end:]
    head = "---" + nl + nl.join(lines) + nl + "---" + nl
    if m:
        return head + text[m.end():], changed
    return head + nl + text, changed


def _rewrite_links(old_rel: str, new_rel: str, *, rename: bool) -> list[dict]:
    """Point every link at the page's new name or place. Returns, per page
    changed, the exact replacements, so undo can reverse just those."""
    old_stem, new_stem = PurePosixPath(old_rel).stem, PurePosixPath(new_rel).stem
    stems = [p for p in _pages() if _slug(p.stem) == _slug(old_stem) and _rel(p) != new_rel]
    wikilinks = rename and not stems        # another page answers to the old name
    done = []
    for p in _pages():
        rel = _rel(p)
        try:
            text = _read_page(rel)
        except Exception:
            continue
        reps: list[tuple[str, str]] = []

        def wl(m):
            if _slug(m.group(1)) != _slug(old_stem):
                return m.group(0)
            new = "[[%s%s]]" % (new_stem, m.group(2))
            reps.append((m.group(0), new))
            return new

        def md(m):
            here = PurePosixPath(rel).parent
            target = os.path.normpath(os.path.join(here.as_posix(), m.group(2))).replace("\\", "/")
            if target.lower() != old_rel.lower():
                return m.group(0)
            if "(" in new_rel or ")" in new_rel:
                # A bracket cannot sit inside a markdown link's address, so the
                # link becomes the wiki's own kind, which finds a page by name.
                anchor = m.group(3)[:-1]
                new = "[[%s%s|%s]]" % (new_stem, anchor, m.group(1)[1:-2])
            else:
                to = os.path.relpath(new_rel, here.as_posix() or ".").replace("\\", "/")
                new = m.group(1) + to + m.group(3)
            reps.append((m.group(0), new))
            return new

        out = _WIKILINK.sub(wl, text) if wikilinks else text
        out = _MDLINK.sub(md, out)
        if out != text and rel != old_rel:
            _write_page(rel, out)
            done.append({"page": rel, "reps": reps})
    return done


def _undo_links(changes: list[dict]) -> int:
    n = 0
    for ch in changes or []:
        rel = ch["page"]
        try:
            text = _read_page(rel)
        except Exception:
            continue
        out = text
        for old, new in ch.get("reps") or []:
            out = out.replace(new, old, 1)
        if out != text:
            _write_page(rel, out)
            n += 1
    return n


def plan_wiki(action: str, pages=None, to: str = "", new_name: str = "", tags=None,
              moves=None) -> list[dict]:
    action = str(action or "").strip().lower()
    if action not in WIKI_ACTIONS:
        raise Refused("organize_wiki can: " + ", ".join(WIKI_ACTIONS))
    pairs = _parse_moves(moves) if moves else [(p, to) for p in (pages or [])]
    if not pairs:
        raise Refused("say which pages")
    if len(pairs) > MAX_ITEMS:
        raise Refused("that is %d pages; do at most %d at a time" % (len(pairs), MAX_ITEMS))
    if action == "rename" and len(pairs) != 1:
        raise Refused("rename one page at a time")
    tag_list = [str(t).strip().lstrip("#") for t in (tags or []) if str(t).strip()]
    if action in ("tag", "untag"):
        if not tag_list:
            raise Refused("say which tags")
        bad = [t for t in tag_list if not _TAG_OK.match(t)]
        if bad:
            raise Refused("a tag is one word (letters, digits, - / .): %s" % ", ".join(bad))
    we = _we()
    ops, seen = [], set()
    for src, dest in pairs:
        rel = wiki_ref(src)
        if rel.lower() in seen:
            continue
        seen.add(rel.lower())
        op = {"op": action, "path": rel, "name": PurePosixPath(rel).stem}
        target = None
        if action == "move":
            folder = str(dest or "").strip().replace("\\", "/").strip("/")
            if not folder:
                raise Refused("say which folder to move it to")
            target = folder + "/" + PurePosixPath(rel).name
        elif action == "rename":
            name = str(new_name or "").strip()
            if not name or any(c in name for c in '\\/:*?"<>|[]#^') or name.startswith((".", "_")):
                raise Refused("that is not a page name Friday can use")
            if not name.lower().endswith(".md"):
                name += ".md"
            parent = str(PurePosixPath(rel).parent)
            target = name if parent in ("", ".") else parent + "/" + name
            taken = [p for p in _pages() if _slug(p.stem) == _slug(PurePosixPath(name).stem)
                     and _rel(p).lower() != rel.lower()]
            if taken:
                if _quiet():
                    raise Refused("a page called %s already exists" % PurePosixPath(name).stem)
                raise Refused("a page called %s already exists (%s)" % (
                    PurePosixPath(name).stem, _rel(taken[0])))
        elif action == "archive":
            target = ARCHIVE_DIR + "/" + rel
        elif action in ("tag", "untag"):
            op["tags"] = tag_list
        if target is not None:
            p = we._safe_wiki_path(target)
            if p is None:
                raise Refused("%s is not a place in the wiki" % target)
            target = _rel(p) if p.exists() else p.relative_to(_wiki_root()).as_posix()
            if target.lower() == rel.lower():
                raise Refused("%s is already there" % op["name"])
            if (_wiki_root() / target).exists():
                raise Refused("%s already has a page called %s" % (
                    str(PurePosixPath(target).parent), PurePosixPath(target).name))
            if _sensitive(rel) and not _sensitive(target) and action == "move" and _quiet():
                raise Refused("%s is in an encrypted section; moving it there would store it "
                              "unencrypted, so it stays where it is" % op["name"])
            if _sensitive(rel) and not _sensitive(target) and action == "move":
                raise Refused("%s is in an encrypted section (%s); moving it to %s would store it "
                              "unencrypted. Encrypt that section first, or keep it in %s."
                              % (op["name"], _section(rel), _section(target) or "the top level",
                                 _section(rel)))
            op["to"] = target
        ops.append(op)
    return ops


def classify_wiki(args: dict) -> tuple[str, str]:
    a = args or {}
    if str(a.get("action") or "").lower() in TRASH_LIKE:
        return "outward", "trashing or archiving a page waits for one card"
    n = len(_parse_moves(a.get("moves"))) if a.get("moves") else len(a.get("pages") or [])
    if n >= BULK_FROM:
        return "outward", "a batch of %d waits for one card" % n
    return "internal", "one change to the wiki that Friday can undo"


def _encrypted_bytes(p: Path) -> bool:
    try:
        import agent_friday.privacy.vault_crypto as _vc
        return bool(_vc.is_encrypted(p.read_bytes()))
    except Exception:
        return False


def _move_page(rel: str, target: str) -> None:
    """Move a page. Its bytes move as they are (an encrypted page stays
    encrypted wherever it goes, and still reads); a plain page moving into an
    encrypted section is encrypted on the way in."""
    root = _wiki_root()
    src, dst = root / rel, root / target
    if _sensitive(target) and not _encrypted_bytes(src):
        text = _read_page(rel)
        if dst.exists():
            raise FileExistsError(str(dst))
        _we().wiki_write_text(dst, text)
        os.unlink(src)
    else:
        journal.safe_move(src, dst)
    _mirror_sync(rel, target)


def _rebase_own_links(old_rel: str, new_rel: str) -> list[dict]:
    """A page that moved to another folder: its own relative links to other
    pages are rewritten to point at the same pages from its new place."""
    old_dir, new_dir = PurePosixPath(old_rel).parent, PurePosixPath(new_rel).parent
    if old_dir == new_dir:
        return []
    try:
        text = _read_page(new_rel)
    except Exception:
        return []
    reps: list[tuple[str, str]] = []

    def md(m):
        link = m.group(2)
        if "://" in link or link.startswith("/"):
            return m.group(0)
        target = os.path.normpath(os.path.join(old_dir.as_posix(), link)).replace("\\", "/")
        to = os.path.relpath(target, new_dir.as_posix() or ".").replace("\\", "/")
        if to == link:
            return m.group(0)
        new = m.group(1) + to + m.group(3)
        reps.append((m.group(0), new))
        return new

    out = _MDLINK.sub(md, text)
    if out == text:
        return []
    _write_page(new_rel, out)
    return [{"page": new_rel, "reps": reps}]


def run_wiki(ops: list[dict], *, approval_id: str | None = None,
             conversation_id: str | None = None, receipt_id: str | None = None) -> dict:
    rid = receipt_id or journal.new_id()
    items = []
    for o in ops:
        it = {"op": o["op"], "path": o["path"], "name": o["name"], "ok": False}
        try:
            if not (_wiki_root() / o["path"]).is_file():
                raise Refused("%s is no longer there" % o["name"])
            if o["op"] in ("tag", "untag"):
                text = _read_page(o["path"])
                new, changed = _tags_edit(text, add=o["tags"] if o["op"] == "tag" else (),
                                          remove=o["tags"] if o["op"] == "untag" else ())
                if changed:
                    _write_page(o["path"], new)
                # the page read again: its tags are now as asked (NS-4.6-1)
                _again, _left = _tags_edit(_read_page(o["path"]), add=o["tags"] if o["op"] == "tag" else (),
                                           remove=o["tags"] if o["op"] == "untag" else ())
                it.update(ok=True, changed=changed, verified=not _left)
            elif o["op"] == "trash":
                dst = journal.home_trash(rid) / "wiki" / o["path"]
                journal.safe_move(_wiki_root() / o["path"], dst)
                _mirror_sync(o["path"], None)
                it.update(ok=True, trash="wiki/" + o["path"],
                          verified=dst.exists() and not (_wiki_root() / o["path"]).exists())
            else:
                if (_wiki_root() / o["to"]).exists():
                    raise Refused("%s is taken" % o["to"])
                _move_page(o["path"], o["to"])
                own = _rebase_own_links(o["path"], o["to"])
                links = [] if o["op"] == "archive" else _rewrite_links(
                    o["path"], o["to"], rename=o["op"] == "rename")
                it.update(ok=True, to=o["to"], links=links, own_links=own,
                          verified=(_wiki_root() / o["to"]).is_file() and not (_wiki_root() / o["path"]).exists())
        except Exception as e:
            it["error"] = str(getattr(e, "user_message", "") or exception_text(e))[:200]
        items.append(it)
    _dirty("organize:%d" % len(items))
    ok = sum(1 for i in items if i["ok"])
    n = len(items)
    verb = {"move": "moved", "rename": "renamed", "tag": "tagged", "untag": "untagged",
            "archive": "archived", "trash": "moved to Friday's trash"}[ops[0]["op"]] if ops else "changed"
    relinked = sum(len(i.get("links") or []) for i in items)
    summary = "%s %s%s" % (verb[0].upper() + verb[1:], _plural(ok, "page"),
                           (", and updated links in %s" % _plural(relinked, "page")) if relinked else "")
    said = "%s %s%s." % (verb[0].upper() + verb[1:], _plural(ok, "page"),
                         ("; %d not changed" % (n - ok)) if ok < n else "")
    if ok < n:
        summary += "; %d not changed (%s)" % (n - ok, next((i["error"] for i in items if not i["ok"]), ""))
    unread = [i for i in items if i["ok"] and not i.get("verified")]
    if unread:
        summary += "; I could not confirm %s on disk" % ", ".join(str(i.get("name") or i["path"]) for i in unread[:5])
        said = said[:-1] + "; %d could not be found changed afterwards." % len(unread)
    return journal.record("organize_wiki", ops[0]["op"] if ops else "", "wiki", items=items,
                          summary=summary + ".",
                          status="complete" if ok == n and not unread else ("partial" if ok else "failed"),
                          undo={"wiki": [i for i in items if i["ok"]]} if ok else {},
                          approval_id=approval_id, conversation_id=conversation_id, receipt_id=rid,
                          extra={"said": said})


def undo_wiki(receipt: dict) -> dict:
    rid = receipt["receipt_id"]
    back, failed = 0, []
    for it in reversed((receipt.get("undo") or {}).get("wiki") or []):
        try:
            if it["op"] in ("tag", "untag"):
                if it.get("changed"):
                    text = _read_page(it["path"])
                    new, _c = _tags_edit(text, add=it["changed"] if it["op"] == "untag" else (),
                                         remove=it["changed"] if it["op"] == "tag" else ())
                    if new != text:
                        _write_page(it["path"], new)
            elif it["op"] == "trash":
                src = journal.home_trash(rid) / it["trash"]
                if (_wiki_root() / it["path"]).exists():
                    raise Refused("a page is at %s again" % it["path"])
                journal.safe_move(src, _wiki_root() / it["path"])
                _mirror_sync(None, it["path"])
            else:
                if not (_wiki_root() / it["to"]).is_file():
                    raise Refused("%s is no longer at %s" % (it["name"], it["to"]))
                if (_wiki_root() / it["path"]).exists():
                    raise Refused("a page is at %s again" % it["path"])
                _undo_links(it.get("links"))
                _undo_links(it.get("own_links"))
                _move_page(it["to"], it["path"])
            back += 1
        except Exception as e:
            failed.append("%s: %s" % (it.get("name"), str(getattr(e, "user_message", "") or e)[:120]))
    _dirty("organize-undo")
    journal.update(rid, undone=not failed, undone_at=time.time(), undo_failed=len(failed))
    return journal.record("undo_action", "undo", "wiki", items=[{"receipt_id": rid}],
                          summary="Put back %s.%s" % (_plural(back, "page"),
                                                      (" Not put back: " + "; ".join(failed[:3])) if failed else ""),
                          status="complete" if not failed else ("partial" if back else "failed"),
                          conversation_id=(receipt.get("run") or {}).get("conversation_id"),
                          extra={"said": "Put back %s%s." % (
                              _plural(back, "page"),
                              "; %d could not be" % len(failed) if failed else "")})


# ── The local tools: one change now, a batch on a card ─────────────────────

# ── Media cards ─────────────────────────────────────────────────────────────

MEDIA_ACTIONS = ("favourite", "unfavourite", "tag", "untag", "project")
_MEDIA_ALIASES = {"favorite": "favourite", "unfavorite": "unfavourite", "move": "project"}


def _mi():
    from agent_friday.services import media_index
    return media_index


def _media_id(text: str) -> str:
    """The card a name or a ref ("media:<id>") means."""
    s = str(text or "").strip()
    mi = _mi()
    if s and mi.get(s):
        return s
    if s.startswith("media:") and mi.get(s[6:]):
        return s[6:]
    raise Refused("there is no Media card %s" % (s[:60] or "(empty)"))


def plan_media(action: str, cards=None, value: str = "") -> list[dict]:
    """The exact card changes a request means. Raises Refused for anything it cannot plan."""
    action = _MEDIA_ALIASES.get(str(action or "").strip().lower(), str(action or "").strip().lower())
    if action not in MEDIA_ACTIONS:
        raise Refused("organize_media can: " + ", ".join(MEDIA_ACTIONS))
    value = " ".join(str(value or "").split())[:80]
    if action in ("tag", "untag") and not value:
        raise Refused("say which tag")
    ids = list(dict.fromkeys(_media_id(c) for c in (cards or []) if str(c or "").strip()))
    if not ids:
        raise Refused("name the cards, or tick them on the screen")
    if len(ids) > MAX_ITEMS:
        raise Refused("that is %d cards; do at most %d at a time" % (len(ids), MAX_ITEMS))
    mi = _mi()
    return [{"op": action, "id": cid, "title": str(mi.get(cid).get("title") or cid)[:120], "value": value}
            for cid in ids]


def classify_media(args: dict) -> tuple[str, str]:
    n = len((args or {}).get("cards") or [])
    if n >= BULK_FROM:
        return "outward", "a batch of %d waits for one card" % n
    return "internal", "one change to a Media card that Friday can undo"


def _media_words(ops: list[dict]) -> tuple[str, list[str]]:
    op, n = ops[0]["op"], len(ops)
    v = ops[0].get("value") or ""
    verb = {"favourite": "favourite", "unfavourite": "unfavourite", "tag": "tag", "untag": "take the tag off",
            "project": "move to the project"}[op]
    what = _plural(n, "card")
    doing = ("%s %s \u201c%s\u201d" % (verb, what, v)) if op in ("tag", "untag", "project") and v else "%s %s" % (verb, what)
    return doing, [o["title"] for o in ops]


def _card_as_asked(mi, o: dict) -> bool:
    """Read the card again: is it as the change asked (NS-4.6-1)? Never raises; unreadable is False."""
    try:
        c = mi.get(o["id"]) or {}
        v = str(o.get("value") or "").lower()
        tags = [str(t).lower() for t in (c.get("tags") or [])]
        return {"favourite": lambda: bool(c.get("favorite")),
                "unfavourite": lambda: not c.get("favorite"),
                "tag": lambda: v in tags,
                "untag": lambda: v not in tags}.get(o["op"], lambda: (c.get("project") or "") == (o.get("value") or ""))()
    except Exception:  # noqa: BLE001
        return False


def run_media(ops: list[dict], *, approval_id: str | None = None, conversation_id: str | None = None,
              receipt_id: str | None = None) -> dict:
    """Carry out planned card changes, keeping each card's earlier state for Undo."""
    mi = _mi()
    items, undo_rows = [], []
    for o in ops:
        it = {"op": o["op"], "id": o["id"], "title": o.get("title"), "ok": False}
        try:
            c = mi.get(o["id"]) or {}
            before = {"favorite": bool(c.get("favorite")), "tags": list(c.get("tags") or []), "project": c.get("project") or ""}
            v = o.get("value") or ""
            if o["op"] == "favourite":
                r = mi.patch(o["id"], favorite=True)
            elif o["op"] == "unfavourite":
                r = mi.patch(o["id"], favorite=False)
            elif o["op"] == "tag":
                low = [t.lower() for t in before["tags"]]
                r = mi.patch(o["id"], tags=before["tags"] + ([] if v.lower() in low else [v]))
            elif o["op"] == "untag":
                r = mi.patch(o["id"], tags=[t for t in before["tags"] if t.lower() != v.lower()])
            else:
                r = mi.patch(o["id"], project=v)
            if r.get("status") != "ok":
                raise Refused(r.get("message") or "that card could not be changed")
            it["ok"] = True
            undo_rows.append({"id": o["id"], "before": before})
            it["verified"] = _card_as_asked(mi, o)      # the card read again (NS-4.6-1)
        except Exception as e:
            it["error"] = str(getattr(e, "user_message", "") or exception_text(e))[:200]
        items.append(it)
    ok, n = sum(1 for i in items if i["ok"]), len(items)
    unread = [i for i in items if i["ok"] and not i.get("verified")]
    doing, _lines = _media_words(ops)
    if unread:
        summary = "%d of %d done (%s); I could not confirm %s on the card" % (
            n - len(unread), n, doing, ", ".join(str(i.get("title") or i.get("id")) for i in unread[:5]))
    else:
        summary = ("Done: %s." % doing) if ok == n else "%d of %d done (%s)." % (ok, n, doing)
    said = "%s %s%s." % ({"favourite": "Favourited", "unfavourite": "Unfavourited", "tag": "Tagged",
                          "untag": "Took the tag off", "project": "Moved"}[ops[0]["op"]] if ops else "Changed",
                         _plural(ok, "card"), ("; %d could not be changed" % (n - ok)) if ok < n else "")
    if unread:
        said = said[:-1] + "; %d could not be found changed afterwards." % len(unread)
    return journal.record("organize_media", ops[0]["op"] if ops else "", "media", items=items, summary=summary,
                          status="complete" if ok == n and not unread else ("partial" if ok else "failed"),
                          undo={"media": undo_rows} if undo_rows else {}, approval_id=approval_id,
                          conversation_id=conversation_id, receipt_id=receipt_id, extra={"said": said})


def undo_media(receipt: dict) -> dict:
    """Put each card back as the receipt found it."""
    mi = _mi()
    rows = (receipt.get("undo") or {}).get("media") or []
    back, failed = 0, 0
    for r in rows:
        b = r.get("before") or {}
        try:
            res = mi.patch(r["id"], favorite=bool(b.get("favorite")), tags=list(b.get("tags") or []),
                           project=b.get("project") or "")
            back += 1 if res.get("status") == "ok" else 0
            failed += 0 if res.get("status") == "ok" else 1
        except Exception:
            failed += 1
    journal.update(receipt["receipt_id"], undone=failed == 0, undone_at=time.time(), undo_failed=failed)
    said = "Put back %s%s." % (_plural(back, "card"), ("; %d could not be" % failed) if failed else "")
    return journal.record("undo_action", "undo", "media", items=[{"receipt_id": receipt["receipt_id"]}], summary=said,
                          status="complete" if not failed else ("partial" if back else "failed"),
                          conversation_id=(receipt.get("run") or {}).get("conversation_id"), extra={"said": said})


# ── Calendar events ─────────────────────────────────────────────────────────

CALENDAR_ACTIONS = ("shift",)
_CAL_ALIASES = {"move": "shift", "reschedule": "shift"}
MAX_CAL_EVENTS = 20


def _cw():
    from agent_friday.services import calendar_write
    return calendar_write


def _event_id(text: str) -> str:
    """The event a ref ("event:<id>", the id URL-encoded) or a bare id means."""
    from urllib.parse import unquote
    s = str(text or "").strip()
    if s.lower().startswith("event:"):
        s = unquote(s[6:])
    if not s:
        raise Refused("name the events, or tick them on the screen")
    return s


def _shifted(iso: str, tz: str, days: int, minutes: int) -> str:
    """A start or end moved by whole days and minutes on the clock of the event's own time zone, so a day
    forward is the same wall-clock time even across a daylight-saving change."""
    from datetime import datetime, timedelta
    dt = datetime.fromisoformat(iso.replace("Z", "+00:00"))
    if tz:
        try:
            from zoneinfo import ZoneInfo
            dt = dt.astimezone(ZoneInfo(tz))
        except Exception:
            pass
    return (dt + timedelta(days=days, minutes=minutes)).isoformat()


def plan_calendar(action: str, events=None, days=0, minutes=0, account: str = "") -> list[dict]:
    """The exact moves a request means. Raises Refused for anything it cannot plan: an event it cannot read, an
    all-day entry, a shift of nothing."""
    action = _CAL_ALIASES.get(str(action or "").strip().lower(), str(action or "").strip().lower())
    if action not in CALENDAR_ACTIONS:
        raise Refused("organize_calendar can: " + ", ".join(CALENDAR_ACTIONS))
    try:
        days, minutes = int(days or 0), int(minutes or 0)
    except (TypeError, ValueError):
        raise Refused("days and minutes are whole numbers")
    if not days and not minutes:
        raise Refused("say how far to move them: days, minutes, or both")
    if abs(days) > 366 or abs(minutes) > 7 * 24 * 60:
        raise Refused("that is further than a move can go; do at most a year, or a week of minutes")
    ids = list(dict.fromkeys(_event_id(e) for e in (events or []) if str(e or "").strip()))
    if not ids:
        raise Refused("name the events, or tick them on the screen")
    if len(ids) > MAX_CAL_EVENTS:
        raise Refused("that is %d events; move at most %d at a time" % (len(ids), MAX_CAL_EVENTS))
    cw, ops = _cw(), []
    for eid in ids:
        ev = cw.get_event(eid, account_id=account or None, for_write=True)
        if not ev.get("ok"):
            raise Refused(ev.get("error") or "that event could not be read")
        if ev.get("all_day") or not ev.get("start") or not ev.get("end"):
            raise Refused("\u201c%s\u201d is an all-day entry; I move events that have a time" % ev.get("title"))
        ops.append({"op": "shift", "id": ev["id"], "title": str(ev["title"])[:120], "start": ev["start"], "end": ev["end"],
                    "new_start": _shifted(ev["start"], ev.get("tz") or "", days, minutes),
                    "new_end": _shifted(ev["end"], ev.get("tz") or "", days, minutes),
                    "guests": int(ev.get("guests") or 0), "account": ev.get("account_id") or "",
                    "calendar": ev.get("calendar_id") or "primary",
                    "days": days, "minutes": minutes})
    return ops


def classify_calendar(args: dict) -> tuple[str, str]:
    return "outward", "a change to the calendar waits for one card"


def _cal_when(iso: str) -> str:
    from datetime import datetime
    try:
        return datetime.fromisoformat(iso).strftime("%a %d %b %H:%M")
    except Exception:
        return iso[:16]


def _calendar_words(ops: list[dict]) -> tuple[str, list[str]]:
    if ops and ops[0].get("op") == "set_time":
        o = ops[0]
        return ("move \u201c%s\u201d to %s" % (o["title"], _cal_when(o["new_start"])),
                ["%s: %s \u2192 %s" % (o["title"], _cal_when(o["start"]), _cal_when(o["new_start"]))])
    n, d, m = len(ops), ops[0].get("days") or 0, ops[0].get("minutes") or 0
    parts = []
    if d:
        parts.append("%d day%s %s" % (abs(d), "" if abs(d) == 1 else "s", "later" if d > 0 else "earlier"))
    if m:
        parts.append("%d minute%s %s" % (abs(m), "" if abs(m) == 1 else "s", "later" if m > 0 else "earlier"))
    doing = "move %s %s" % (_plural(n, "event"), " and ".join(parts))
    lines = ["%s: %s \u2192 %s%s" % (o["title"], _cal_when(o["start"]), _cal_when(o["new_start"]),
                                    " (has guests; they are not notified)" if o.get("guests") else "") for o in ops]
    return doing, lines


def _calendar_words_untitled(ops: list[dict]) -> str:
    """What a move did, for its receipt: no event's title (those are kept sealed)."""
    if ops and ops[0].get("op") == "set_time":
        return "move an event to %s" % _cal_when(ops[0]["new_start"])
    return _calendar_words(ops)[0]       # counts and amounts only


def run_calendar(ops: list[dict], *, approval_id: str | None = None, conversation_id: str | None = None,
                 receipt_id: str | None = None) -> dict:
    """Move the planned events, keeping each one's earlier times for Undo."""
    cw = _cw()
    items, undo_rows = [], []
    for o in ops:
        it = {"op": "shift", "id": o["id"], "ok": False}
        try:
            res = cw.update_event(o["id"], start=o["new_start"], end=o["new_end"], account_id=o.get("account") or None,
                                  calendar_id=o.get("calendar") or "primary")
            if res.get("error"):
                raise Refused(res["error"])
            it["ok"] = True
            undo_rows.append({"id": o["id"], "start": o["start"], "end": o["end"], "account": o.get("account") or "",
                              "calendar": o.get("calendar") or "primary"})
        except Exception as e:
            it["error"] = str(getattr(e, "user_message", "") or exception_text(e))[:200]
        items.append(it)
    # Each event's title is kept sealed, not readable in the receipt (release-lead call 2026-10-24).
    # Sealed after the moves: the owner's change happens first, then its record is written.
    from agent_friday.services import change_receipts as _cr
    for it, o in zip(items, ops):
        it.update(_cr._ts(_cr.seal_title(o.get("title"))))
    ok, n = sum(1 for i in items if i["ok"]), len(items)
    doing = _calendar_words_untitled(ops)
    summary = ("Done: %s." % doing) if ok == n else "%d of %d done (%s)." % (ok, n, doing)
    said = "Moved %s%s." % (_plural(ok, "event"), ("; %d could not be moved" % (n - ok)) if ok < n else "")
    return journal.record("organize_calendar", "shift", "calendar", items=items, summary=summary,
                          status="complete" if ok == n else ("partial" if ok else "failed"),
                          undo={"calendar": undo_rows} if undo_rows else {}, approval_id=approval_id,
                          conversation_id=conversation_id, receipt_id=receipt_id, extra={"said": said})


def undo_calendar(receipt: dict) -> dict:
    """Put each calendar change back as the receipt found it: a move back to its times, an event
    Friday created deleted, changed fields set back, a deleted event made again
    (services/change_receipts)."""
    from agent_friday.services import change_receipts as _cr
    cw = _cw()
    back, failed = 0, 0
    done = set(receipt.get("undone_rows") or [])
    for i, r in enumerate((receipt.get("undo") or {}).get("calendar") or []):
        if i in done:
            continue                    # put back by an earlier Undo: never twice
        try:
            ok = _cr.undo_calendar_row(cw, r)
        except Exception:
            ok = False
        back += 1 if ok else 0
        failed += 0 if ok else 1
        if ok:
            done.add(i)
    journal.update(receipt["receipt_id"], undone=failed == 0, undone_at=time.time(), undo_failed=failed,
                   undone_rows=sorted(done))
    said = "Put back %s%s." % (_plural(back, "event"), ("; %d could not be" % failed) if failed else "")
    said += _cr.why_not(receipt, "calendar", done)
    return journal.record("undo_action", "undo", "calendar", items=[{"receipt_id": receipt["receipt_id"]}], summary=said,
                          status="complete" if not failed else ("partial" if back else "failed"),
                          conversation_id=(receipt.get("run") or {}).get("conversation_id"), extra={"said": said})


def _undo_lines(rec: dict, domain: str, titled: bool = True) -> list:
    from agent_friday.services import change_receipts as _cr
    return _cr.undo_lines(rec, domain, titled=titled) if domain == "tasks" or any(
        (r.get("op") or "move") != "move" for r in (rec.get("undo") or {}).get(domain) or []) else []


def undo_tasks(receipt: dict) -> dict:
    """Put each Google Tasks change back as the receipt found it (services/change_receipts)."""
    from agent_friday.services import change_receipts as _cr
    from agent_friday.services import google_accounts as ga
    back, failed = 0, 0
    done = set(receipt.get("undone_rows") or [])
    for i, r in enumerate((receipt.get("undo") or {}).get("tasks") or []):
        if i in done:
            continue                    # put back by an earlier Undo: never twice
        try:
            ok = _cr.undo_task_row(ga, r)
        except Exception:
            ok = False
        back += 1 if ok else 0
        failed += 0 if ok else 1
        if ok:
            done.add(i)
    journal.update(receipt["receipt_id"], undone=failed == 0, undone_at=time.time(), undo_failed=failed,
                   undone_rows=sorted(done))
    said = "Put back %s%s." % (_plural(back, "task"), ("; %d could not be" % failed) if failed else "")
    said += _cr.why_not(receipt, "tasks", done)
    return journal.record("undo_action", "undo", "tasks", items=[{"receipt_id": receipt["receipt_id"]}], summary=said,
                          status="complete" if not failed else ("partial" if back else "failed"),
                          conversation_id=(receipt.get("run") or {}).get("conversation_id"), extra={"said": said})


def _said(rec: dict) -> str:
    """What a receipt says happened: by name, or in counts when QUIET."""
    return (rec.get("said") or "It finished (%s)." % rec.get("status")) if _quiet() \
        else (rec.get("summary") or "")


def _local(domain: str, action: str, ops: list[dict], *, bulk: bool, why: str,
           conversation_id: str | None, owner_words: str, requested_by: str,
           replaces: str = "", refs=None, selection_id: str = "", stage_rev: int = 0,
           stage_ws: str = "", rule: str = "") -> dict:
    run = {"files": run_files, "media": run_media, "calendar": run_calendar}.get(domain, run_wiki)
    bound = {}
    if refs:
        bound = {"refs": [str(r) for r in refs][:MAX_ITEMS], "selection_id": str(selection_id or "")[:40],
                 "stage_rev": int(stage_rev or 0), "stage_ws": stage_ws or domain}
    if not bulk:
        rec = run(ops, conversation_id=conversation_id)
        _tell_pages(domain, rec["receipt_id"])
        _tell_held(dict(bound, action=action), "done", receipt_id=rec["receipt_id"])
        return {"status": rec["status"], "receipt_id": rec["receipt_id"], "text": _said(rec)}
    if domain == "files":
        doing, lines = _file_words(ops)
    elif domain == "media":
        doing, lines = _media_words(ops)
    elif domain == "calendar":
        doing, lines = _calendar_words(ops)
    else:
        doing = "%s %s" % ({"move": "move", "rename": "rename", "tag": "tag", "untag": "untag",
                            "archive": "archive", "trash": "trash"}[action], _plural(len(ops), "page"))
        lines = ["%s%s" % (o["path"], (" \u2192 " + o["to"]) if o.get("to") else
                           (" (%s)" % ", ".join(o["tags"])) if o.get("tags") else "") for o in ops]
    lines = [ln[2:] if ln.startswith("- ") else ln for ln in lines]
    detail = {"handler": HANDLER, "domain": domain, "action": action, "ops": ops,
              "count": len(ops), "lines": lines, "conversation_id": conversation_id or "",
              "asked_with": words_hash(owner_words), "why": str(why or "").strip()[:300], **bound}
    body = "Friday proposes to %s.%s%s" % (
        _calendar_words_untitled(ops) if domain == "calendar" else doing,
        (" Selected on screen: %s." % rule) if rule else "",
        (" Why (Friday's words): " + detail["why"]) if detail["why"] else "")
    card = _raise_card(domain, action, detail, title="Friday wants to " + doing, body=body,
                       requested_by=requested_by, replaces=replaces)
    if card.get("status") == "pending_approval":
        _tell_held(detail, "held", card_id=card.get("approval_id") or "")
    noun = {"files": "item", "media": "card", "calendar": "event"}.get(domain, "page")
    return {**card, "count": len(ops),
            "readback": "That is %s. Shall I %s?" % (_plural(len(ops), noun), doing)}


def organize_files(action: str, *, items=None, to: str = "", new_name: str = "", moves=None,
                   why: str = "", conversation_id: str | None = None, owner_words: str = "",
                   requested_by: str = "friday", replaces: str = "", refs=None, selection_id: str = "",
                   stage_rev: int = 0, rule: str = "") -> dict:
    """`refs` (with `selection_id` and `stage_rev`) bind a batch to the files the owner had ticked:
    `items` are exactly those, and the card keeps the refs so the browser can hold those tiles."""
    ops = plan_files(action, items, to, new_name, moves)
    klass, _why = classify_files({"action": action, "items": items, "to": to, "moves": moves})
    return _local("files", str(action).lower(), ops, bulk=klass != "internal", why=why,
                  conversation_id=conversation_id, owner_words=owner_words,
                  requested_by=requested_by, replaces=replaces, refs=refs, selection_id=selection_id,
                  stage_rev=stage_rev, stage_ws="files", rule=rule)


def organize_media(action: str, *, cards=None, value: str = "", why: str = "",
                   conversation_id: str | None = None, owner_words: str = "", requested_by: str = "friday",
                   replaces: str = "", refs=None, selection_id: str = "", stage_rev: int = 0,
                   rule: str = "") -> dict:
    """Favourite, tag or move Media cards: one at once, two or more on ONE card. `refs` bind the batch to
    the cards the owner had ticked. The owner's own bar in Media (/api/media/bulk) stays card-free."""
    ops = plan_media(action, cards, value)
    return _local("media", ops[0]["op"], ops, bulk=len(ops) >= BULK_FROM, why=why,
                  conversation_id=conversation_id, owner_words=owner_words, requested_by=requested_by,
                  replaces=replaces, refs=refs, selection_id=selection_id, stage_rev=stage_rev,
                  stage_ws="media", rule=rule)


def organize_calendar(action: str, *, events=None, days=0, minutes=0, account: str = "", why: str = "",
                      conversation_id: str | None = None, owner_words: str = "", requested_by: str = "friday",
                      replaces: str = "", refs=None, selection_id: str = "", stage_rev: int = 0,
                      rule: str = "") -> dict:
    """Move calendar events by whole days and minutes: always ONE card, even for one event, because the change
    reaches Google. `refs` bind the batch to the events the owner had ticked."""
    ops = plan_calendar(action, events, days, minutes, account)
    return _local("calendar", ops[0]["op"], ops, bulk=True, why=why, conversation_id=conversation_id,
                  owner_words=owner_words, requested_by=requested_by, replaces=replaces, refs=refs,
                  selection_id=selection_id, stage_rev=stage_rev, stage_ws="calendar", rule=rule)


def move_event_by_owner(event_id: str, *, start: str, end: str, calendar_id: str = "primary",
                        account: str = "", conversation_id: str | None = None) -> dict:
    """The owner moved one event on their own screen (a drag they confirmed): run it now, with a receipt
    whose Undo puts the event back. Refused for an all-day entry, a time that does not parse, an end before
    the start, an event that cannot be read, or one she may not change (someone else organises it and its
    guests may not modify it). The event's current times and who may change it come from Google, never the
    page's word."""
    from datetime import datetime, timedelta
    try:
        ns, ne = datetime.fromisoformat(str(start)), datetime.fromisoformat(str(end))
    except (TypeError, ValueError):
        raise Refused("the new time is not a date and time")
    if ns.tzinfo is None or ne.tzinfo is None:
        raise Refused("the new time needs its time zone")
    if ne <= ns:
        raise Refused("the event would end before it starts")
    if ne - ns > timedelta(days=14):
        raise Refused("that is longer than an event can be moved by dragging")
    ev = _cw().get_event(_event_id(event_id), account_id=account or None, calendar_id=calendar_id or "primary",
                         for_write=True)
    if not ev.get("ok"):
        raise Refused(ev.get("error") or "that event could not be read")
    if ev.get("all_day") or not ev.get("start") or not ev.get("end"):
        raise Refused("\u201c%s\u201d is an all-day entry; I move events that have a time" % ev.get("title"))
    if not (ev.get("organizer_self") or ev.get("guests_can_modify")):
        raise Refused("\u201c%s\u201d is organised by someone else and its guests cannot change it; "
                      "the organiser can move it" % ev.get("title"))
    op = {"op": "set_time", "id": ev["id"], "title": str(ev["title"])[:120], "start": ev["start"], "end": ev["end"],
          "new_start": ns.isoformat(), "new_end": ne.isoformat(), "guests": int(ev.get("guests") or 0),
          "account": ev.get("account_id") or account or "", "calendar": ev.get("calendar_id") or calendar_id or "primary",
          "days": 0, "minutes": 0}
    rec = run_calendar([op], conversation_id=conversation_id)
    _tell_pages("calendar", rec["receipt_id"])
    return {"status": rec["status"], "receipt_id": rec["receipt_id"], "text": rec.get("summary") or "",
            "items": rec.get("items") or []}


def organize_wiki(action: str, *, pages=None, to: str = "", new_name: str = "", tags=None,
                  moves=None, why: str = "", conversation_id: str | None = None,
                  owner_words: str = "", requested_by: str = "friday", replaces: str = "") -> dict:
    ops = plan_wiki(action, pages, to, new_name, tags, moves)
    klass, _why = classify_wiki({"action": action, "pages": pages, "moves": moves})
    return _local("wiki", str(action).lower(), ops, bulk=klass != "internal", why=why,
                  conversation_id=conversation_id, owner_words=owner_words,
                  requested_by=requested_by, replaces=replaces)


# ── Undo ────────────────────────────────────────────────────────────────────

def classify_undo(args: dict, conversation_id: str | None = None) -> tuple[str, str]:
    rec = _undo_target((args or {}).get("receipt_id"), conversation_id, strict=False)
    if rec and rec.get("domain") == "email":
        return "outward", "putting mail back changes Gmail"
    if rec and rec.get("domain") == "calendar":
        return "outward", "putting events back changes Google Calendar"
    if rec and rec.get("domain") == "tasks":
        return "outward", "putting tasks back changes Google Tasks"
    if rec and rec.get("domain") == "file_write":
        # Putting a file back writes over it, so it is judged as that write was:
        # inside Friday's output folders it runs, anywhere else it is asked.
        from agent_friday.governance import action_gate as _gate
        path = ((rec.get("undo") or {}).get("file") or {}).get("path")
        return _gate.classify_write(path)
    return "internal", "it puts back Friday's own local change"


def _undo_target(receipt_id, conversation_id, strict=True) -> dict | None:
    rid = str(receipt_id or "").strip()
    rec = journal.get(rid) if rid else journal.latest(conversation_id)
    if rec is None and rid and strict:
        raise Refused("there is no receipt %s" % rid)
    if rec is None and strict:
        raise Refused("there is nothing of Friday's to undo in this conversation")
    return rec


def undo(receipt_id: str = "", *, conversation_id: str | None = None, owner_words: str = "",
         by_owner: bool = False, requested_by: str = "friday") -> dict:
    """Undo one receipt. Files and pages go back at once; mail goes back on a
    card, unless the owner asked from their own page (by_owner)."""
    rec = _undo_target(receipt_id, conversation_id)
    if rec.get("undone"):
        return {"status": "nothing", "text": "That was already undone."}
    if not rec.get("undo"):
        return {"status": "nothing", "text": "That change has nothing to put back."}
    dom = rec.get("domain")
    if dom == "email" and not by_owner:
        n = sum(len(v) for v in ((rec.get("undo") or {}).get("email") or {}).values())
        detail = {"handler": HANDLER, "domain": "email_undo", "action": "undo",
                  "receipt_id": rec["receipt_id"], "count": n,
                  "conversation_id": conversation_id or "", "asked_with": words_hash(owner_words)}
        body = "Friday proposes to undo: %s\nThat puts %s back as they were." % (
            rec.get("summary") or "", _plural(n, "conversation"))
        card = _raise_card("email_undo", "undo", detail, requested_by=requested_by,
                           title="Friday wants to put back %s" % _plural(n, "conversation"), body=body)
        return {**card, "count": n, "readback": "Shall I put back the %s I %s?" % (
            _plural(n, "conversation"), EMAIL_ACTIONS.get(rec.get("action"), ("", "", "changed"))[2])}
    if dom == "calendar" and not by_owner:
        # Putting events back writes to Google like moving them did: one card, as the move had.
        n = len((rec.get("undo") or {}).get("calendar") or [])
        detail = {"handler": HANDLER, "domain": "calendar_undo", "action": "undo",
                  "receipt_id": rec["receipt_id"], "count": n,
                  "conversation_id": conversation_id or "", "asked_with": words_hash(owner_words)}
        _lines = _undo_lines(rec, "calendar")
        if _lines:
            detail["lines"] = _lines
        moved = all((r.get("op") or "move") == "move" for r in (rec.get("undo") or {}).get("calendar") or [])
        body = ("Friday proposes to undo: %s\nThat puts %s back at the times they had." % (
                    rec.get("summary") or "", _plural(n, "event")) if moved else
                "Friday proposes to undo: %s\n%s" % (rec.get("summary") or "",
                                                     " ".join(_undo_lines(rec, "calendar", titled=False))))
        card = _raise_card("calendar_undo", "undo", detail, requested_by=requested_by,
                           title="Friday wants to put back %s" % _plural(n, "event") if moved
                           else "Friday wants to undo %s" % _plural(n, "calendar change"), body=body)
        return {**card, "count": n, "readback": ("Shall I put back the %s I moved?" % _plural(n, "event"))
                if moved else "Shall I undo it? %s" % " ".join(_lines)}
    if dom == "tasks" and not by_owner:
        # Putting tasks back writes to Google Tasks (outward since A24): one card.
        n = len((rec.get("undo") or {}).get("tasks") or [])
        detail = {"handler": HANDLER, "domain": "tasks_undo", "action": "undo",
                  "receipt_id": rec["receipt_id"], "count": n, "lines": _undo_lines(rec, "tasks"),
                  "conversation_id": conversation_id or "", "asked_with": words_hash(owner_words)}
        body = "Friday proposes to undo: %s\n%s" % (rec.get("summary") or "",
                                                    " ".join(_undo_lines(rec, "tasks", titled=False)))
        card = _raise_card("tasks_undo", "undo", detail, requested_by=requested_by,
                           title="Friday wants to undo %s" % _plural(n, "task change"), body=body)
        return {**card, "count": n, "readback": "Shall I undo it? %s" % " ".join(detail["lines"])}
    if dom == "file_write":
        from agent_friday.services import file_write_receipts as _fwr
        out = _fwr.undo(rec)
        _tell_pages(dom, rec["receipt_id"])
        return {"status": out["status"], "receipt_id": out["receipt_id"], "text": _said(out)}
    out = (undo_email(rec) if dom == "email" else undo_files(rec) if dom == "files"
           else undo_wiki(rec) if dom == "wiki" else undo_media(rec) if dom == "media"
           else undo_calendar(rec) if dom == "calendar" else undo_tasks(rec) if dom == "tasks" else None)
    if out is None:
        raise Refused("Friday cannot undo that kind of change")
    _tell_pages(dom, rec["receipt_id"])
    return {"status": out["status"], "receipt_id": out["receipt_id"], "text": _said(out)}


# ── Approved batches ────────────────────────────────────────────────────────

_RUNS: dict[str, dict] = {}      # approval id -> {"event", "receipt"}
_RUNS_LOCK = threading.Lock()


def _execute(detail: dict, approval_id: str | None) -> dict:
    dom = detail.get("domain")
    if dom == "email":
        return run_email(detail, approval_id=approval_id)
    if dom == "email_undo":
        rec = journal.get(detail.get("receipt_id") or "")
        if not rec:
            raise Refused("the receipt to undo is gone")
        return undo_email(rec, approval_id=approval_id)
    if dom == "calendar_undo":
        rec = journal.get(detail.get("receipt_id") or "")
        if not rec:
            raise Refused("the receipt to undo is gone")
        if rec.get("undone"):
            raise Refused("those events were already put back")
        return undo_calendar(rec)
    if dom == "tasks_undo":
        rec = journal.get(detail.get("receipt_id") or "")
        if not rec:
            raise Refused("the receipt to undo is gone")
        if rec.get("undone"):
            raise Refused("those tasks were already put back")
        return undo_tasks(rec)
    if dom == "files":
        return run_files(detail.get("ops") or [], approval_id=approval_id,
                         conversation_id=detail.get("conversation_id"))
    if dom == "wiki":
        return run_wiki(detail.get("ops") or [], approval_id=approval_id,
                        conversation_id=detail.get("conversation_id"))
    if dom == "media":
        return run_media(detail.get("ops") or [], approval_id=approval_id,
                         conversation_id=detail.get("conversation_id"))
    if dom == "calendar":
        return run_calendar(detail.get("ops") or [], approval_id=approval_id,
                            conversation_id=detail.get("conversation_id"))
    raise Refused("unknown batch")


def _close_batch(decision_ref, rec, ok: bool) -> None:
    """The batch's own result closes the checkpoint's decision for it:
    complete or partial -> executed, anything else -> failed. Never raises."""
    try:
        from agent_friday.governance import action_gate
        status = str((rec or {}).get("status") or "")
        action_gate.close_external(decision_ref, ok, detail=("batch_" + status)[:40] if status else
                                   ("batch_done" if ok else "batch_failed"))
    except Exception:  # noqa: BLE001 - a receipt never changes the batch
        pass


#: The action-ledger kind of an approved batch's run markers (NS-34.16-4): ``started`` is
#: written (durably) before the batch can touch anything, ``finished`` when it ends either
#: way, and ``interrupted`` when a later start finds a run that never finished
#: (card_recovery.settle_interrupted_batches). Counts and codes only: never a name, a
#: subject, an address or a path.
RUN_KIND = "item_batch_run"
#: Who a batch's card names as its user when the batch records its own end
#: (``approvals.mark_used(..., END_ACTOR, ...)``). The governance checkpoint already
#: burns the card (``used_at``, ``used_by`` the requester) when it allows the batch,
#: BEFORE it runs, so ``used_at`` alone never means the batch ended: only this actor does
#: (card_recovery.settle_interrupted_batches).
END_ACTOR = "item_actions"
#: What of the batch's decision a ``started`` marker keeps, so a later start can close it.
_RUN_REF_KEYS = ("seq", "hash", "tool", "class", "decision", "action_id", "policy_version", "approval")


def batch_count(detail: dict) -> int:
    """How many things an approved batch changes (its ops, or the conversations it names)."""
    detail = detail or {}
    try:
        if detail.get("count") is not None:
            return max(0, int(detail.get("count")))
    except (TypeError, ValueError):
        pass
    for k in ("ops", "thread_ids", "refs"):
        v = detail.get(k)
        if isinstance(v, (list, tuple)) and v:
            return len(v)
    return 0


def _run_mark(state: str, run_id: str, approval_id: str | None, detail: dict,
              decision_ref: dict | None = None, **extra) -> bool:
    """Write one run marker; True when it was written. Never raises. A ``started`` marker
    also records when this process started, so a later start can tell this process (still
    running the batch) from a gone one that reused its pid."""
    try:
        from agent_friday.services import action_ledger
        rec = {"run_id": run_id, "state": state, "approval_id": approval_id or "",
               "domain": str((detail or {}).get("domain") or "")[:20],
               "action": str((detail or {}).get("action") or "")[:20],
               "count": batch_count(detail), "pid": os.getpid(), "at": time.time(), **extra}
        if state == "started":
            try:
                from agent_friday.services import card_recovery
                rec["pid_started"] = card_recovery.process_started()
            except Exception:  # noqa: BLE001
                rec["pid_started"] = None
            if isinstance(decision_ref, dict):
                rec["decision_ref"] = {k: decision_ref.get(k) for k in _RUN_REF_KEYS}
        action_ledger.append(RUN_KIND, rec, durable=state == "started")
        return True
    except Exception as e:  # noqa: BLE001
        _log.warning("approved batch: the %s marker could not be written (%s)", state, type(e).__name__)
        return False


def _start(detail: dict, approval_id: str | None, decision_ref: dict | None = None) -> threading.Event:
    from agent_friday.governance import action_gate
    # the batch runs on its own thread: its result closes the decision, not a request
    action_gate.defer_external(decision_ref)
    ev = threading.Event()
    with _RUNS_LOCK:
        _RUNS[approval_id or ""] = {"event": ev, "receipt": None}
        for old in list(_RUNS)[:-100]:
            _RUNS.pop(old, None)
    # On disk before anything can be touched: a process killed from here on leaves a run
    # that started and never finished, which the next start finds and tells the owner about
    # (card_recovery.settle_interrupted_batches). The card is already burned by the checkpoint
    # that allowed the batch (used_at, used_by the requester); only the batch's own end names
    # END_ACTOR as its user.
    run_id = journal.new_id().replace("rcpt_", "brun_", 1)
    if not _run_mark("started", run_id, approval_id, detail, decision_ref):
        # Without its started marker a crash mid-batch could never be found and told: the
        # batch does not start. Its decision closes failed, the card is spent, the owner is told.
        text = ("You approved it, but Friday could not record that it was starting, so it did "
                "not start. Nothing changed. Ask again to retry.")
        _close_batch(decision_ref, None, False)
        if approval_id:
            try:
                from agent_friday.services import approvals as ap
                ap.mark_used(approval_id, END_ACTOR,
                             {"ok": False, "error": "run marker not written", "summary": text})
            except Exception:  # noqa: BLE001
                pass
        _post_back(detail.get("conversation_id"), text, approval_id)
        _notify("Not done", text, "warning")
        _tell_held(detail, "declined", card_id=approval_id or "")
        with _RUNS_LOCK:
            run = _RUNS.get(approval_id or "")
            if run is not None:
                run["receipt"] = {"status": "failed", "summary": text}
        ev.set()
        return ev

    def work():
        from agent_friday.services import approvals as ap
        rec = None
        try:
            rec = _execute(detail, approval_id)
            text = rec["summary"] + (" Say \u201cundo that\u201d to put it back."
                                     if rec.get("undo") else "")
            ok = rec["status"] in ("complete", "partial")
        except Exception as e:
            _log.warning("approved batch failed: %s", e)
            text = "The approved change did not happen: %s" % (
                getattr(e, "user_message", "") or exception_text(e))
            ok = False
        except BaseException:
            # the thread is being torn down (SystemExit, KeyboardInterrupt): its decision still
            # closes, failed, and whoever waits on the run is let go; then it goes on as before.
            # A crash (a kill, os._exit, power loss) never reaches here: it leaves only the
            # started marker, which the next start judges interrupted.
            _run_mark("finished", run_id, approval_id, detail, ok=False, end="torn_down")
            _close_batch(decision_ref, None, False)
            with _RUNS_LOCK:
                run = _RUNS.get(approval_id or "")
                if run is not None:
                    run["receipt"] = {"status": "failed", "summary": "The approved change was interrupted."}
            ev.set()
            raise
        _close_batch(decision_ref, rec, ok)
        if approval_id:
            try:
                ap.mark_used(approval_id, END_ACTOR,
                             {"ok": ok, "receipt_id": (rec or {}).get("receipt_id"),
                              "summary": text[:300]})
            except Exception:
                pass
        # last: a process killed before this leaves a run a later start finds (its decision
        # and card are already closed then, and are left as they are)
        _run_mark("finished", run_id, approval_id, detail, ok=bool(ok),
                  status=str((rec or {}).get("status") or ("complete" if ok else "failed"))[:20])
        _post_back(detail.get("conversation_id"), text, approval_id)
        _tell_call(detail.get("conversation_id"), rec, ok)
        _notify("Done" if ok else "Not done", text, "info" if ok else "warning")
        if rec:
            _tell_pages(detail.get("domain", "").replace("_undo", ""), rec["receipt_id"])
        _tell_held(detail, "done" if ok else "declined", receipt_id=(rec or {}).get("receipt_id") or "",
                   card_id=approval_id or "")
        _scrub_if_titled(detail, approval_id)
        with _RUNS_LOCK:
            run = _RUNS.get(approval_id or "")
            if run is not None:
                run["receipt"] = rec or {"status": "failed", "summary": text}
        ev.set()

    try:
        threading.Thread(target=work, name="item-batch", daemon=True).start()
    except BaseException:
        _run_mark("finished", run_id, approval_id, detail, ok=False, end="not_started")
        action_gate.close_external(decision_ref, False, detail="batch_not_started")
        raise
    return ev


def _tell_call(conversation_id: str | None, rec: dict | None, ok: bool) -> None:
    """A live voice call on the conversation hears how an approved batch
    ended, in counts: that call is the cloud voice model, which is never
    handed a name (voice-tool-contract.md §5)."""
    cid = str(conversation_id or "").strip()
    if not cid:
        return
    try:
        from agent_friday.services import voice_live_channel as vlc
        if not vlc.is_live(cid):
            return
        if ok and rec:
            line = "The approved change finished: %s" % (rec.get("said") or "done.")
            if rec.get("undo"):
                line += " They can say \u201cundo that\u201d to put it back."
        else:
            line = "The approved change did not happen; the reason is on their screen."
        from agent_friday.services import notice_registry as _nr
        _nr.voice_say("E75", cid, line, kind="result")
    except Exception as e:
        _log.info("could not tell the live call: %s", e)


def _scrub_if_titled(detail: dict, approval_id) -> None:
    """A decided calendar or tasks card keeps no title (release-lead call 2026-10-24)."""
    if approval_id and (detail or {}).get("domain") in ("calendar", "calendar_undo", "tasks_undo"):
        from agent_friday.services import change_receipts as _cr
        _cr.scrub_card(approval_id)


def _on_decision(record: dict) -> None:
    detail = record.get("payload") or {}
    if detail.get("handler") != HANDLER:
        return
    if (record.get("status") or "").lower() != "approved":
        if (record.get("status") or "").lower() in ("denied", "blocked", "expired"):
            _tell_held(detail, "declined", card_id=record.get("approval_id") or "")
            _scrub_if_titled(detail, record.get("approval_id"))
        return
    from agent_friday.governance import action_gate
    from agent_friday.services import approvals as ap
    aid = record.get("approval_id")
    if not ap.claim_for_execution(aid):
        return
    name = _action_name(detail.get("domain", ""), detail.get("action", ""))
    v = action_gate.authorize_external(name, detail, requested_by="owner approval", approval_id=aid)
    if v.action != "allow":
        ap.mark_used(aid, END_ACTOR, {"ok": False, "error": v.reason})
        _post_back(detail.get("conversation_id"),
                   "You approved it, but Friday's governance check held it: %s. Nothing changed." % v.reason,
                   aid)
        _scrub_if_titled(detail, aid)
        return
    _start(detail, aid, action_gate.decision_ref_of(v))


def wait_for(approval_id: str, timeout: float) -> dict | None:
    """The receipt of an approved batch, once it has finished (None if it is
    still running after `timeout`)."""
    with _RUNS_LOCK:
        run = _RUNS.get(approval_id)
    if run is None:
        return None
    if run["event"].wait(max(0.0, timeout)):
        return run["receipt"]
    return None


# ── Answering a card in words ──────────────────────────────────────────────

def is_laya_card(card_id: str) -> bool:
    """True for an organize card Laya raised herself (laya_safe_writes)."""
    try:
        from agent_friday.services import approvals as ap
        rec = ap.get_approval(str(card_id or "").strip())
        return bool(rec and (rec.get("payload") or {}).get("origin") == "laya_safe_write")
    except Exception:
        return False


LAYA_CARD_BUTTON = ("NOT RECORDED: a card Laya raised is approved with its Approve button on your screen; "
                    "a typed reply does not approve it. You can still say no here to decline it.")
#: A yes the device-unlock rule refused (Stephen 12-08): the card is neither approved nor declined; it waits, and the
#: words that follow (approvals' own refusal) say how to approve it.
UNLOCK_WAIT = "NOT APPROVED YET, still waiting: %s Nothing was changed. Tell them how to approve it."


def typed_decision(words: str, card_id: str | None = None) -> str | None:
    """'approve', 'deny' or None from the owner's typed words, by the chat
    confirmation gate's rule (agent._is_affirmative): the whole reply must
    approve, so "yes, but not those" approves nothing, and a reply that reads
    both ways is neither. Spoken words go through the voice path instead
    (local_context.decide_by_voice); nothing here adds a way to say yes."""
    from agent_friday.services import agent as _ag
    w = str(words or "")
    if _ag._is_negative(w):
        return "deny"
    if _ag._is_affirmative(w):
        # Never an approval of a card Laya raised herself: that card is approved with its own button.
        return None if (card_id is not None and is_laya_card(card_id)) else "approve"
    return None


def _not_recorded(want: str, room_mode: bool) -> dict:
    return {"ok": False, "text": "NOT RECORDED: the user's own words did not %s it%s. Ask them directly." % (
        "approve" if want == "approve" else "decline",
        " (with several people in the room, a spoken OK must name Friday)" if room_mode else "")}


#: What a spoken approval of a card whose question was not voiced is told.
UNVOICED_LAYA_CARD = ("I have not read that card out to you in this conversation, so I cannot take a yes for it. "
                      "Press Approve on it on your screen, or ask me to read it again and answer after I have.")
LAYA_CARD_NOT_ON_LIVE = ("That card is approved on your screen with its Approve button; it is not read out or "
                         "approved on this call.")


def unvoiced_text(card_id: str) -> str:
    """What a refused unheard yes says: a Laya card cannot be approved by naming its action, so the owner is
    told what does work."""
    return UNVOICED_LAYA_CARD if is_laya_card(card_id) else UNVOICED_CARD


UNVOICED_CARD = ("NOT RECORDED: Friday has not been heard asking that card's question in full, "
                 "so a bare yes or no cannot decide it. Ask the user to confirm on screen, or "
                 "to say what the card does (for example, 'yes, archive them').")


def card_action_words(card_id: str) -> set:
    """The words that name a card's action: its action key and, for mail, the
    verb the card is titled with. Nothing looser (no synonyms, no inflections)
    counts as naming it; an unknown card names nothing."""
    from agent_friday.services import approvals as ap
    rec = ap.get_approval(str(card_id or "").strip()) or {}
    action = str((rec.get("payload") or {}).get("action") or "").strip().lower()
    if not action:
        return set()
    words = set(action.split("_"))
    if action in EMAIL_ACTIONS:
        words.add(EMAIL_ACTIONS[action][0])
    return {w for w in words if w}


def card_in_conversation(card_id: str, conversation_id) -> bool:
    """True when the card was raised in ``conversation_id`` (and it names one)."""
    try:
        from agent_friday.services import approvals as ap
        rec = ap.get_approval(str(card_id or "").strip()) or {}
        mine = str((rec.get("payload") or {}).get("conversation_id") or "").strip()
        return bool(mine) and mine == str(conversation_id or "").strip()
    except Exception:
        return False


def unvoiced_card_approval_blocked(card_id: str, owner_words: str, room_mode: bool = False) -> bool:
    """True when the owner's spoken words would APPROVE ``card_id`` (however
    they are worded: "yes, Friday", "yeah sure", "uh, yes") but the card's
    question is not known to have been voiced and the words do not name its
    action. A refusal, or words that decide nothing, are never blocked. The
    caller applies this only to a card it cannot show was voiced this turn."""
    from agent_friday.services import local_context as _lc
    try:
        verdict = _lc.spoken_decision(owner_words, room_mode)
    except Exception:
        return True
    if verdict in (None, "deny"):
        return False
    if is_laya_card(card_id):
        return True         # a card Laya raised: only a delivered line counts; naming its action is no substitute
    said = set(re.findall(r"[a-z]+", str(owner_words or "").lower()))
    return not (said & card_action_words(card_id))


def answer_card(card_id: str, claimed: str, owner_words: str, *, room_mode: bool = False,
                surface: str = "chat") -> dict:
    """Decide one of Friday's organize cards from the owner's own words.

    Spoken words decide through local_context.decide_by_voice, the one way a
    card is decided by voice (a no wins; in a room a yes names Friday); typed
    words by the chat gate's whole-reply rule. Either way the words must come
    after the card was raised."""
    from agent_friday.services import approvals as ap
    rec = ap.get_approval(str(card_id or "").strip())
    if not rec or (rec.get("payload") or {}).get("handler") != HANDLER:
        return {"ok": False, "text": "NOT RECORDED: there is no pending organize card with that id."}
    if rec.get("status") != "pending":
        return {"ok": False, "text": "NOT RECORDED: that card is already %s." % rec.get("status")}
    if not str(owner_words or "").strip():
        return {"ok": False, "text": "NOT RECORDED: there are no words from the user to go by."}
    if words_hash(owner_words) == (rec.get("payload") or {}).get("asked_with"):
        return {"ok": False, "text": "NOT RECORDED: the user has not answered since the card was raised. "
                                     "Read it back and ask."}
    want = {"approve": "approve", "yes": "approve", "decline": "deny", "deny": "deny",
            "no": "deny"}.get(str(claimed or "").strip().lower())
    if want is None:
        return {"ok": False, "text": "NOT RECORDED: the decision is approve or decline."}
    spoken = str(surface or "").startswith("voice")
    if want == "approve" and not spoken and (rec.get("payload") or {}).get("origin") == "laya_safe_write":
        return {"ok": False, "text": LAYA_CARD_BUTTON}
    if spoken:
        from agent_friday.services import local_context as _lc
        got = _lc.decide_by_voice(rec["approval_id"], owner_words, room_mode, want)
        if got.get("unlock"):
            return {"ok": False, "text": UNLOCK_WAIT % got.get("error")}
        if "error" in got:
            return _not_recorded(want, room_mode)
        won, status = bool(got.get("won")), got.get("status")
    else:
        if typed_decision(owner_words, rec["approval_id"]) != want:
            return _not_recorded(want, room_mode)
        # A typed answer is never the screen's press, whatever the turn calls its surface.
        typed_surface = str(surface or "chat")
        if typed_surface in ("ui", "screen"):
            typed_surface = "chat"
        out, won = ap.decide_with_outcome(rec["approval_id"], want,
                                          decided_by="owner:%s" % typed_surface)
        if (out or {}).get("unlock_refused"):
            return {"ok": False, "text": UNLOCK_WAIT % out["unlock_refused"]}
        status = (out or {}).get("status")
    if not won:
        return {"ok": False, "text": "That card was already decided (%s)." % status}
    if want == "deny":
        return {"ok": True, "text": "Recorded: declined. Nothing was changed."}
    done = wait_for(rec["approval_id"], WAIT_VOICE_S if spoken else WAIT_CHAT_S)
    if done is None:
        # The finished batch reports to the conversation that raised the card.
        cid = (rec.get("payload") or {}).get("conversation_id")
        told = False
        try:
            from agent_friday.services import voice_live_channel as vlc
            told = spoken and vlc.is_live(cid)
        except Exception:
            pass
        return {"ok": True, "text": "RUNNING: approved, and still working. " + (
            "The outcome is told to you when it finishes." if told else
            "The result will be posted in the conversation when it finishes.")}
    return {"ok": True, "receipt_id": done.get("receipt_id"),
            "text": "Approved and done: %s" % _said(done)}


_HOOKS_REGISTERED = False


def register_hooks() -> None:
    """Idempotent; called at import."""
    global _HOOKS_REGISTERED
    if _HOOKS_REGISTERED:
        return
    try:
        from agent_friday.services import approvals as ap
        ap.register_decision_hook(APPROVAL_KIND, _on_decision)
        _HOOKS_REGISTERED = True
    except Exception as e:
        _log.warning("could not register the organize hook: %s", e)


register_hooks()
