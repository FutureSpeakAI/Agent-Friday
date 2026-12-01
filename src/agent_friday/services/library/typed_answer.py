"""Typed Library answers: answered or refused, each claim with the passages it cites, and quotes checked.

Build plan F2 (ftv/program/reference/awesome_llm_apps_gap_audit_2026-11-29_BUILD_PLAN.md). The pattern is a typed
answer with citations or a refusal (credited in CREDITS.md). It runs on the Library's own answer writer
(services/library/answer.py) and is switched by the same check as F1, ``evidence.sufficient`` ("Search the Library
again when the passages don't answer", services/head_switch), whose act action is exactly an
"I could not find that" line.

  off / watching (shipped)  the answer is written and returned exactly as before; watching queues a reading.
  on                        BEFORE any model is asked, the passages are graded; when the grade is
                            ``search_more`` the answer is a plain refusal and no model is called. After the
                            model writes, the answer is typed (``build``): every sentence that cites a label is a
                            claim with its passages, and every quoted span must appear word for word in a passage
                            that sentence cites. A quote that does not is never silently passed: the answer gets
                            one added line saying how many sentences to check. Nothing the model wrote is removed.

Quotes are compared after the same folding on both sides: Unicode NFKC, case, curly quotes and dashes, and runs
of white space. An ellipsis inside a quote splits it into pieces that must all appear, in order.
"""
from __future__ import annotations

import re
import unicodedata
from typing import List, Optional

REFUSAL_TEXT = ("I couldn't find that in your Library: the passages I found don't answer it. "
                "Try naming the document or asking a narrower question.")
CHECK_NOTE = ("(Check before relying on this: the quoted words in %d sentence%s are not in the passage %s cites.)")

_LABEL = re.compile(r"\[(\d+\.\d+)\]")
_QUOTE = re.compile(r"[\"“”]([^\"“”]{3,400})[\"“”]")
_SENT = re.compile(r"(?<=[.!?])\s+(?=[A-Z0-9\"“(])")
_ELLIPSIS = re.compile(r"\s*(?:\.\.\.|…)\s*")
_FOLD = str.maketrans({"‘": "'", "’": "'", "“": '"', "”": '"', "–": "-", "—": "-",
                       " ": " "})


def mode() -> str:
    from agent_friday.services import retrieval_correct
    return retrieval_correct.mode()


def fold(text: str) -> str:
    t = unicodedata.normalize("NFKC", str(text or "")).translate(_FOLD).casefold()
    return " ".join(t.split())


def quote_found(quote: str, passages: List[str]) -> bool:
    """True when every piece of the quote (split at an ellipsis) appears, in order, in one of the passages."""
    pieces = [fold(p) for p in _ELLIPSIS.split(str(quote or "")) if fold(p)]
    if not pieces:
        return True
    for raw in passages:
        hay, at = fold(raw), 0
        for p in pieces:
            i = hay.find(p, at)
            if i < 0:
                break
            at = i + len(p)
        else:
            return True
    return False


def sentences(text: str) -> List[str]:
    return [s.strip() for s in _SENT.split(str(text or "").strip()) if s.strip()]


def _texts(evidence) -> List[str]:
    return [str(e.get("text") or "") for e in evidence if str(e.get("text") or "").strip()]


def refusal(question: str, evidence: list) -> Optional[str]:
    """Why the Library cannot answer this, decided without any model; None when it may try.
    The grade is evidence.sufficient's, with the thresholds of its versioned head file."""
    if not evidence:
        return "no passage matched"
    from agent_friday.services import evidence_heads as eh
    try:
        got = eh.score_holds(question, _texts(evidence))
    except Exception:  # noqa: BLE001
        got = None
    if got:
        best = max(got)
        return "the best passage scored %.2f, below what answers a question" % best \
            if eh.sufficiency(best) == "search_more" else None
    # No reading: fall back to the search's own confidence words.
    if all(e.get("sure") == "a guess" for e in evidence):
        return "every passage was only a guess"
    return None


def refused(reason: str) -> dict:
    return {"answered": False, "claims": [], "uncited": 0, "quote_mismatches": 0, "refusal_reason": reason}


def build(text: str, evidence: list) -> dict:
    """The typed answer for a written reply whose citations are still labels like [1.2]."""
    by_label = {str(e.get("label")): e for e in evidence if e.get("label")}
    claims, uncited, mismatched = [], 0, 0
    for s in sentences(text):
        labels = _LABEL.findall(s)
        if not labels:
            uncited += 1
            continue
        known = [l for l in labels if l in by_label]
        cited = [str(by_label[l].get("text") or "") for l in known]
        # A quoted single word ("the "notice" clause") is a name or a scare quote, not a quotation: checked are
        # spans of two words or more.
        quotes = [{"quote": q, "found": quote_found(q, cited)} for q in _QUOTE.findall(s) if len(q.split()) >= 2]
        if any(not q["found"] for q in quotes):      # an invented label is cite.finish's to mark
            mismatched += 1
        claims.append({"text": " ".join(_LABEL.sub("", s).split()), "labels": labels,
                       "refs": [by_label[l].get("ref") for l in known],
                       "unknown_labels": [l for l in labels if l not in by_label], "quotes": quotes})
    return {"answered": bool(claims), "claims": claims, "uncited": uncited, "quote_mismatches": mismatched,
            "refusal_reason": None if claims else "the written answer cites no passage"}


def check_note(typed: dict) -> Optional[str]:
    n = int((typed or {}).get("quote_mismatches") or 0)
    if n <= 0:
        return None
    return CHECK_NOTE % (n, "" if n == 1 else "s", "it" if n == 1 else "each")
