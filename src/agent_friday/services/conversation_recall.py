"""Search past conversations (voice and chat) and remember recent voice calls.

Every conversation's turns live in the conversation store
(services/conversations). `search` finds turns matching a query, newest first,
with dates, never returning off-record turns. `recent_voice_pin` is the
compact "what we talked about last time" block a new Gemini Live call starts
with; it is built only from turns that were already spoken to google-gemini
(services/conversation_provenance), so pinning them exposes nothing new.

What a cloud call may hear directly is decided by provenance: turns already
sent to that provider are returned as they are (through the normal egress
gate); every other match reaches the cloud only through the local model and
the payload card (services/local_context).
"""
from __future__ import annotations

import re
import time
from datetime import datetime

from agent_friday.services import conversation_provenance as prov

_STOP = {"the", "and", "for", "with", "that", "this", "what", "when", "where", "who",
         "did", "was", "were", "you", "your", "our", "about", "have", "has", "had",
         "from", "they", "them", "then", "there", "their", "said", "tell", "talk",
         "talked", "last", "time", "remember", "earlier", "before", "any", "some"}


def _terms(query: str) -> list:
    return [w for w in re.findall(r"[a-z0-9']+", str(query or "").lower())
            if len(w) >= 3 and w not in _STOP]


def _day(value) -> float | None:
    if not value:
        return None
    try:
        return datetime.strptime(str(value)[:10], "%Y-%m-%d").timestamp()
    except ValueError:
        return None


def _iter_messages():
    from agent_friday.services import conversations as cv
    for conv in cv.list_all(include_archived=True):
        cid = conv.get("id") or conv.get("conversation_id")
        if not cid:
            continue
        try:
            msgs = cv.messages(cid)
        except Exception:
            continue
        for m in msgs:
            yield conv, cid, m


def search(query: str, since=None, until=None, limit: int = 8, windows=None,
           provider: str | None = None) -> list:
    """Matching turns, best first, from the full-text index
    (services/conversation_fts: keys withheld, off-record turns never there).
    It replaced a linear substring scan over every transcript.

    Near-duplicate turns are collapsed to one per group, from a slightly
    larger fetch, so repeats do not crowd out distinct matches (NS-14.6-2,
    services/recall_dedupe): the newest, except that with `provider` (a cloud
    caller about to `split_by_provenance`) a turn that provider already
    received wins its group first. So a repeat that provider already saw is
    shown directly and its unsent twin is dropped here, never formatted, sent
    or counted on either side of the split."""
    if not _terms(query):
        return []
    from agent_friday.services import conversation_fts
    from agent_friday.services import recall_dedupe
    limit = max(1, int(limit))
    hits = conversation_fts.search(query, since=since, until=until,
                                   limit=recall_dedupe.overfetch(limit))
    prefer = None
    if provider:
        prefer = lambda h: provider in (h.get("sent_to") or [])   # noqa: E731
    # Compares the index's snippets, not full messages (accepted: the exact-sequence rule keeps false merges rare).
    return recall_dedupe.select(hits, limit, prefer=prefer, path="conversation_search")


def split_by_provenance(hits: list, provider: str = prov.GEMINI):
    """(direct, via_card): what this provider already received, and the rest."""
    direct = [h for h in hits if provider in (h.get("sent_to") or [])]
    rest = [h for h in hits if provider not in (h.get("sent_to") or [])]
    return direct, rest


def _speaker(h: dict) -> str:
    if h.get("role") == "user":
        return "the user"
    # Another assistant's words brought in from an export are never labelled as Friday's.
    return "that assistant" if str(h.get("via") or "").startswith("imported ") else "Friday"


def format_hits(hits: list) -> str:
    return "\n".join(f"- {h['date']} ({h['via']}, {_speaker(h)}): {h['text']}" for h in hits)


def recent_voice_pin(max_sessions: int = 3, max_chars: int = 900, windows=None) -> str:
    """What recent voice calls were about, from turns already spoken to Gemini.
    A turn forget-person took out (conversation_fts.forgotten_ids) is left
    out of the pin entirely: its text never reaches the call again."""
    if windows is None:
        windows = prov.gemini_windows()
    picked = []
    for conv, cid, m in _iter_messages():
        meta = m.get("meta") or {}
        if meta.get("via") != "voice" or prov.is_off_record(m):
            continue
        if prov.GEMINI not in prov.sent_to(m, windows):
            continue
        picked.append((conv, cid, m))
    try:
        from agent_friday.services import conversation_fts as _fts
        gone = _fts.forgotten_messages([m for _c, _i, m in picked])   # a branch copy too (copied_from)
    except Exception:
        gone = set()                     # fail open, as the chat's replay does
    sessions = {}
    for conv, cid, m in picked:
        if gone and str(m.get("id")) in gone:
            continue
        ts = float(m.get("ts") or 0)
        key = (cid, time.strftime("%Y-%m-%d", time.localtime(ts)))
        s = sessions.setdefault(key, {"ts": ts, "title": conv.get("title") or "", "lines": []})
        s["ts"] = max(s["ts"], ts)
        if m.get("role") == "user" and len(s["lines"]) < 3:
            s["lines"].append(str(m.get("text") or "").strip()[:140])
    if not sessions:
        return ""
    recent = sorted(sessions.values(), key=lambda s: -s["ts"])[:max_sessions]
    out = []
    for s in recent:
        when = datetime.fromtimestamp(s["ts"]).strftime("%a %b %d, %I:%M %p")
        said = " / ".join(x for x in s["lines"] if x)
        out.append(f"- {when}: the user said: {said}" if said else f"- {when}")
    # Labelled as recalled, not new input (services/memory_fence); cut before
    # fencing so the closing tag is never lost to the length cap.
    from agent_friday.services import memory_fence as _mf
    return ("=== RECENT VOICE CONVERSATIONS (from earlier calls with you; "
            "search_past_conversations for more) ===\n"
            + _mf.fence("recent_voice_calls", "\n".join(out)[:max_chars]) + "\n")
