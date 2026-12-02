"""A knowledge question answered in one model round.

A knowledge-graph question otherwise takes two or three cloud rounds (look up, read, answer), each
re-sending the whole prompt and waiting on its tools. When the owner's question names a page's
title outright ("what is the core philosophy of the FutureSpeak aesthetic?" names the page titled
"FutureSpeak Aesthetic"), the page is read BEFORE the first round and handed to the model with the
question, so it can answer at once and calls a tool only for what the page does not cover.

What it may do, and nothing else:
  * only on an interactive chat turn of the cloud tool loop (never a background job, never a
    resumed turn), only for a short question;
  * read at most MAX_PAGES pages, within BUDGET_S, through the caller's `read` function, which
    runs the SAME gates a model's own read_wiki call passes (the agent loop's vault check and
    _execute_tool's chain) and returns None for anything refused or not found;
  * add the pages to the question as data (the caller's untrusted-input envelope), never as
    instructions. Nothing is read that the model could not have read with one read_wiki call.

Held by tests/unit/test_cloud_loop_kg_latency.py (the turn, the limits, the vault refusal, the
envelope) and tests/unit/test_quarantine_gate.py (outside text never picks pages).
"""
from __future__ import annotations

import inspect
import logging
import re
import time
from collections import Counter
from typing import Callable, List, Optional, Tuple

from agent_friday.services import wiki_index_search as _wis
from agent_friday.services.turn_context import without_turn_context

_log = logging.getLogger("friday.kg_fastpath")

ENABLED = True
MAX_PAGES = 2
MAX_CHARS_PER_PAGE = 6000
BUDGET_S = 1.5
MAX_QUESTION_CHARS = 400

_ASKS = re.compile(r"^\s*(what|who|whom|whose|where|when|which|why|how|tell me|explain|describe|summari[sz]e|"
                   r"remind me|do you know|did i|have i|is there|are there|give me)\b", re.I)

HEAD = ("Before this turn, Friday read the page(s) of the owner's wiki that the knowledge graph links to this "
        "question, each exactly as read_wiki returns it. If they answer the question, answer from them "
        "directly and say which page; call a tool only for what they do not cover.")


def why_not_eligible(text: str, session_ctx: Optional[dict]) -> Optional[str]:
    """None when this turn may read pages before round 1, else why not: "not_chat" (a background job,
    or not a person's chat turn), "untrusted" (outside text rides with it), "too_long", "not_a_question"."""
    ctx = session_ctx or {}
    # Only a person's chat turn: the chat routes mark theirs (routes/chat.py, "interactive_chat").
    if not ENABLED or ctx.get("is_background_task") or not ctx.get("interactive_chat"):
        return "not_chat"
    # A turn carrying text from outside (an app on the phone, routes/chat.py "untrusted_turn") never
    # chooses pages to read before the model is asked: only the owner's own words do.
    if ctx.get("untrusted_turn"):
        return "untrusted"
    t = str(text or "").strip()
    if len(t) > MAX_QUESTION_CHARS:
        return "too_long"
    if not t or not (t.endswith("?") or _ASKS.match(t)):
        return "not_a_question"
    return None


def eligible(text: str, session_ctx: Optional[dict]) -> bool:
    return why_not_eligible(text, session_ctx) is None


def last_user_text(convo) -> str:
    """The owner's own words in the newest user turn, without the per-turn context the chat route
    puts ahead of them (services/turn_context), so a real turn is judged and searched as asked."""
    if not convo or not isinstance(convo[-1], dict) or convo[-1].get("role") != "user":
        return ""
    c = convo[-1].get("content")
    if isinstance(c, str):
        return without_turn_context(c)
    if isinstance(c, list):
        parts = (without_turn_context(str(b.get("text") or ""))
                 for b in c if isinstance(b, dict) and b.get("type") == "text")
        return " ".join(p for p in parts if p)
    return ""


def _takes_why(read) -> bool:
    try:
        return len(inspect.signature(read).parameters) >= 2
    except (TypeError, ValueError):
        return False


def prefetch(text: str, read: Callable[..., Optional[str]], why: Optional[list] = None) -> List[Tuple[str, str]]:
    """[(page, content as the gates returned it)] for the pages the question names. Never raises.

    `why`, when given, collects a reason code for every way this ends with no page: "no_title",
    "budget", "error", and per page whatever `read(rel, why)` records ("refused", "own_words",
    "not_found", ...) or "empty". A `read(rel)` of one argument records nothing itself."""
    why = why if why is not None else []
    out: List[Tuple[str, str]] = []
    deadline = time.monotonic() + BUDGET_S
    two = _takes_why(read)
    try:
        pages = _wis.strong_pages(text, MAX_PAGES)
        if not pages:
            why.append("no_title")
        for rel in pages:
            if time.monotonic() >= deadline:
                why.append("budget")
                break
            before = len(why)
            try:
                got = read(rel, why) if two else read(rel)
            except Exception:
                got = None
                why.append("error")
            if got:
                # `read` cut the page to MAX_CHARS_PER_PAGE BEFORE its envelope: never cut here,
                # or the envelope's close marker is lost (untrusted_input).
                out.append((rel, str(got)))
            elif len(why) == before:
                why.append("empty")
    except Exception:
        why.append("error")
        return out
    return out


def log_outcome(pages, why) -> None:
    """One INFO line: how many pages were read, or why none were (codes and counts only: never the
    question, never a page). Held by tests/unit/test_kg_fastpath_says_why.py."""
    if pages:
        _log.info("kg fast path: %d page(s) read before round 1", len(pages))
        return
    counts = Counter(why or ["empty"])
    _log.info("kg fast path read nothing: %s", " ".join("%s=%d" % (k, counts[k]) for k in sorted(counts)))


def with_pages(convo: list, pages: List[Tuple[str, str]]) -> list:
    """The conversation with the pages added to its last (user) message, as text blocks after it."""
    if not pages:
        return convo
    last = dict(convo[-1])
    c = last.get("content")
    blocks = [{"type": "text", "text": c}] if isinstance(c, str) else list(c or [])
    blocks.append({"type": "text", "text": HEAD + "\n\n" + "\n\n".join(
        "Page: %s\n%s" % (rel, content) for rel, content in pages)})
    last["content"] = blocks
    return list(convo[:-1]) + [last]
