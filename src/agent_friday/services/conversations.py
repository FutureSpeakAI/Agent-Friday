"""Conversations — many working threads, one memory.

A single transcript that "+ New Chat" clears means there is no such thing as
going back to an earlier conversation. The maintainer's requirement: "I want
to trigger background tasks, go to a new chat, talk with a different model,
then go back to the other chat to get an update from the other model while
the other other model does something in the background too."

This is the store that makes a conversation a real object, per
docs/design/implemented/conversations-and-concurrency.md §3.1. Two rules from that spec are
load-bearing and easy to get wrong:

  * **Transcripts are isolated; memory is shared.** A turn in conversation A is
    never context for conversation B. But ChromaDB, the wiki, the knowledge
    graph and the vault context are Friday's *memory* and stay global — what
    she knows does not fork per chat.
  * **A conversation with `seat = null` follows the global default AT DISPATCH
    TIME**, not a snapshot taken when it was created. So today's
    single-conversation behaviour is the degenerate case of this design, and
    nothing changes for anyone who never opens a second chat.

Layout, one directory per conversation:

    ~/.friday/conversations/<conversation_id>/
        conversation.json     metadata; atomic tmp+fsync+replace, the house pattern
        messages.jsonl        append-only, one message per line

Append-only matters: a crash mid-write costs the last line, not the thread. The
old chat_history.json rewrote the entire history on every turn, which is why a
half-written file could take the lot.
"""
from __future__ import annotations

import json
import os
import secrets
import threading
import time
from pathlib import Path

from agent_friday.core import FRIDAY_DIR
from agent_friday.paths import contained, safe_name

# The conversation everything unaddressed reports into: voice, channels, the
# scheduler, and any caller that predates conversation_id. Named rather than
# "the first one" so the target is stable across restarts and deletions.
MAIN_ID = "conv-main"

_LOCK = threading.RLock()
_SEAT_CHANGES: dict[str, str] = {}
_PRUNE_KEEP = 500          # per conversation, matching the old global prune

# Conversations the owner deleted in this process, and their message ids. A
# reply that finishes after the delete must not write the conversation back
# (append would recreate it) nor index its turn (model_router's indexing
# thread asks ``message_deleted``). Main is emptied, not removed, so it is
# held by the time of its delete instead: a message stamped before that is
# refused, a new one is not.
_DELETED: set[str] = set()
_DELETED_MIDS: set[str] = set()
_MAIN_DELETED_AT = 0.0


def _root() -> Path:
    return Path(FRIDAY_DIR) / "conversations"


def _dir(cid: str) -> Path:
    """The conversation's folder. Raises ValueError unless the id is one plain
    name inside the conversations root; ids arrive in requests."""
    return contained(_root(), safe_name(cid, what="conversation id"))


def new_id() -> str:
    return "conv-" + secrets.token_hex(4)


def _atomic_write(path: Path, text: str) -> None:
    """tmp + fsync + replace — the durability guarantee used for settings.

    A half-written conversation.json would otherwise read as a missing
    conversation, and a missing conversation is an erased one.
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(text, encoding="utf-8")
    try:
        with open(tmp, "rb") as fh:
            os.fsync(fh.fileno())
    except Exception:
        pass
    tmp.replace(path)


def _blank(cid: str, title: str = "New chat") -> dict:
    now = time.time()
    return {
        "id": cid,
        "title": title,
        "created_at": now,
        "last_active_at": now,
        # null means "follow the global capability_routing.reasoning, resolved
        # per turn". Not a snapshot: see the module docstring.
        "seat": None,
        "status": "active",
        # Which project folder this thread sits in, or None for loose chats.
        # The conversation owns this, not the project: see projects.py on why
        # membership has exactly one writer.
        "project": None,
        # Which codebase this thread's panel is bound to (services/codebases),
        # or None. "+ Codebase" sets it; the panel shows Preview, Files and
        # Changes when it is set.
        "codebase": None,
        # When this thread was pinned to the top of the sidebar, or None.
        #
        # A TIMESTAMP RATHER THAN A FLAG, and named apart from the `pinned`
        # below on purpose. `pinned` here is a list of pinned MESSAGE ids - a
        # different feature that predates thread pinning and still drives
        # `clear` and `prune`. The list endpoint used to flatten it to a
        # boolean and hand it to the UI under the name `pinned`, where it read
        # exactly like "this thread is pinned" and always meant False. Two
        # features, one word, one of them silently broken; so they get two
        # words. The timestamp also gives pin ordering for free.
        "pinned_at": None,
        "pinned": [],
        "totals": {"turns": 0, "cost_usd": 0.0, "tokens": 0},
    }


# ── Metadata ────────────────────────────────────────────────────────────────

def load(cid: str) -> dict | None:
    try:
        p = _dir(cid) / "conversation.json"
    except ValueError:
        return None
    if not p.exists():
        return None
    try:
        d = json.loads(p.read_text(encoding="utf-8"))
        return d if isinstance(d, dict) else None
    except Exception:
        return None


def save(conv: dict) -> dict:
    with _LOCK:
        conv["last_active_at"] = conv.get("last_active_at") or time.time()
        _atomic_write(_dir(conv["id"]) / "conversation.json",
                      json.dumps(conv, indent=2))
    return conv


def create(title: str = "New chat", seat: dict | None = None,
           cid: str | None = None) -> dict:
    with _LOCK:
        conv = _blank(cid or new_id(), title)
        _DELETED.discard(conv["id"])      # made again on purpose: usable again
        if seat:
            conv["seat"] = seat
        _dir(conv["id"]).mkdir(parents=True, exist_ok=True)
        (_dir(conv["id"]) / "messages.jsonl").touch(exist_ok=True)
        return save(conv)


def ensure_main() -> dict:
    """The main conversation, created (and migrated into) on first need."""
    conv = load(MAIN_ID)
    if conv is None:
        conv = create(title="Main", cid=MAIN_ID)
        _migrate_legacy_history(conv)
    return conv


def list_all(include_archived: bool = True) -> list[dict]:
    out = []
    root = _root()
    if root.exists():
        for d in root.iterdir():
            if not d.is_dir():
                continue
            conv = load(d.name)
            if conv is None:
                continue
            if not include_archived and conv.get("status") == "archived":
                continue
            out.append(conv)
    out.sort(key=lambda c: c.get("last_active_at") or 0, reverse=True)
    return out


def begin_seat_change(cid: str) -> str:
    """Reserve this selection before validation can yield to a newer request."""
    with _LOCK:
        token = secrets.token_hex(16)
        _SEAT_CHANGES[cid] = token
        return token


def finish_seat_change(cid: str, token: str, *, pending: bool = False,
                       **fields) -> tuple[dict | None, bool]:
    """Only the newest pending selection may write the seat."""
    with _LOCK:
        superseded = _SEAT_CHANGES.get(cid) != token
        if superseded:
            fields.pop("seat", None)
        elif not pending:
            _SEAT_CHANGES.pop(cid, None)
        return (patch(cid, **fields) if fields else load(cid)), superseded


def patch(cid: str, **fields) -> dict | None:
    """Rename / archive / rebind seat / refile / pin. Unknown keys ignored."""
    with _LOCK:
        conv = load(cid)
        if conv is None:
            return None
        for k in ("title", "status", "seat", "pinned", "pinned_at",
                  "project", "codebase", "totals"):
            if k in fields:
                conv[k] = fields[k]
        # Filing a chat is not working in it. Re-stamping last_active_at on a
        # refile or a pin would shuffle the whole sidebar every time you
        # tidied it, and tidying that reorders what you were tidying is worse
        # than no tidying at all.
        if any(k in fields for k in ("title", "status", "seat", "totals")):
            conv["last_active_at"] = time.time()
        return save(conv)


def mark_outside_content(cid: str, why: str) -> dict | None:
    """This conversation has read outside content (governance/outside_content).
    Set once, never cleared, and not touched by `patch`: a pre-approved send
    is never used in it again. Does not create a conversation."""
    with _LOCK:
        conv = load(cid)
        if conv is None or conv.get("outside_content"):
            return conv
        conv["outside_content"] = {"at": time.time(), "why": str(why or "")[:200]}
        return save(conv)


def effective_seat(cid: str) -> dict | None:
    """The seat a turn in this conversation should actually run on.

    The order is global default, then project, then the chat itself, with the
    most specific winner - and the chat still overrides its project, so
    pinning one thread in a Bonsai project to Sonnet works.

    RESOLVED PER TURN, NEVER SNAPSHOTTED. That is the existing rule for a null
    conversation seat, stated at the top of this module, and inserting a
    project level does not get to change it: renaming a project's default
    model has to affect the chats inside it immediately, or the default is
    not a default but a stamp applied at creation time.

    Returns None for "no binding at either level", which the router already
    reads as "follow the global capability_routing default".
    """
    return effective_seat_of(load(cid) or {})


def effective_seat_of(conv: dict, project_seats: dict | None = None):
    """`effective_seat` for a conversation record already in hand.

    The list endpoint summarises every conversation it just read. Going back to
    disk for each one - and then again for its project - would make listing N
    chats cost 2N+ file reads on a surface the sidebar polls. Pass a
    `{project_id: seat}` map built once and it costs none.
    """
    seat = (conv or {}).get("seat")
    if isinstance(seat, dict) and (seat.get("model") or "").strip():
        return seat
    pid = (conv or {}).get("project")
    if not pid:
        return None
    if project_seats is not None:
        pseat = project_seats.get(pid)
    else:
        try:
            from agent_friday.services import projects as _proj
            pseat = (_proj.load(pid) or {}).get("seat")
        except Exception:
            return None
    if isinstance(pseat, dict) and (pseat.get("model") or "").strip():
        return pseat
    return None


def project_instructions(cid: str) -> str:
    """Standing instructions from this chat's project, or ''.

    Charged as input tokens on every turn in the project, which is why
    projects.MAX_INSTRUCTIONS exists.
    """
    pid = (load(cid) or {}).get("project")
    if not pid:
        return ""
    try:
        from agent_friday.services import projects as _proj
        return str((_proj.load(pid) or {}).get("instructions") or "")
    except Exception:
        return ""


# ── Messages ────────────────────────────────────────────────────────────────

def append(cid: str, message: dict, *, settings: dict | None = None, before_write=None) -> dict:
    """Append one message. Creates the conversation if it does not exist.

    Auto-titles from the first user message: a list of conversations all called
    "New chat" is a list you cannot navigate.

    Off the record, the message is kept in this session's memory only: no
    messages.jsonl line, no title taken from it, no conversation file touched.
    A caller already holding the store lock can supply its settings snapshot
    to avoid resolving provider availability inside that critical section.
    """
    from agent_friday.services import off_record as _off
    unsaved = (_off.skip("conversations") if settings is None
               else _off.skip("conversations", settings))
    with _LOCK:
        if _refused_after_delete(cid, message):
            # Deleted while this reply was being written: nothing is written
            # back, and its id is remembered so its indexing is refused too.
            if message.get("id"):
                _DELETED_MIDS.add(str(message["id"]))
            return message
        conv = load(cid) if not unsaved else None
        # Scoped asynchronous callers can revalidate after settings resolution
        # and while project changes are excluded by the canonical store lock.
        if before_write is not None:
            before_write()
        if unsaved:
            message.setdefault("id", secrets.token_hex(8))
            return _off.remember(cid, message)
        if conv is None:
            conv = create(cid=cid)
        # A key in the text is withheld before the line is written: this file
        # is the transcript every later read, search and title comes from.
        if isinstance(message.get("text"), str):
            from agent_friday.services.pasted_secrets import withhold
            message["text"] = withhold(message["text"])[0]
        message.setdefault("id", secrets.token_hex(8))
        message.setdefault("ts", time.time())
        with open(_dir(cid) / "messages.jsonl", "a", encoding="utf-8") as fh:
            fh.write(json.dumps(message, ensure_ascii=False) + "\n")
        # Searchable from now on (services/conversation_fts cleans keys first).
        _fts("add", cid, message)

        conv["last_active_at"] = time.time()
        if message.get("role") == "user":
            conv.setdefault("totals", {})["turns"] = \
                (conv.get("totals", {}).get("turns") or 0) + 1
            if conv.get("title") in (None, "", "New chat"):
                t = " ".join(str(message.get("text") or "").split())[:60]
                if t:
                    conv["title"] = t
        save(conv)
        return message


def _stamp(message: dict) -> float | None:
    """A message's own time (``ts`` seconds, else its ISO ``timestamp``)."""
    ts = message.get("ts")
    if isinstance(ts, (int, float)) and not isinstance(ts, bool):
        return float(ts)
    iso = message.get("timestamp")
    if isinstance(iso, str) and iso:
        try:
            from datetime import datetime
            return datetime.fromisoformat(iso).timestamp()
        except ValueError:
            return None
    return None


def _refused_after_delete(cid: str, message: dict) -> bool:
    if message.get("id") and str(message["id"]) in _DELETED_MIDS:
        return True
    if cid == MAIN_ID:
        if not _MAIN_DELETED_AT:
            return False
        at = _stamp(message)
        return at is not None and at < _MAIN_DELETED_AT
    return str(cid) in _DELETED


def was_deleted(cid: str) -> bool:
    """The owner deleted this conversation in this process (Main never is)."""
    return str(cid or "") in _DELETED


def message_deleted(mid) -> bool:
    """This message belongs to a conversation the owner deleted (or was
    refused because it finished after the delete): it is never indexed."""
    return bool(mid) and str(mid) in _DELETED_MIDS


def messages(cid: str, limit: int | None = None) -> list[dict]:
    """Stored messages, then this session's off-record ones (memory only)."""
    from agent_friday.services import off_record as _off
    out = _stored_messages(cid) + _off.recalled(cid)
    return out[-limit:] if limit else out


TAIL_BYTES = 64 * 1024


def last_message(cid: str) -> dict | None:
    """The newest message, as ``messages(cid)[-1]`` would give it, reading only the end of the file: a chat list
    of a hundred long chats costs a hundred small reads, not a hundred transcripts.
    Held by test_the_last_message_is_read_from_the_tail (tests/unit/test_tv_chats_both_ways.py)."""
    from agent_friday.services import off_record as _off
    recalled = _off.recalled(cid)
    if recalled:
        return recalled[-1]
    try:
        p = _dir(cid) / "messages.jsonl"
    except ValueError:
        return None
    try:
        size = p.stat().st_size
        with open(p, "rb") as fh:
            fh.seek(max(0, size - TAIL_BYTES))
            tail = fh.read()
    except OSError:
        return None
    lines = tail.split(b"\n")
    if size > TAIL_BYTES:
        lines = lines[1:]                     # the first piece may start mid-line
    for raw in reversed(lines):
        raw = raw.strip()
        if not raw:
            continue
        try:
            return json.loads(raw.decode("utf-8"))
        except Exception:
            continue                          # one bad line never costs the thread
    if size > TAIL_BYTES:                     # a last message longer than the tail: read it the long way
        out = _stored_messages(cid)
        return out[-1] if out else None
    return None


def _stored_messages(cid: str) -> list[dict]:
    try:
        p = _dir(cid) / "messages.jsonl"
    except ValueError:
        return []
    if not p.exists():
        return []
    out = []
    try:
        with open(p, "r", encoding="utf-8") as fh:
            for line in fh:
                line = line.strip()
                if not line:
                    continue
                try:
                    out.append(json.loads(line))
                except Exception:
                    continue          # one bad line never costs the thread
    except Exception:
        return []
    return out


def find(cid: str, message_id: str) -> dict | None:
    """The stored (or off-record) message with this id, or None."""
    if not message_id:
        return None
    for m in messages(cid):
        if m.get("id") == message_id:
            return m
    return None


class BranchError(RuntimeError):
    """A branch was refused because something it must check could not be checked."""


def _is_off_record(m: dict) -> bool:
    return bool(m.get("off_record") or (m.get("meta") or {}).get("off_record"))


def branch(cid: str, at_message_id: str) -> dict | None:
    """A new conversation holding copies of the lines up to and including this message (NS-21.4-5).

    TRANSCRIPT ONLY, NEVER A SECOND MEMORY. The copies are written straight to the new messages.jsonl, not through
    `append()`: no title is taken from them, no turn is counted twice in search, and nothing reaches the memory
    hooks that run after a live turn. Each copy carries ``meta.copied_from`` ({cid, mid}), and
    conversation_fts._indexable refuses such a line, so neither the search index nor a vector-memory rebuild from
    the transcripts holds a second copy of what the original already holds; a turn the owner forgot stays out of
    both. Messages written in the branch afterwards go through `append()` like any other turn.

    A TURN THE OWNER FORGOT NEVER ENTERS A BRANCH. Forget-person keeps the transcript and records the message id
    (conversation_fts.forget_turns); the replay paths hide a forgotten turn by that id. A copy has a new id, so a
    forgotten turn (by its own id, or, for a line that is itself a copy, by the turn it came from) is left out and is
    never a branch point, and the forgotten list is read strictly: when it cannot be read the branch is refused
    (BranchError) rather than risk carrying a forgotten turn out under a new id. A copy of a copy keeps the original
    turn's ``copied_from``, so a turn forgotten after the branch is still caught by conversation_fts.forgotten_messages
    in every replay.

    Off-the-record lines are never copied and are never a branch point. The branch keeps the source's
    outside-content mark (a pre-approved send is never used in it either), project, seat and codebase. Returns the
    new conversation, or None when the conversation or the message is unknown (or the conversation was deleted).
    Held by tests/unit/test_conversation_branch.py.
    """
    if not at_message_id or was_deleted(cid):
        return None
    with _LOCK:
        src = load(cid)
        if src is None:
            return None
        stored = _stored_messages(cid)
        cut = next((i for i, m in enumerate(stored) if m.get("id") == at_message_id), None)
        if cut is None or _is_off_record(stored[cut]):
            return None
        head = stored[:cut + 1]

        def origin(m):
            src = (m.get("meta") or {}).get("copied_from")
            if isinstance(src, dict) and src.get("mid"):
                return {"cid": src.get("cid"), "mid": src.get("mid")}
            return {"cid": cid, "mid": m.get("id")}

        try:
            from agent_friday.services import conversation_fts
            gone = conversation_fts.forgotten_ids_strict(
                {str(m.get("id")) for m in head if m.get("id")} | {str(origin(m)["mid"]) for m in head})
        except Exception as e:
            raise BranchError("the list of forgotten turns could not be read (%s), so nothing was copied"
                              % type(e).__name__) from e

        def forgotten(m):
            return str(m.get("id")) in gone or str(origin(m)["mid"]) in gone

        if forgotten(stored[cut]):
            return None
        copies = []
        for m in head:
            if _is_off_record(m) or forgotten(m):
                continue
            c = json.loads(json.dumps(m))
            c["id"] = secrets.token_hex(8)
            c["meta"] = dict(c.get("meta") or {}, copied_from=origin(m))
            copies.append(c)
        conv = _blank(new_id(), ("Branch of " + str(src.get("title") or "chat"))[:80])
        for k in ("seat", "project", "codebase", "outside_content"):
            if src.get(k) is not None:
                conv[k] = src[k]
        conv["branched_from"] = {"cid": cid, "mid": at_message_id}
        conv["totals"] = {"turns": sum(1 for c in copies if c.get("role") == "user"), "cost_usd": 0.0, "tokens": 0}
        _dir(conv["id"]).mkdir(parents=True, exist_ok=True)
        _atomic_write(_dir(conv["id"]) / "messages.jsonl",
                      "".join(json.dumps(c, ensure_ascii=False) + "\n" for c in copies))
        return save(conv)


def set_meta(cid: str, message_id: str, **fields) -> bool:
    """Merge `fields` into one message's meta, in place. True when it was found.

    A turn's user row is written when the turn is accepted and its status
    changes when the turn ends; this is that change. Off-record rows live in
    memory only and are updated there.
    """
    if not message_id:
        return False
    from agent_friday.services import off_record as _off
    with _LOCK:
        for m in _off.recalled(cid):
            if m.get("id") == message_id:
                m["meta"] = {**(m.get("meta") or {}), **fields}
                return True
        found = []

        def _merge(m):
            if m.get("id") == message_id:
                found.append(True)
                return {**m, "meta": {**(m.get("meta") or {}), **fields}}
            return m
        rewrite(cid, _merge)
        return bool(found)


def rewrite(cid: str, fn) -> int:
    """Apply `fn(message) -> message` to each stored message and rewrite the
    file once, atomically. Returns how many messages changed. For the few
    cases where history must be edited after the fact (a forgotten source)."""
    try:
        p = _dir(cid) / "messages.jsonl"
    except ValueError:
        return 0
    with _LOCK:
        if not p.exists():
            return 0
        lines, changed = [], 0
        with open(p, "r", encoding="utf-8") as fh:
            for line in fh:
                raw = line.rstrip("\n")
                if not raw.strip():
                    continue
                try:
                    msg = json.loads(raw)
                except Exception:
                    lines.append(raw)
                    continue
                before = json.dumps(msg, ensure_ascii=False, sort_keys=True)
                out = fn(msg) or msg
                if json.dumps(out, ensure_ascii=False, sort_keys=True) != before:
                    changed += 1
                lines.append(json.dumps(out, ensure_ascii=False))
        if changed:
            _atomic_write(p, "\n".join(lines) + "\n")
            _fts("resync", cid)
        return changed


def _copied_from(m: dict) -> dict:
    cf = (m.get("meta") or {}).get("copied_from") if isinstance(m, dict) else None
    return cf if isinstance(cf, dict) else {}


def copies_of(cid: str, mid: str) -> list[tuple[str, str]]:
    """Every copy of message `mid` of conversation `cid` in a branch, as (branch id, copy id). A copy keeps its
    original's {cid, mid} through a branch of a branch (branch()), so one look finds them all."""
    out = []
    for c in list_all(include_archived=True):
        bid = c.get("id")
        if not c.get("branched_from") or not bid or bid == cid:
            continue
        for m in _stored_messages(bid):
            cf = _copied_from(m)
            if cf.get("cid") == cid and cf.get("mid") == mid and m.get("id"):
                out.append((bid, str(m["id"])))
    return out


def branches_holding(cid: str) -> list[tuple[dict, int]]:
    """The branches that hold lines copied from conversation `cid`, with how many: (conversation record, count)."""
    out = []
    for c in list_all(include_archived=True):
        if not c.get("branched_from") or c.get("id") == cid:
            continue
        n = sum(1 for m in _stored_messages(c["id"]) if _copied_from(m).get("cid") == cid)
        if n:
            out.append((c, n))
    return out


def delete_lines(cid: str, match, on_match=None) -> int:
    """Remove every stored message `match(message)` accepts, atomically.
    `on_match` sees each removed message first. Returns how many went. The
    caller (services/conversation_fts.delete_message) removes them from every
    index too."""
    try:
        p = _dir(cid) / "messages.jsonl"
    except ValueError:
        return 0
    with _LOCK:
        if not p.exists():
            return 0
        keep, gone = [], 0
        with open(p, "r", encoding="utf-8") as fh:
            for line in fh:
                raw = line.rstrip("\n")
                if not raw.strip():
                    continue
                try:
                    msg = json.loads(raw)
                except Exception:
                    keep.append(raw)
                    continue
                if match(msg):
                    gone += 1
                    if on_match is not None:
                        on_match(msg)
                    continue
                keep.append(raw)
        if gone:
            _atomic_write(p, "".join(k + "\n" for k in keep))
        return gone


def _fts(op: str, cid: str, message: dict | None = None) -> None:
    """Keep the conversation search index in step; never fails the store."""
    try:
        from agent_friday.services import conversation_fts
        if op == "add":
            conversation_fts.add(cid, message or {})
        else:
            conversation_fts.resync(cid)
    except Exception:
        pass


def clear(cid: str, include_pinned: bool = False) -> int:
    """Scoped clear — the per-conversation replacement for /api/chat/clear.

    Pinned messages survive unless asked otherwise, matching the old semantics.
    Crucially this touches ONE conversation: the global clear is what made
    "+ New Chat" destroy the previous thread.
    """
    with _LOCK:
        conv = load(cid)
        if conv is None:
            return 0
        before = messages(cid)
        keep = [] if include_pinned else [
            m for m in before if m.get("pinned")]
        removed = len(before) - len(keep)
        body = "".join(json.dumps(m, ensure_ascii=False) + "\n" for m in keep)
        _atomic_write(_dir(cid) / "messages.jsonl", body)
        conv.setdefault("totals", {})["turns"] = sum(
            1 for m in keep if m.get("role") == "user")
        save(conv)
        _fts("resync", cid)
    kept_ids = {str(m.get("id")) for m in keep if m.get("id")}
    _forget_influence([str(m.get("id")) for m in before
                       if m.get("id") and str(m.get("id")) not in kept_ids],
                      session=cid if not keep else None)
    return max(0, removed)


def _forget_influence(ids, session=None) -> None:
    """A cleared message leaves no id in the record of which replies recalled
    what (services/memory_influence); a conversation cleared to nothing leaves
    no row of its own replies there either. Never fails the store."""
    try:
        from agent_friday.services import memory_influence
        if ids:
            memory_influence.forget_refs(ids)
        if session:
            memory_influence.forget_session(session)
    except Exception:
        pass


def delete(cid: str) -> dict:
    """Delete one conversation: its transcript, its record and the files kept
    beside it (its artifacts), and every one of its messages from every index
    through the paths a single message's delete takes
    (conversation_fts.drop_conversation: the search index, the vector memory,
    the chat mirror, the review buffers). The owner's own action; nothing
    here can be undone.

    Main is the conversation everything unaddressed reports into, so it is
    emptied rather than removed (its record stays, marked as already
    migrated, so the old chat_history.json is never imported into it again).

    Only the conversation's exact id is accepted: Windows folds case and
    trailing dots and spaces in a folder name, so "CONV-MAIN" or "conv-main."
    would open Main's folder; a record whose own id differs, or a folder that
    is Main's under another spelling, is refused.

    Retryable: the indexes go first (while every message id is still on
    disk), then the files, and the record (conversation.json) last, so a
    delete that stops part way (a file held open) leaves the conversation
    loadable and running it again finishes. Files that could not be deleted
    are counted in the result ({"ok": False, "leftovers": n}).
    Returns counts only: {"ok", "messages", "vector_rows", "files",
    "index_errors", "leftovers"}."""
    global _MAIN_DELETED_AT
    from agent_friday.services import off_record as _off
    cid = str(cid or "")
    with _LOCK:
        conv = load(cid)
        if conv is None or conv.get("id") != cid:
            return {"ok": False, "error": "no such conversation"}
        main = cid == MAIN_ID
        try:
            d = _dir(cid)
            same_as_main = os.path.normcase(str(d)) == os.path.normcase(str(_dir(MAIN_ID)))
        except ValueError:
            return {"ok": False, "error": "no such conversation"}
        if not main and (same_as_main or cid.rstrip(". ").lower() == MAIN_ID):
            return {"ok": False, "error": "no such conversation"}
        msgs = _stored_messages(cid)
        # Marked first: a reply that finishes from now on writes nothing back
        # and indexes nothing (append and model_router refuse it).
        _DELETED_MIDS.update(str(m["id"]) for m in msgs if isinstance(m, dict) and m.get("id"))
        if main:
            _MAIN_DELETED_AT = time.time()
        else:
            _DELETED.add(cid)
        # 1. Every index, while the message ids are still known.
        try:
            from agent_friday.services import conversation_fts
            out = conversation_fts.drop_conversation(cid, msgs, main=main)
        except Exception as e:
            print(f"  [conversations] indexes of {cid} not cleaned: {type(e).__name__}")
            out = {"vector_rows": 0, "errors": 1}
        # The record of which replies recalled what keeps no row of this
        # conversation's own replies (drop_conversation took its message ids).
        _forget_influence([], session=cid)
        try:
            _off.drop(cid)           # this session's off-record rows for it (memory only)
        except Exception:
            pass
        files = left = 0
        # 2. The files kept beside it (its artifacts).
        try:
            from agent_friday.services import artifacts as _art
            ad = contained(_art._root(), safe_name(cid, what="conversation id"))
            if ad.exists():
                n, bad = _clear_tree(ad)
                files += n
                left += bad
                if not bad and not _rmdir(ad):
                    left += 1
        except Exception as e:
            print(f"  [conversations] artifacts of {cid} not removed: {type(e).__name__}")
            left += 1
        # 3. The transcript and its folder, the record last.
        if main:
            try:
                _atomic_write(d / "messages.jsonl", "")
                conv.update({"title": "Main", "pinned": [], "_migrated_legacy": True,
                             "totals": {"turns": 0, "cost_usd": 0.0, "tokens": 0}})
                save(conv)
            except OSError as e:
                print(f"  [conversations] Main not emptied: {type(e).__name__}")
                left += 1
        else:
            record = d / "conversation.json"
            n, bad = _clear_tree(d, keep=record)
            files += n
            left += bad
            if not bad:
                if _unlink(record):
                    files += 1
                    if not _rmdir(d):
                        left += 1
                else:
                    left += 1
    res = {"ok": not left, "messages": len(msgs), "vector_rows": int(out.get("vector_rows") or 0),
           "files": files, "index_errors": int(out.get("errors") or 0), "leftovers": left}
    if left:
        res["error"] = "%d of its files could not be deleted; running it again retries" % left
    return res


def _unlink(p: Path) -> bool:
    """Delete one file, retrying a moment for a file briefly held open (and
    clearing a read-only bit). True when it is gone."""
    import stat
    for attempt in range(3):
        try:
            p.unlink()
            return True
        except FileNotFoundError:
            return True
        except OSError:
            try:
                os.chmod(p, stat.S_IWRITE | stat.S_IREAD)
            except OSError:
                pass
            time.sleep(0.05 * (attempt + 1))
    return not p.exists()


def _rmdir(p: Path) -> bool:
    try:
        p.rmdir()
        return True
    except FileNotFoundError:
        return True
    except OSError:
        return False


def _clear_tree(root: Path, keep: Path | None = None) -> tuple[int, int]:
    """Delete every file under `root` (not `keep`) and the emptied folders
    below it. A link or junction is removed itself, never followed (as
    shutil.rmtree does not follow one). Returns (files deleted, files left)."""
    removed = left = 0
    try:
        entries = list(os.scandir(root))
    except FileNotFoundError:
        return 0, 0
    except OSError:
        return 0, 1
    for e in entries:
        p = Path(e.path)
        if keep is not None and p == keep:
            continue
        junction = getattr(os.path, "isjunction", lambda _p: False)(e.path)
        if e.is_symlink() or junction:
            try:
                (os.rmdir if junction or e.is_dir() else os.unlink)(e.path)
                removed += 1
            except OSError:
                left += 1
        elif e.is_dir(follow_symlinks=False):
            n, bad = _clear_tree(p)
            removed += n
            left += bad
            if not bad and not _rmdir(p):
                left += 1
        elif _unlink(p):
            removed += 1
        else:
            left += 1
    return removed, left


def _reset_for_tests() -> None:
    global _MAIN_DELETED_AT
    with _LOCK:
        _DELETED.clear()
        _DELETED_MIDS.clear()
        _MAIN_DELETED_AT = 0.0


def prune(cid: str, keep: int = _PRUNE_KEEP) -> int:
    """Cap a single conversation's transcript. Pins are never pruned."""
    with _LOCK:
        msgs = messages(cid)
        if len(msgs) <= keep:
            return 0
        pinned = [m for m in msgs if m.get("pinned")]
        tail = [m for m in msgs[-keep:] if not m.get("pinned")]
        kept = pinned + tail
        body = "".join(json.dumps(m, ensure_ascii=False) + "\n" for m in kept)
        _atomic_write(_dir(cid) / "messages.jsonl", body)
        _fts("resync", cid)
        return len(msgs) - len(kept)


def add_cost(cid: str, cost_usd: float = 0.0, tokens: int = 0) -> None:
    """Per-conversation spend, so several cloud chats do not blur together."""
    with _LOCK:
        conv = load(cid)
        if conv is None:
            return
        t = conv.setdefault("totals", {})
        t["cost_usd"] = round((t.get("cost_usd") or 0.0) + (cost_usd or 0.0), 6)
        t["tokens"] = (t.get("tokens") or 0) + (tokens or 0)
        save(conv)


# ── Migration ───────────────────────────────────────────────────────────────

def _migrate_legacy_history(conv: dict) -> int:
    """Import the single global chat_history.json into the main conversation.

    One-shot and non-destructive: the old file is left where it is. If this is
    ever run twice the guard below keeps it from duplicating the transcript.
    """
    if conv.get("_migrated_legacy"):
        return 0
    legacy = Path(FRIDAY_DIR) / "chat_history.json"
    if not legacy.exists():
        conv["_migrated_legacy"] = True
        save(conv)
        return 0
    try:
        rows = json.loads(legacy.read_text(encoding="utf-8"))
    except Exception as e:
        # Do NOT mark this migrated. A one-shot import that marks itself done
        # after failing silently eats the transcript: the new conversation
        # comes up holding a fraction of what chat_history.json still holds,
        # and the flag means it will never look again. An import that did not
        # import has not run.
        print(f"  [conversations] legacy history unreadable, NOT marking "
              f"migrated: {e}")
        return 0
    n = 0
    if isinstance(rows, list):
        with open(_dir(conv["id"]) / "messages.jsonl", "a", encoding="utf-8") as fh:
            for r in rows:
                if not isinstance(r, dict):
                    continue
                fh.write(json.dumps({
                    "id": r.get("id") or secrets.token_hex(8),
                    "role": r.get("role") or "user",
                    "ts": r.get("ts") or time.time(),
                    "text": r.get("text") or "",
                    "pinned": bool(r.get("pinned")),
                    "meta": {"kind": "turn", "migrated": True,
                             "sources": r.get("sources") or []},
                }, ensure_ascii=False) + "\n")
                n += 1
    if isinstance(rows, list) and rows and n == 0:
        # Rows were there and none came across — a shape this build does not
        # understand. Leaving the flag off means a later build can still
        # rescue it; the user's words are not something to give up on quietly.
        print(f"  [conversations] {len(rows)} legacy message(s) present but "
              f"none could be imported - leaving them for a later attempt")
        return 0
    conv["_migrated_legacy"] = True
    conv.setdefault("totals", {})["turns"] = sum(
        1 for m in messages(conv["id"]) if m.get("role") == "user")
    save(conv)
    if n:
        print(f"  [conversations] migrated {n} message(s) into {conv['id']}")
    return n


def resolve(cid: str | None) -> str:
    """Any caller without a conversation_id addresses Main.

    Voice, channels and the scheduler predate conversations and must keep
    working unchanged; giving them a real destination is what stops their
    output from having nowhere to go.
    """
    if cid and load(cid) is not None:
        return cid
    ensure_main()
    return MAIN_ID
