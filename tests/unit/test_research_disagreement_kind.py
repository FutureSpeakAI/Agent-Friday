"""Research says whether a disagreement is about facts or about values (NS-16.10-3).

Before synthesis, one pass links the findings that disagree, both ways (Finding.contradicts), and labels each
pair: empirical (about what happened or what is measured; more evidence could settle it), value (about what
matters or what should be done; evidence alone cannot settle it), or unclear. The label comes from the local
model; the code checks it (an unknown kind is unclear, an unknown or self pair is dropped, a model failure links
nothing and says so). Each section is told the label and must name it. Verification is code: a section that
cites both sides of a disagreement without naming its kind gets one plain sentence that does, and a disagreement
whose side was struck is dropped.
"""
import json
import uuid

import pytest

from agent_friday.services.research import harness
from agent_friday.services.research.objects import Commission, Finding, ResearchPlan, SubQuestion
from agent_friday.services import web_fetch

QUOTES = {
    "a": "The ferry carried 2.1 million passengers in 2024.",
    "b": "The ferry carried 1.4 million passengers in 2024.",
    "c": "A fixed bridge matters more than keeping the ferry.",
    "d": "Keeping the ferry matters more than a fixed bridge.",
}


def _commission():
    c = Commission("Should the harbour keep its ferry?", commission_id="t" + uuid.uuid4().hex[:11])
    c.plan = ResearchPlan(commission_id=c.id, scoped_by="given",
                          sub_questions=[SubQuestion(id="sq0", text="ridership and priorities")])
    c.save()
    for k, q in QUOTES.items():
        c.add_finding(Finding(id=k, sub_question_id="sq0", claim=q, quote=q, source_id="src-" + k))
    return c


@pytest.fixture
def pages(monkeypatch):
    monkeypatch.setattr(web_fetch, "load_extraction", lambda sid: QUOTES.get(sid.replace("src-", ""), ""))


def _model(pairs, seen=None):
    def json_local(system, user, model, **k):
        if seen is not None:
            seen.append((system, user))
        if system == harness._DISAGREE_SYSTEM:
            return {"disagreements": pairs} if pairs is not None else None
        if system == harness._OUTLINE_SYSTEM:
            return {"answer": "It depends.", "sections": [{"heading": "Ridership", "finding_ids": ["a", "b"]},
                                                          {"heading": "Priorities", "finding_ids": ["c", "d"]}]}
        if system == harness._SECTION_SYSTEM:
            return {"body": "One count [F:a]. Another count [F:b]."}
        return None
    return json_local


def test_contradicting_findings_are_linked_both_ways(monkeypatch):
    c = _commission()
    monkeypatch.setattr(harness, "_json_local", _model([{"a": "a", "b": "b", "kind": "empirical", "why": "two counts"},
                                                        {"a": "c", "b": "d", "kind": "value", "why": "priorities"}]))
    out = harness.link_disagreements(c, c.findings(), harness.BRAIN)
    assert {(d["a"], d["b"], d["kind"]) for d in out} == {("a", "b", "empirical"), ("c", "d", "value")}
    c = Commission.load(c.id)
    by = {f.id: f for f in c.findings()}
    assert by["a"].contradicts == ["b"] and by["b"].contradicts == ["a"]
    assert by["a"].disagreement_kinds == {"b": "empirical"} and by["d"].disagreement_kinds == {"c": "value"}
    assert {(d["a"], d["b"], d["kind"]) for d in c.disagreements} == {("a", "b", "empirical"), ("c", "d", "value")}


def test_a_kind_the_model_did_not_give_is_unclear_and_bad_pairs_are_dropped(monkeypatch):
    c = _commission()
    monkeypatch.setattr(harness, "_json_local", _model([{"a": "a", "b": "c", "kind": "maybe"},
                                                        {"a": "a", "b": "a", "kind": "value"},
                                                        {"a": "a", "b": "zz", "kind": "value"},
                                                        {"a": "c", "b": "a", "kind": "value"}]))
    out = harness.link_disagreements(c, c.findings(), harness.BRAIN)
    assert [(d["a"], d["b"], d["kind"]) for d in out] == [("a", "c", "unclear")], "one pair, first label kept"


def test_a_model_failure_links_nothing_and_says_so(monkeypatch):
    c = _commission()
    monkeypatch.setattr(harness, "_json_local", _model(None))
    assert harness.link_disagreements(c, c.findings(), harness.BRAIN) == []
    assert all(not f.contradicts for f in Commission.load(c.id).findings())
    assert any("disagree" in (r.get("message") or "") for r in c.read_log())


def test_section_prompt_requires_naming_the_kind():
    s = harness._SECTION_SYSTEM
    assert "about facts" in s and "about values" in s and "unclear" in s
    assert "Never pick a winner" in s


def test_the_section_is_told_each_disagreements_kind(monkeypatch):
    c = _commission()
    seen = []
    monkeypatch.setattr(harness, "_json_local", _model([{"a": "a", "b": "b", "kind": "empirical"},
                                                        {"a": "c", "b": "d", "kind": "value"}], seen))
    harness.synthesize(c)
    sections = [u for s, u in seen if s == harness._SECTION_SYSTEM]
    assert any("[F:a] DISAGREES WITH [F:b]: about facts" in u for u in sections)
    assert any("[F:c] DISAGREES WITH [F:d]: about values" in u for u in sections)


def test_verify_names_a_disagreement_the_prose_left_unlabelled(monkeypatch, pages):
    c = _commission()
    monkeypatch.setattr(harness, "_json_local", _model([{"a": "a", "b": "b", "kind": "empirical"}]))
    harness.link_disagreements(c, c.findings(), harness.BRAIN)
    c = Commission.load(c.id)
    out = harness.verify(c, {"sections": [{"heading": "Ridership", "body": "One count [F:a]. Another [F:b].",
                                           "finding_ids": ["a", "b"]}]})
    body = out["sections"][0]["body"]
    assert "disagree about facts" in body and "more evidence could settle it" in body
    assert out["disagreements_labelled_by_check"] == 1
    assert [(d["a"], d["b"], d["kind"]) for d in out["disagreements"]] == [("a", "b", "empirical")]


def test_verify_leaves_a_labelled_disagreement_alone(monkeypatch, pages):
    c = _commission()
    monkeypatch.setattr(harness, "_json_local", _model([{"a": "c", "b": "d", "kind": "value"}]))
    harness.link_disagreements(c, c.findings(), harness.BRAIN)
    c = Commission.load(c.id)
    text = "Some say [F:c]; others say [F:d]. This is a disagreement about values, not facts."
    out = harness.verify(c, {"sections": [{"heading": "Priorities", "body": text, "finding_ids": ["c", "d"]}]})
    assert out["sections"][0]["body"] == text
    assert out["disagreements_labelled_by_check"] == 0


def test_a_struck_side_drops_the_disagreement(monkeypatch):
    c = _commission()
    monkeypatch.setattr(harness, "_json_local", _model([{"a": "a", "b": "b", "kind": "empirical"}]))
    harness.link_disagreements(c, c.findings(), harness.BRAIN)
    c = Commission.load(c.id)
    monkeypatch.setattr(web_fetch, "load_extraction", lambda sid: QUOTES["a"] if sid == "src-a" else "unrelated text")
    out = harness.verify(c, {"sections": [{"heading": "h", "body": "x [F:a] y [F:b]", "finding_ids": ["a", "b"]}]})
    assert out["disagreements"] == [] and out["disagreements_labelled_by_check"] == 0


def test_findings_written_before_this_change_still_load():
    c = _commission()
    with open(c.findings_path, "a", encoding="utf-8") as fh:
        fh.write(json.dumps({"id": "old", "sub_question_id": "sq0", "claim": "x", "quote": "x"}) + "\n")
    old = [f for f in Commission.load(c.id).findings() if f.id == "old"][0]
    assert old.contradicts == [] and old.disagreement_kinds == {}
