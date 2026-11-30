"""Corrective Library search (build plan F1): off and watching change nothing; on, a weak grade gets ONE
rule-rewritten second look whose new passages are only ever added, and a still-weak result is said plainly.

Red on main: services/retrieval_correct does not exist, search_library never grades its passages, and no
second search happens however weak they are. Every passage below is invented text.
"""
from __future__ import annotations

import json

import pytest

TH = {"act": 0.99, "abstain": 0.32}


@pytest.fixture
def heads(monkeypatch):
    """The evidence head in a chosen mode, with a scorer that reads a marker in each passage."""
    from agent_friday.services import evidence_heads as eh
    state = {"mode": "shadow", "scored": [], "shadow": []}

    def decision(hid):
        return {"mode": state["mode"], "thresholds": dict(TH), "scorer": "series_one", "calibration": {}}

    def scorer(q, ps):
        state["scored"].append((q, list(ps)))
        return [0.9 if "STRONG" in p else 0.5 if "MIDDLE" in p else 0.1 for p in ps]

    monkeypatch.setattr(eh, "_decision", decision)
    monkeypatch.setattr(eh, "_scorer_override", scorer)
    monkeypatch.setattr(eh, "_off_record", lambda: False)
    monkeypatch.setattr(eh, "shadow_memory", lambda q, s, surface="chat": state["shadow"].append((q, list(s), surface)) or True)
    return state


def _p(label, doc_id, block_id, text):
    return {"label": label, "doc": "Doc %d" % doc_id, "doc_id": doc_id, "block_id": block_id, "passage_id": block_id,
            "text": text, "ref": "lib:%d#%d" % (doc_id, block_id), "sure": "fairly sure", "score": 0.5}


def _res(ev):
    return {"evidence": ev, "searched": {"documents": 3, "menus": 2, "fallback": "none"}, "notes": [], "receipt": "r1"}


WEAK = [_p("1.1", 1, 11, "gardens and compost weak"), _p("2.1", 2, 21, "a recipe for bread weak")]


class Again:
    def __init__(self, ev=None, boom=False):
        self.calls, self.ev, self.boom = [], ev or [], boom

    def __call__(self, q):
        self.calls.append(q)
        if self.boom:
            raise RuntimeError("second search failed")
        return _res(self.ev)


def test_watching_hands_back_the_same_result_and_only_queues_a_reading(heads):
    from agent_friday.services import retrieval_correct as rc
    res, again = _res(list(WEAK)), Again()
    out = rc.correct("how much notice to end the lease", res, again)
    assert out is res and again.calls == [] and heads["scored"] == []
    assert heads["shadow"] == [("how much notice to end the lease", [e["text"] for e in WEAK], "library")]


def test_off_reads_nothing_and_changes_nothing(heads):
    from agent_friday.services import retrieval_correct as rc
    heads["mode"] = "off"
    res, again = _res(list(WEAK)), Again()
    assert rc.correct("notice to end the lease", res, again) is res
    assert again.calls == [] and heads["scored"] == [] and heads["shadow"] == []


def test_off_the_record_reads_nothing_even_when_on(heads, monkeypatch):
    from agent_friday.services import evidence_heads as eh, retrieval_correct as rc
    heads["mode"] = "act"
    monkeypatch.setattr(eh, "_off_record", lambda: True)
    res, again = _res(list(WEAK)), Again()
    assert rc.correct("notice to end the lease", res, again) is res
    assert again.calls == [] and heads["scored"] == []


def test_on_passages_that_answer_or_might_are_left_alone(heads):
    from agent_friday.services import retrieval_correct as rc
    heads["mode"] = "act"
    res, again = _res([_p("1.1", 1, 11, "MIDDLE notice clause")]), Again()
    assert rc.correct("notice to end the lease", res, again) is res
    assert again.calls == []


def test_on_a_weak_grade_looks_once_more_and_only_adds(heads):
    from agent_friday.services import retrieval_correct as rc
    heads["mode"] = "act"
    first = [dict(e) for e in WEAK]
    again = Again([_p("1.1", 3, 31, "STRONG either party may end the lease with ninety days notice"),
                   _p("1.2", 1, 11, "gardens and compost weak")])          # already in the first result
    q = "How much notice do I need to give to end the lease?"
    out = rc.correct(q, _res(first), again)
    assert again.calls == [rc.rewrite(q)]                                 # one second look, by rule
    assert out["evidence"][:2] == WEAK                                    # first passages: same, same order
    added = out["evidence"][2:]
    assert [e["block_id"] for e in added] == [31]
    labels = [e["label"] for e in out["evidence"]]
    assert len(labels) == len(set(labels))                                # no label is reused
    c = out["correction"]
    assert c["rewrote"] and c["added"] == 1 and c["still_weak"] is False and c["grade"] == "search_more"


def test_still_weak_after_the_second_look_is_recorded(heads):
    from agent_friday.services import retrieval_correct as rc
    heads["mode"] = "act"
    again = Again([_p("1.1", 4, 41, "another weak passage about hedges")])
    out = rc.correct("How much notice to end the lease?", _res(list(WEAK)), again)
    assert len(again.calls) == 1 and out["correction"]["still_weak"] is True
    assert out["evidence"][:2] == WEAK and len(out["evidence"]) == 3


def test_a_failed_second_search_keeps_the_first_result(heads):
    from agent_friday.services import retrieval_correct as rc
    heads["mode"] = "act"
    out = rc.correct("How much notice to end the lease?", _res(list(WEAK)), Again(boom=True))
    assert out["evidence"] == WEAK and out["correction"]["added"] == 0 and out["correction"]["still_weak"]


def test_never_more_than_the_extra_cap(heads):
    from agent_friday.services import retrieval_correct as rc
    heads["mode"] = "act"
    many = [_p("1.%d" % i, 9, 900 + i, "STRONG passage %d" % i) for i in range(1, 10)]
    out = rc.correct("How much notice to end the lease?", _res(list(WEAK)), Again(many))
    assert len(out["evidence"]) == len(WEAK) + rc.EXTRA_MAX


def test_no_reading_means_no_change(heads, monkeypatch):
    from agent_friday.services import evidence_heads as eh, retrieval_correct as rc
    heads["mode"] = "act"
    monkeypatch.setattr(eh, "_scorer_override", lambda q, ps: None)
    monkeypatch.setattr(eh, "_decision", lambda hid: {"mode": "act", "thresholds": dict(TH), "scorer": "series_one"}
                        if hid == eh.SUFFICIENT else None)        # holds head unusable: score_holds says nothing
    res, again = _res(list(WEAK)), Again()
    assert rc.correct("How much notice to end the lease?", res, again) is res and again.calls == []


def test_the_rewrite_is_the_questions_keywords_and_never_the_same_text():
    from agent_friday.services import retrieval_correct as rc
    from agent_friday.services.library.search import keywords
    q = "How much notice do I need to give to end the lease?"
    assert rc.rewrite(q) == " ".join(keywords(q))
    assert rc.rewrite(" ".join(keywords(q))) is None
    assert rc.rewrite("the a of") is None or rc.rewrite("the a of") == " ".join(keywords("the a of"))


def test_the_grade_comes_from_the_versioned_head_file():
    """The thresholds in force are the shipped head file's, not a number written in this module."""
    import inspect
    from agent_friday.services import retrieval_correct as rc
    src = inspect.getsource(rc)
    assert "0.32" not in src and "0.99" not in src


# ── search_library, end to end over a canned search ─────────────────────────

@pytest.fixture
def tool_env(monkeypatch, heads):
    from agent_friday.services.library import principal as pr, search, tools
    monkeypatch.setattr(pr, "current", lambda: "owner")
    monkeypatch.setattr(tools, "_settings", lambda: {})
    monkeypatch.setattr(tools, "_loop_is_local", lambda: True)
    monkeypatch.setattr(tools, "_without_meetings", lambda ev, p: (ev, None))
    monkeypatch.setattr(tools, "record_use", lambda *a, **k: None)
    monkeypatch.setattr(tools, "_speaking", lambda: False)
    calls = []

    def run(q, **kw):
        calls.append(q)
        if len(calls) == 1:
            return _res([dict(e) for e in WEAK])
        return _res([_p("1.1", 3, 31, "STRONG either party may end the lease with ninety days notice")])

    monkeypatch.setattr(search, "run", run)
    monkeypatch.setattr(search, "remember", lambda p, ev: None)
    from agent_friday.services.library import envelope
    monkeypatch.setattr(envelope, "new_nonce", lambda: "0123456789abcdef")   # the fence nonce is random per call
    return calls


def test_search_library_while_watching_is_byte_identical_to_off(tool_env, heads):
    from agent_friday.services.library import tools
    heads["mode"] = "off"
    off = tools.search_library({"question": "How much notice to end the lease?"})
    tool_env.clear()
    heads["mode"] = "shadow"
    watching = tools.search_library({"question": "How much notice to end the lease?"})
    assert watching == off and len(tool_env) == 1


def test_search_library_on_adds_the_second_looks_passage_and_says_what_it_searched(tool_env, heads):
    from agent_friday.services.library import tools
    heads["mode"] = "act"
    out = tools.search_library({"question": "How much notice to end the lease?"})
    meta = json.loads(out.split("\n", 1)[0])
    assert len(tool_env) == 2 and meta["correction"]["added"] == 1 and meta["correction"]["still_weak"] is False
    assert meta["correction"]["searched_again_for"] and "lib:3#31" in meta["refs"].values()


def test_search_library_on_and_still_weak_says_it_did_not_find_it(tool_env, heads, monkeypatch):
    from agent_friday.services.library import search, tools
    heads["mode"] = "act"
    monkeypatch.setattr(search, "run", lambda q, **kw: (tool_env.append(q), _res([dict(e) for e in WEAK]))[1])
    out = tools.search_library({"question": "How much notice to end the lease?"})
    meta = json.loads(out.split("\n", 1)[0])
    assert meta["found"] is False and meta["note"].startswith("No passage clearly matches")
    assert meta["correction"]["still_weak"] is True
    assert "gardens and compost" in out                      # the passages it had are still given, never removed
