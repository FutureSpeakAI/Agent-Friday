"""When the knowledge-graph fast path reads nothing, the log says why.

Measured on live b136 (11-30): a question naming a real page title answered in two cloud rounds with no
page read before round 1, and nothing in friday.log said why. The vault log showed the page read was
never even attempted. Held here: every way the fast path can end with no page is named once, at INFO,
by a short reason code (never the question, never a page name):

  not_chat, untrusted, too_long, not_a_question   the turn was not eligible
  no_title                                       no entity title is named by the question
  budget                                         the time budget ran out before a page was read
  refused, own_words, not_found, empty, error    each page read that returned nothing, and why
  error                                          anything that failed around them

Synthetic data only.
"""
from __future__ import annotations

import logging

import pytest

from agent_friday.services import kg_fastpath as kf

CHAT = {"interactive_chat": True}


@pytest.mark.parametrize("text, ctx, code", [
    ("what is the plan?", {}, "not_chat"),
    ("what is the plan?", {"interactive_chat": True, "is_background_task": True}, "not_chat"),
    ("what is the plan?", {"interactive_chat": True, "untrusted_turn": True}, "untrusted"),
    ("what " + "x" * 500 + "?", CHAT, "too_long"),
    ("the plan", CHAT, "not_a_question"),
    ("", CHAT, "not_a_question"),
])
def test_each_reason_a_turn_is_not_eligible_has_a_name(text, ctx, code):
    assert kf.why_not_eligible(text, ctx) == code
    assert kf.eligible(text, ctx) is False


def test_an_eligible_turn_has_no_reason():
    assert kf.why_not_eligible("what is the plan?", CHAT) is None
    assert kf.eligible("what is the plan?", CHAT) is True


def test_no_title_named_is_its_own_reason(monkeypatch):
    monkeypatch.setattr(kf._wis, "strong_pages", lambda text, limit: [])
    why = []
    assert kf.prefetch("what is the plan?", lambda rel: "page", why=why) == []
    assert why == ["no_title"]


def test_each_page_read_that_gives_nothing_says_why(monkeypatch):
    monkeypatch.setattr(kf._wis, "strong_pages", lambda text, limit: ["a.md", "b.md"])

    def read(rel, why):
        why.append("refused" if rel == "a.md" else "not_found")
        return None
    why = []
    assert kf.prefetch("what is the plan?", read, why=why) == []
    assert why == ["refused", "not_found"]


def test_a_read_that_raises_is_an_error(monkeypatch):
    monkeypatch.setattr(kf._wis, "strong_pages", lambda text, limit: ["a.md"])

    def read(rel, why):
        raise RuntimeError("boom")
    why = []
    assert kf.prefetch("what is the plan?", read, why=why) == []
    assert why == ["error"]


def test_a_page_read_is_not_a_reason(monkeypatch):
    monkeypatch.setattr(kf._wis, "strong_pages", lambda text, limit: ["a.md"])
    why = []
    assert kf.prefetch("what is the plan?", lambda rel, why: "the page", why=why) == [("a.md", "the page")]
    assert why == []


def test_the_budget_running_out_is_named(monkeypatch):
    monkeypatch.setattr(kf._wis, "strong_pages", lambda text, limit: ["a.md"])
    monkeypatch.setattr(kf, "BUDGET_S", -1.0)
    why = []
    assert kf.prefetch("what is the plan?", lambda rel, why: "page", why=why) == []
    assert why == ["budget"]


def test_the_log_line_names_codes_and_counts_only(caplog):
    with caplog.at_level(logging.INFO, logger="friday.kg_fastpath"):
        kf.log_outcome([], ["refused", "refused", "not_found"])
    (rec,) = [r for r in caplog.records if r.name == "friday.kg_fastpath"]
    assert rec.levelno == logging.INFO
    assert rec.getMessage() == "kg fast path read nothing: not_found=1 refused=2"


def test_a_read_page_logs_how_many(caplog):
    with caplog.at_level(logging.INFO, logger="friday.kg_fastpath"):
        kf.log_outcome([("a.md", "x")], [])
    assert [r.getMessage() for r in caplog.records if r.name == "friday.kg_fastpath"] == [
        "kg fast path: 1 page(s) read before round 1"]


def test_the_old_one_argument_read_still_works(monkeypatch):
    monkeypatch.setattr(kf._wis, "strong_pages", lambda text, limit: ["a.md"])
    assert kf.prefetch("what is the plan?", lambda rel: "page") == [("a.md", "page")]


# ── through the real cloud loop: the agent records why its reads gave nothing ──

from tests.unit.test_cloud_loop_kg_latency import (  # noqa: E402  (reused harness)
    CHAT as LOOP_CHAT, QUESTION, _answers_if_it_has_the_page, _client_for, _drive, _reads, named_page)  # noqa: F401


def _lines(caplog):
    return [r.getMessage() for r in caplog.records if "kg fast path" in r.getMessage()]


def test_a_vault_refusal_is_logged_as_refused(monkeypatch, named_page, caplog):
    from agent_friday.services import agent as ag

    class Deny:
        def check_action(self, *a, **k):
            return False, "vault-tier page", 3
    monkeypatch.setattr(ag, "_get_vault_control", lambda: Deny())
    c = _client_for(_answers_if_it_has_the_page)
    with caplog.at_level(logging.INFO):
        _drive(monkeypatch, None, _reads, messages=QUESTION, client=c, session_ctx=dict(LOOP_CHAT))
    assert _lines(caplog) == ["kg fast path read nothing: refused=1"]


def test_a_read_a_gate_holds_is_logged_as_own_words(monkeypatch, named_page, caplog):
    from agent_friday.services import untrusted_input

    def execute(name, args, **kw):
        if name == "read_wiki":
            return untrusted_input.FridaysWords("[HELD] needs the owner")
        return "ok"
    c = _client_for(_answers_if_it_has_the_page)
    with caplog.at_level(logging.INFO):
        _drive(monkeypatch, None, execute, messages=QUESTION, client=c, session_ctx=dict(LOOP_CHAT))
    assert _lines(caplog)[:1] == ["kg fast path read nothing: own_words=1"]


def test_a_page_that_is_not_there_is_logged_as_not_found(monkeypatch, named_page, caplog):
    c = _client_for(_answers_if_it_has_the_page)
    with caplog.at_level(logging.INFO):
        _drive(monkeypatch, None, lambda name, args, **kw: "Wiki file not found: x" if name == "read_wiki" else "ok",
               messages=QUESTION, client=c, session_ctx=dict(LOOP_CHAT))
    assert _lines(caplog)[:1] == ["kg fast path read nothing: not_found=1"]


def test_a_question_naming_no_title_is_logged(monkeypatch, named_page, caplog):
    c = _client_for(_answers_if_it_has_the_page)
    with caplog.at_level(logging.INFO):
        _drive(monkeypatch, None, _reads, messages=[{"role": "user", "content": "what is a good name for a goldfish?"}],
               client=c, session_ctx=dict(LOOP_CHAT))
    assert _lines(caplog)[:1] == ["kg fast path read nothing: no_title=1"]


def test_a_page_read_is_logged_from_the_loop(monkeypatch, named_page, caplog):
    c = _client_for(_answers_if_it_has_the_page)
    with caplog.at_level(logging.INFO):
        _drive(monkeypatch, None, _reads, messages=QUESTION, client=c, session_ctx=dict(LOOP_CHAT))
    assert _lines(caplog)[:1] == ["kg fast path: 1 page(s) read before round 1"]
