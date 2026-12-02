"""The fast path judges the owner's own words, not the per-turn context riding with them.

Found 12-01 reading routes/chat.py against the live b136 measurement: the chat route puts the per-turn
context (clock, memories, wiki matches, continuity, pinned situation) into the newest user turn on every
seat, ahead of the owner's words (turn_context_block: one string on a local seat, its own text block on a
cloud seat). kg_fastpath.last_user_text joined everything, so on a real turn the "question" was the whole
context plus the question: over MAX_QUESTION_CHARS, and the fast path stopped at "too_long" before any
title was looked up. The unit harness sends the bare question, so it never saw this.

Held here: the context block is left out of the text the fast path judges and searches, in both shapes,
and the route's own block is the one left out (the markers cannot drift apart). Synthetic data only.
"""
from __future__ import annotations

import logging

from agent_friday.services import kg_fastpath as kf
from agent_friday.routes.chat import turn_context_block
from tests.unit import test_cloud_loop_kg_latency as loop

QUESTION_TEXT = "What is the core philosophy of the Northwind aesthetic?"
# Long enough on its own to be "too_long", and naming a different page's words.
CONTEXT = turn_context_block("Current time: 18:02.\n\n" + "Memory: the owner likes the Harbor Lights page. " * 40)


def test_the_route_context_is_left_out_when_it_rides_in_the_same_string():
    convo = [{"role": "user", "content": CONTEXT + QUESTION_TEXT}]
    assert kf.last_user_text(convo) == QUESTION_TEXT


def test_the_route_context_is_left_out_when_it_is_its_own_block():
    convo = [{"role": "user", "content": [{"type": "text", "text": CONTEXT},
                                          {"type": "text", "text": QUESTION_TEXT}]}]
    assert kf.last_user_text(convo) == QUESTION_TEXT


def test_a_turn_with_context_is_still_a_short_question():
    convo = [{"role": "user", "content": CONTEXT + QUESTION_TEXT}]
    assert kf.why_not_eligible(kf.last_user_text(convo), {"interactive_chat": True}) is None


def test_the_owners_own_words_are_kept_whole():
    assert kf.last_user_text([{"role": "user", "content": QUESTION_TEXT}]) == QUESTION_TEXT
    # A mark the owner typed in the middle of their own words is theirs, not Friday's context.
    typed = "why does it say [END OF CONTEXT] here?"
    assert kf.last_user_text([{"role": "user", "content": typed}]) == typed


def test_an_unclosed_context_is_not_trusted_as_the_owners_words():
    # A context block cut short leaves nothing that is surely the owner's: judge it all, as before.
    cut = CONTEXT.split("[END OF CONTEXT]")[0]
    assert kf.last_user_text([{"role": "user", "content": cut + QUESTION_TEXT}]) == cut + QUESTION_TEXT


# ── through the real cloud loop, with the context as routes/chat.py adds it on a cloud seat ──

named_page = loop.named_page   # the harness's fixture: one page titled "Northwind Aesthetic"


def test_a_real_turn_with_its_context_reads_the_named_page(monkeypatch, named_page, caplog):
    msgs = [{"role": "user", "content": [{"type": "text", "text": CONTEXT},
                                         {"type": "text", "text": QUESTION_TEXT}]}]
    c = loop._client_for(loop._answers_if_it_has_the_page)
    with caplog.at_level(logging.INFO):
        loop._drive(monkeypatch, None, loop._reads, messages=msgs, client=c, session_ctx=dict(loop.CHAT))
    assert [r.getMessage() for r in caplog.records if "kg fast path" in r.getMessage()][:1] == [
        "kg fast path: 1 page(s) read before round 1"]
