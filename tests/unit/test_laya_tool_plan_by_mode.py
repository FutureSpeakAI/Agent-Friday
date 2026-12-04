"""Laya in charge of tools, per routing mode (MODEL_TIERS S4b-1).

The owner's routing mode (cloud_intent: local_only / local_preferred / cloud_only, shown as "on this
computer / both / in the cloud") decides what Laya's ranking (services/laya_tool_ranker, S4) does to a turn:

  sure (margin >= SURE), local modes   the turn's model gets only her pick; it runs on this computer
  unsure, local_preferred (HYBRID)     the cloud gets her top 12, the call carries intent "laya_escalation"
  unsure, local_only                   the local model gets her top 12; nothing may leave the computer
  cloud_only                           the cloud gets every tool, in her order
  no ranking                           no plan: today's path, untouched

Synthetic tools and rankings only.
"""
from __future__ import annotations

import pytest

from agent_friday.services import chat_tool_routing as ctr
from agent_friday.services import laya_tool_ranker as lr

TOOLS = [{"name": "t%02d" % i, "description": "tool %d" % i} for i in range(20)]
ORDER = ["t07", "t03"] + ["t%02d" % i for i in range(20) if i not in (3, 7)]


def _ranking(margin):
    return lr.Ranking(order=list(ORDER), scores=[0.9, 0.9 - margin] + [0.1] * 18, margin=margin)


@pytest.fixture
def sure(monkeypatch):
    monkeypatch.setattr(lr, "rank", lambda tools, q: _ranking(0.40))


@pytest.fixture
def unsure(monkeypatch):
    monkeypatch.setattr(lr, "rank", lambda tools, q: _ranking(0.03))


@pytest.mark.parametrize("mode", ["local_only", "local_preferred"])
def test_a_sure_pick_is_the_only_tool_and_it_stays_on_this_computer(sure, mode):
    p = ctr.laya_tool_plan("email Sam the notes", TOOLS, mode=mode)
    assert p["kind"] == "pick" and p["tools"] == ["t07"]
    assert p["where"] == "local" and p["cloud_intent"] is None


def test_hybrid_hands_an_unsure_turn_to_the_cloud_with_her_shortlist_and_says_why(unsure):
    p = ctr.laya_tool_plan("do the thing", TOOLS, mode="local_preferred")
    assert p["kind"] == "escalate" and p["where"] == "cloud"
    assert p["tools"] == ORDER[:12]
    assert p["cloud_intent"] == "laya_escalation"


def test_local_only_never_hands_an_unsure_turn_to_the_cloud(unsure):
    p = ctr.laya_tool_plan("do the thing", TOOLS, mode="local_only")
    assert p["kind"] == "shortlist" and p["where"] == "local"
    assert p["tools"] == ORDER[:12] and p["cloud_intent"] is None


def test_cloud_only_keeps_every_tool_in_her_order(unsure):
    p = ctr.laya_tool_plan("do the thing", TOOLS, mode="cloud_only")
    assert p["kind"] == "order" and p["where"] == "cloud"
    assert p["tools"] == ORDER and p["cloud_intent"] is None


def test_cloud_only_is_not_narrowed_even_when_she_is_sure(sure):
    assert ctr.laya_tool_plan("email Sam", TOOLS, mode="cloud_only")["tools"] == ORDER


def test_without_her_ranking_there_is_no_plan(monkeypatch):
    monkeypatch.setattr(lr, "rank", lambda tools, q: None)
    assert ctr.laya_tool_plan("email Sam", TOOLS, mode="local_only") is None


def test_an_unknown_mode_reads_as_the_factory_default_cloud_only(sure):
    assert ctr.laya_tool_plan("email Sam", TOOLS, mode="something")["kind"] == "order"


def test_the_old_smart_spelling_is_local_preferred(unsure):
    assert ctr.laya_tool_plan("x", TOOLS, mode="smart")["kind"] == "escalate"


def test_the_plan_names_tools_and_numbers_never_the_words(unsure):
    p = ctr.laya_tool_plan("email Sam about the secret merger", TOOLS, mode="local_preferred")
    assert "secret" not in repr(p) and "merger" not in repr(p)
    assert p["margin"] == pytest.approx(0.03)
