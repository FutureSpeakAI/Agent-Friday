"""Typed Library answers (build plan F2): with the evidence check on, weak passages get a refusal decided before
any model is asked, every cited sentence is a claim with its passages, and a quote that is not in its cited
passage is never silently passed. Off and watching return exactly what they did.

Red on main: services/library/typed_answer does not exist, answer.write always asks the model however weak
the passages are, and nothing compares a quoted span with the passage it cites. All passages are invented.
"""
from __future__ import annotations

import pytest

TH = {"act": 0.99, "abstain": 0.32}


def _ev(label, text, sure="fairly sure", doc_id=1, block_id=1):
    return {"label": label, "doc": "Lease", "doc_id": doc_id, "block_id": block_id, "text": text,
            "ref": "lib:%d#%d" % (doc_id, block_id), "sure": sure, "score": 0.5}


LEASE = _ev("1.1", "STRONG Either party may end the lease with ninety days’ written notice to the other.")
WEAK = [_ev("1.1", "weak A note about gardens and compost.", sure="a guess"),
        _ev("2.1", "weak A bread recipe.", sure="a guess", doc_id=2, block_id=2)]


@pytest.fixture
def env(monkeypatch):
    from agent_friday.services import evidence_heads as eh, local_call
    from agent_friday.services.library import answer, cite
    st = {"mode": "shadow", "calls": [], "shadow": [], "reply": "Either party may end it with “ninety days’ written notice” [1.1].",
          "scores": lambda ps: [0.9 if "STRONG" in p else 0.1 for p in ps]}
    monkeypatch.setattr(eh, "_decision", lambda hid: {"mode": st["mode"], "thresholds": dict(TH), "scorer": "series_one",
                                                      "calibration": {}})
    monkeypatch.setattr(eh, "_scorer_override", lambda q, ps: st["scores"](ps))
    monkeypatch.setattr(eh, "_off_record", lambda: False)
    monkeypatch.setattr(eh, "shadow_memory", lambda q, s, surface="chat": st["shadow"].append(surface) or True)
    monkeypatch.setattr(answer, "seat_model", lambda: "local-test-model")
    monkeypatch.setattr(answer, "_reads_a_meeting", lambda ev: False)
    monkeypatch.setattr(cite, "finish", lambda text, trace, **kw: (text, []))

    def call(system, user, model, **kw):
        st["calls"].append(model)
        return st["reply"]

    monkeypatch.setattr(local_call, "call", call)
    return st


def test_watching_answers_exactly_as_before_and_only_queues_a_reading(env):
    from agent_friday.services.library import answer
    out = answer.write("How much notice to end the lease?", [LEASE], stamp={"v": 1})
    assert out == {"ok": True, "text": env["reply"], "model": "local-test-model", "stamp": {"v": 1}}
    assert env["calls"] == ["local-test-model"] and env["shadow"] == ["library_answer"]


def test_watching_writes_from_weak_passages_as_it_always_did(env):
    from agent_friday.services.library import answer
    out = answer.write("How much notice to end the lease?", WEAK, stamp={"v": 1})
    assert out["ok"] and "answer" not in out and env["calls"] == ["local-test-model"]


def test_off_reads_nothing(env):
    from agent_friday.services.library import answer
    env["mode"] = "off"
    answer.write("How much notice to end the lease?", [LEASE], stamp={"v": 1})
    assert env["shadow"] == []


def test_on_weak_passages_refuse_before_any_model_is_asked(env, monkeypatch):
    from agent_friday.services.library import answer, typed_answer
    env["mode"] = "act"
    monkeypatch.setattr(answer, "seat_model", lambda: None)            # refusing needs no model at all
    out = answer.write("How much notice to end the lease?", WEAK, stamp={"v": 1})
    assert env["calls"] == []
    assert out["ok"] and out["text"] == typed_answer.REFUSAL_TEXT and out["answer"]["answered"] is False
    reason = out["answer"]["refusal_reason"]
    assert reason and not any(w in reason for w in ("gardens", "compost", "bread"))   # no passage text in a reason


def test_on_with_no_reading_falls_back_to_the_searchs_own_words(env):
    from agent_friday.services.library import answer
    env["mode"] = "act"
    env["scores"] = lambda ps: None
    out = answer.write("How much notice?", WEAK, stamp={"v": 1})
    assert env["calls"] == [] and out["answer"]["answered"] is False
    out = answer.write("How much notice?", [dict(LEASE, sure="fairly sure")], stamp={"v": 1})
    assert env["calls"] == ["local-test-model"] and out["answer"]["answered"] is True


def test_on_a_good_answer_is_typed_and_unchanged(env):
    from agent_friday.services.library import answer
    env["mode"] = "act"
    out = answer.write("How much notice to end the lease?", [LEASE], stamp={"v": 1})
    assert out["text"] == env["reply"]
    a = out["answer"]
    assert a["answered"] and a["quote_mismatches"] == 0 and a["claims"][0]["refs"] == ["lib:1#1"]
    assert a["claims"][0]["quotes"] == [{"quote": "ninety days’ written notice", "found": True}]


def test_on_an_invented_quote_is_flagged_and_nothing_is_removed(env):
    from agent_friday.services.library import answer
    env["mode"] = "act"
    env["reply"] = ("The lease ends with “thirty days’ notice by email” [1.1]. "
                    "Either party may end it [1.1].")
    out = answer.write("How much notice to end the lease?", [LEASE], stamp={"v": 1})
    assert out["text"].startswith(env["reply"])                          # every word the model wrote is kept
    assert "quoted words in 1 sentence are not in the passage it cites" in out["text"]
    assert out["answer"]["quote_mismatches"] == 1 and len(out["answer"]["claims"]) == 2


def test_quotes_are_folded_the_same_way_on_both_sides():
    from agent_friday.services.library import typed_answer as ta
    p = ["Either party may end the lease with ninety days’ written notice to the other."]
    assert ta.quote_found("NINETY  days' written notice", p)
    assert ta.quote_found("ｎｉｎｅｔｙ days", p)            # fullwidth letters (NFKC)
    assert ta.quote_found("Either party ... written notice", p)
    assert ta.quote_found("either party… to the other", p)
    assert not ta.quote_found("written notice ... either party", p)                   # pieces out of order
    assert not ta.quote_found("thirty days", p)


def test_a_sentence_without_a_label_is_counted_not_claimed():
    from agent_friday.services.library import typed_answer as ta
    t = ta.build("The lease is long. It ends with notice [1.1]. See [7.3] too.", [LEASE])
    assert t["uncited"] == 1 and len(t["claims"]) == 2
    assert t["claims"][1]["unknown_labels"] == ["7.3"] and t["quote_mismatches"] == 0
    assert ta.build("Nothing cited here.", [LEASE])["answered"] is False


def test_the_refusal_is_one_plain_spoken_answer():
    from agent_friday.services.library import typed_answer as ta
    assert "[" not in ta.REFUSAL_TEXT and ta.REFUSAL_TEXT.count(".") <= 2


def test_the_route_sends_the_typed_answer_only_when_the_check_is_on():
    import inspect
    from agent_friday.routes import library
    src = inspect.getsource(library)
    assert 'if out.get("answer") is not None' in src


def test_a_quoted_single_word_is_a_name_not_a_quotation():
    from agent_friday.services.library import typed_answer as ta
    t = ta.build('The "termination" clause covers it [1.1].', [LEASE])
    assert t["claims"][0]["quotes"] == [] and t["quote_mismatches"] == 0
