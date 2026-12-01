"""Citation marks in chat (build plan F3): with the citation check on, a reply whose cited source doesn't seem to
say its sentence gets ONE added line and its marks kept on the message; the reply's words and footnotes are never
changed. Off and watching (shipped) return the reply itself. It ships watching, and Friday recommends watching
until the claim-to-passage scoring is refitted.

Red on main: citation_heads has no annotate/marks, chat never adds a line or stores citation_marks, and
head_switch has no citation_support row. Every page and passage below is invented.
"""
from __future__ import annotations

import inspect
import json

import pytest

TH = {"act": 0.99, "abstain": 0.32}
URL_A, URL_B = "https://example.org/opening-hours", "https://example.org/parking"
TRACE = [
    {"name": "browse_web", "input": {"url": URL_A}, "result": "STRONG The museum opens at nine on Sundays."},
    {"name": "browse_web", "input": {"url": URL_B}, "result": "A page about bicycle storage near the station."},
    {"name": "search_library", "input": {"question": "lease"},
     "result": json.dumps({"refs": {"1.1": "lib:1#11"}}) + "\n\n"
               '<evidence-abc label="1.1" doc="Lease">\nA note about gardens and compost.\n</evidence-abc>'},
]
REPLY = ("The museum opens at nine on Sundays [web:%s]. Parking is free all day for visitors [web:%s]. "
         "The lease needs ninety days of notice to end [lib:1#11]." % (URL_A, URL_B))


@pytest.fixture
def head(monkeypatch):
    from agent_friday.services import citation_heads as ch
    st = {"mode": "shadow", "scored": 0}
    monkeypatch.setattr(ch, "_decision", lambda: {"mode": st["mode"], "thresholds": dict(TH), "scorer": "series_one",
                                                  "calibration": {}})

    def scorer(claim, passage):
        st["scored"] += 1
        return st.get("fixed", 0.9 if "STRONG" in passage else 0.1)

    monkeypatch.setattr(ch, "_scorer_override", scorer)
    monkeypatch.setattr(ch, "_off_record", lambda: False)
    return st


def test_watching_returns_the_reply_itself_and_scores_nothing(head):
    from agent_friday.services import citation_heads as ch
    out, marks = ch.annotate(REPLY, TRACE)
    assert out is REPLY and marks == [] and head["scored"] == 0


def test_off_returns_the_reply_itself(head):
    from agent_friday.services import citation_heads as ch
    head["mode"] = "off"
    out, marks = ch.annotate(REPLY, TRACE)
    assert out is REPLY and marks == []


def test_on_unbacked_sentences_get_one_added_line_and_nothing_else_changes(head):
    from agent_friday.services import citation_heads as ch
    head["mode"] = "act"
    out, marks = ch.annotate(REPLY, TRACE)
    assert out.startswith(REPLY) and out.endswith(ch.NOTE_MANY % 2)
    assert out[len(REPLY):].count("\n\n") == 1                       # exactly one line added
    assert sorted(m["ref"] for m in marks) == sorted([URL_B, "lib:1#11"])
    for token in ("[web:%s]" % URL_A, "[web:%s]" % URL_B, "[lib:1#11]"):
        assert out.count(token) == REPLY.count(token)                  # every footnote kept, none added


def test_on_one_unbacked_sentence_says_one(head):
    from agent_friday.services import citation_heads as ch
    head["mode"] = "act"
    reply = "The museum opens at nine on Sundays [web:%s]. Parking is free all day [web:%s]." % (URL_A, URL_B)
    out, marks = ch.annotate(reply, TRACE)
    assert out.endswith(ch.NOTE_ONE) and [m["ref"] for m in marks] == [URL_B]


def test_on_a_backed_reply_is_left_alone(head):
    from agent_friday.services import citation_heads as ch
    head["mode"] = "act"
    reply = "The museum opens at nine on Sundays [web:%s]." % URL_A
    out, marks = ch.annotate(reply, TRACE)
    assert out is reply and marks == []


def test_on_with_no_reading_says_nothing(head):
    from agent_friday.services import citation_heads as ch
    head["mode"] = "act"
    head["fixed"] = None
    out, marks = ch.annotate(REPLY, TRACE)
    assert out is REPLY and marks == []


def test_on_but_off_the_record_says_nothing(head, monkeypatch):
    from agent_friday.services import citation_heads as ch
    head["mode"] = "act"
    monkeypatch.setattr(ch, "_off_record", lambda: True)
    out, marks = ch.annotate(REPLY, TRACE)
    assert out is REPLY and marks == [] and head["scored"] == 0


def test_a_mark_never_says_contradicts(head):
    from agent_friday.services import citation_heads as ch
    head["mode"] = "act"
    for p in (0.0, 0.2, 0.5, 0.98, 1.0):
        assert ch.label(p) != "contradicts"


def test_the_switch_row_ships_watching_and_recommends_watching():
    from agent_friday.services import head_switch as hs, setting_proposals as sp
    row = next(r for r in hs.rows() if r["check"] == "citation_support")
    assert row["head"] == "evidence.supports" and row["recommended"] == "shadow"
    assert row["why"].startswith("Recommended: watching.")
    assert sp._route("settings.laya.check.citation_support", "on")[1]["check"] == "citation_support"


def test_by_voice_the_row_is_named_on_set_setting():
    from agent_friday.services import agent
    decl = next(t for t in agent.CLAUDE_TOOLS if t["name"] == "set_setting")
    assert ".laya.check.citation_support" in decl["description"]


def test_both_chat_paths_add_the_line_after_the_footnote_check_and_keep_the_marks():
    from agent_friday.routes import chat
    src = inspect.getsource(chat)
    assert src.count("reply, _cite_marks = _cite_head.annotate(reply, tool_trace)") == 2
    assert src.count("_cite_marks = []\n        if not _turn_off_record:") == 2      # defined on an off-record turn too
    assert src.count("friday_msg['citation_marks'] = _cite_marks") == 2
    for surface in ('surface="chat"', 'surface="chat_send"'):
        at = src.index(surface)
        assert src.index("_cite_head.annotate(reply, tool_trace)", at) > at


def test_over_its_time_budget_it_says_nothing_rather_than_half(head, monkeypatch):
    from agent_friday.services import citation_heads as ch
    head["mode"] = "act"
    monkeypatch.setattr(ch, "MARK_BUDGET_S", -1.0)          # every reading is over budget
    out, marks = ch.annotate(REPLY, TRACE)
    assert out is REPLY and marks == []
