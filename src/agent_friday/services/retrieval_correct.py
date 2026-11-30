"""Corrective Library search: when the evidence check says the passages do not answer, look once more.

Build plan F1 (ftv/program/reference/awesome_llm_apps_gap_audit_2026-11-29_BUILD_PLAN.md). The pattern is
corrective retrieval (credited in CREDITS.md); the grade is Friday's own ``evidence.sufficient`` head
(services/evidence_heads, DM4), read from the versioned head file. No generative model grades or rewrites.

What it does, by the head's mode (decision_heads; Stephen moves it, never Friday):

  off     nothing: no reading, no change.
  shadow  (shipped) nothing changes: the result is returned as it came, byte for byte. A reading of the
          passages is queued on the evidence worker with surface "library", so the report card can show how
          often a second look would have happened.
  act     the passages are graded on this turn. On ``search_more``:
            1. the question is rewritten ONCE, by rule: its search keywords only (the Library's own
               ``keywords``), which drops the question's framing;
            2. the Library is searched again with that;
            3. passages the second search found that the first did not are ADDED after the first ones (at
               most ``EXTRA_MAX``), relabelled so no label repeats. Nothing the first search found is removed
               or reordered (DM4: act may only add a retrieval step or an "I could not find that" line);
            4. if the best passage of the two searches together is still graded ``search_more``, the caller
               says plainly that it did not find it.
          Never a second rewrite, never a web search, never a loop.

The question is used only on this turn; nothing here writes it anywhere.
"""
from __future__ import annotations

import logging
import threading
from typing import Callable, Dict, List, Optional

_log = logging.getLogger("friday.retrieval_correct")

#: At most this many passages, and this many characters of them, a second search may add.
EXTRA_MAX = 4
EXTRA_CHARS = 4000
SURFACE = "library"

_lock = threading.Lock()
_counters = {"graded": 0, "search_more": 0, "rewrote": 0, "added": 0, "still_weak": 0, "degraded": 0}


def stats() -> dict:
    with _lock:
        return dict(_counters)


def _count(key: str, n: int = 1) -> None:
    with _lock:
        _counters[key] = _counters.get(key, 0) + n


def _heads():
    from agent_friday.services import evidence_heads
    return evidence_heads


def mode() -> str:
    try:
        return _heads().mode(_heads().SUFFICIENT)
    except Exception:  # noqa: BLE001 - a missing head is off
        return "off"


def _off_record() -> bool:
    try:
        return bool(_heads()._off_record())
    except Exception:  # noqa: BLE001
        return False


def rewrite(question: str) -> Optional[str]:
    """The one rewrite: the question's search keywords, or None when that says nothing new."""
    from agent_friday.services.library.search import keywords
    q = " ".join(str(question or "").split())
    words = keywords(q)
    if not words:
        return None
    out = " ".join(words)
    return None if out.lower() == q.lower() else out


def _texts(ev: List[dict]) -> List[str]:
    return [str(e.get("text") or "") for e in ev if str(e.get("text") or "").strip()]


def _best(question: str, ev: List[dict]) -> Optional[float]:
    got = _heads().score_holds(question, _texts(ev))
    return max(got) if got else None


def _key(e: dict):
    return (e.get("doc_id"), e.get("block_id"), e.get("passage_id"))


def _added(first: List[dict], second: List[dict]) -> List[dict]:
    """The second search's new passages, relabelled to follow the first search's labels."""
    seen = {_key(e) for e in first}
    seen_text = {str(e.get("text") or "") for e in first}
    doc_n: Dict[object, int] = {}
    per_doc: Dict[object, int] = {}
    for e in first:
        head, _, tail = str(e.get("label") or "").partition(".")
        if head.isdigit():
            doc_n.setdefault(e.get("doc_id"), int(head))
            if tail.isdigit():
                per_doc[e.get("doc_id")] = max(per_doc.get(e.get("doc_id"), 0), int(tail))
    next_doc = max(doc_n.values(), default=0)
    out, chars = [], 0
    for e in second:
        if len(out) >= EXTRA_MAX:
            break
        if out and chars + len(str(e.get("text") or "")) > EXTRA_CHARS:
            continue
        if _key(e) in seen or str(e.get("text") or "") in seen_text:
            continue
        d = e.get("doc_id")
        if d not in doc_n:
            next_doc += 1
            doc_n[d] = next_doc
        per_doc[d] = per_doc.get(d, 0) + 1
        out.append(dict(e, label="%d.%d" % (doc_n[d], per_doc[d])))
        chars += len(str(e.get("text") or ""))
        seen.add(_key(e))
    return out


def correct(question: str, res: dict, search_again: Callable[[str], dict]) -> dict:
    """The Library result to use. Off and shadow return ``res`` itself, unchanged. In act mode it may return a
    copy with passages ADDED and a ``correction`` record; it never removes or reorders what ``res`` holds."""
    m = mode()
    if m == "off" or _off_record() or not isinstance(res, dict) or res.get("error") or res.get("stats"):
        return res
    ev = list(res.get("evidence") or [])
    if not ev:
        return res                                   # nothing found: the not-found note already says so
    if m != "act":
        try:
            _heads().shadow_memory(question, _texts(ev), surface=SURFACE)
        except Exception as e:  # noqa: BLE001 - a reading never touches the answer
            _log.debug("library evidence shadow reading skipped: %s", e)
        return res
    hd = _heads()
    try:
        best = _best(question, ev)
    except Exception as e:  # noqa: BLE001
        _log.debug("evidence grade failed: %s", e)
        best = None
    if best is None:
        _count("degraded")
        return res                                   # no reading: the result stands as it came
    _count("graded")
    grade = hd.sufficiency(best)
    if grade != "search_more":
        return res
    _count("search_more")
    corr = {"grade": grade, "best": round(best, 4), "rewrote": False, "searched_again_for": None,
            "added": 0, "still_weak": True}
    q2 = rewrite(question)
    extra: List[dict] = []
    if q2:
        corr["rewrote"], corr["searched_again_for"] = True, q2
        _count("rewrote")
        try:
            res2 = search_again(q2) or {}
        except Exception as e:  # noqa: BLE001 - a failed second look leaves the first result
            _log.debug("second Library search failed: %s", e)
            res2 = {}
        ev2 = [] if res2.get("error") else list(res2.get("evidence") or [])
        extra = _added(ev, ev2)
        if extra:
            try:
                b2 = _best(question, extra)
            except Exception:  # noqa: BLE001
                b2 = None
            if b2 is not None and b2 > best:
                best = b2
    corr["added"] = len(extra)
    corr["still_weak"] = hd.sufficiency(best) == "search_more"
    _count("added", len(extra))
    if corr["still_weak"]:
        _count("still_weak")
    out = dict(res)
    out["evidence"] = ev + extra
    out["correction"] = corr
    return out
