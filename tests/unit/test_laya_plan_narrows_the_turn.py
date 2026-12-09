"""Laya's plan reaches the turn's tool list (MODEL_TIERS S4b-1, part 2).

chat_tool_routing.laya_tool_plan decides by routing mode (test_laya_tool_plan_by_mode). This is what the chat
route does with it:

  local seat   her pick, or her top 12, are the tools the model holds, in her order; with the catalogue on,
               the loader rides along so anything else stays reachable on this computer.
  cloud seat   every tool, in her order. Never narrowed.
  no plan      today's list, untouched.

And local_only stays on this computer: with every cloud transport armed to fail and every non-loopback
connection refused, a planned local_only turn (sure and unsure) makes no outbound model call.

Synthetic tools and rankings only.
"""
from __future__ import annotations

import socket

import pytest

from agent_friday.services import chat_tool_routing as ctr
from agent_friday.services import laya_tool_ranker as lr

CATALOGUE = [{"name": "t%02d" % i, "description": "tool %d" % i, "input_schema": {"type": "object"}}
             for i in range(20)]
ORDER = ["t07", "t03"] + ["t%02d" % i for i in range(20) if i not in (3, 7)]
LOADER = {"name": "load_tools", "description": "loader", "input_schema": {"type": "object"}}


def _ranking(margin):
    return lr.Ranking(order=list(ORDER), scores=[0.9, 0.9 - margin] + [0.1] * 18, margin=margin)


def _names(tools):
    return [t["name"] for t in tools]


def _plan(margin, mode, monkeypatch):
    monkeypatch.setattr(lr, "rank", lambda tools, q: _ranking(margin))
    return ctr.laya_tool_plan("do the thing", CATALOGUE, mode=mode)


def test_a_sure_local_turn_holds_only_her_pick(monkeypatch):
    out = ctr.local_tools(_plan(0.40, "local_only", monkeypatch), CATALOGUE)
    assert _names(out) == ["t07"]


def test_an_unsure_local_only_turn_holds_her_top_12_in_her_order(monkeypatch):
    out = ctr.local_tools(_plan(0.03, "local_only", monkeypatch), CATALOGUE)
    assert _names(out) == ORDER[:12]


def test_with_the_catalogue_on_the_loader_rides_along(monkeypatch):
    out = ctr.local_tools(_plan(0.40, "local_only", monkeypatch), CATALOGUE, loader=LOADER)
    assert _names(out) == ["t07", "load_tools"]


def test_the_tools_are_the_catalogues_own_schemas_never_rebuilt(monkeypatch):
    out = ctr.local_tools(_plan(0.40, "local_only", monkeypatch), CATALOGUE)
    assert out[0] is CATALOGUE[7]


def test_a_name_she_ranked_that_the_turn_does_not_hold_is_dropped(monkeypatch):
    plan = _plan(0.03, "local_only", monkeypatch)
    out = ctr.local_tools(plan, [t for t in CATALOGUE if t["name"] != "t03"])
    assert "t03" not in _names(out) and _names(out)[0] == "t07"


def test_no_plan_or_nothing_held_is_todays_list(monkeypatch):
    assert ctr.local_tools(None, CATALOGUE) is None
    plan = _plan(0.40, "local_only", monkeypatch)
    assert ctr.local_tools(plan, [{"name": "other"}]) is None


def test_a_cloud_plan_never_narrows_a_local_seat(monkeypatch):
    assert ctr.local_tools(_plan(0.40, "cloud_only", monkeypatch), CATALOGUE) is None


def test_a_cloud_seat_gets_every_tool_in_her_order(monkeypatch):
    for margin, mode in [(0.40, "cloud_only"), (0.03, "local_preferred"), (0.40, "local_only")]:
        out = ctr.cloud_tools(_plan(margin, mode, monkeypatch), CATALOGUE)
        assert sorted(_names(out)) == sorted(_names(CATALOGUE)), mode
        assert _names(out) == ORDER, mode


def test_a_cloud_seat_without_a_plan_keeps_its_list():
    assert ctr.cloud_tools(None, CATALOGUE) is CATALOGUE


# ── local_only: nothing leaves this computer ──────────────────────────────────────────────────────────────

@pytest.fixture
def armed(monkeypatch):
    """Every cloud model transport raises, and any connection off this computer is refused and counted."""
    calls = []

    def _refuse(what):
        def _f(*a, **k):
            calls.append(what)
            raise AssertionError("outbound model call: %s" % what)
        return _f

    from agent_friday.services import cloud_intent as ci
    monkeypatch.setattr(ci, "require", _refuse("cloud_intent.require"))
    try:
        import anthropic
        monkeypatch.setattr(anthropic.resources.Messages, "create", _refuse("anthropic"), raising=False)
        monkeypatch.setattr(anthropic.resources.Messages, "stream", _refuse("anthropic.stream"), raising=False)
    except Exception:
        pass
    try:
        import openai
        monkeypatch.setattr(openai.resources.chat.Completions, "create", _refuse("openai"), raising=False)
    except Exception:
        pass
    real_connect = socket.socket.connect

    def _connect(self, addr):
        host = addr[0] if isinstance(addr, tuple) else str(addr)
        if host not in ("127.0.0.1", "::1", "localhost"):
            calls.append("socket:%s" % host)
            raise AssertionError("connection off this computer: %s" % host)
        return real_connect(self, addr)

    monkeypatch.setattr(socket.socket, "connect", _connect)
    return calls


@pytest.mark.parametrize("margin", [0.40, 0.03])
def test_a_local_only_turn_makes_no_outbound_model_call(armed, monkeypatch, margin):
    plan = _plan(margin, "local_only", monkeypatch)
    assert plan["where"] == "local" and plan["cloud_intent"] is None
    held = ctr.local_tools(plan, CATALOGUE, loader=LOADER)
    assert held and _names(held)[-1] == "load_tools"
    assert ctr.cloud_tools(None, CATALOGUE) is CATALOGUE         # the cloud branch is not taken
    assert armed == []


def test_the_chat_route_narrows_only_a_local_seat_and_only_from_the_plan():
    """The route reads the plan once and hands it to local_tools on the local seat, cloud_tools on the cloud."""
    import inspect
    from agent_friday.routes import chat
    src = inspect.getsource(chat.chat)
    assert "_ctr.laya_tool_plan(" in src
    assert "_ctr.local_tools(_laya_plan" in src
    assert "_ctr.cloud_tools(_laya_plan" in src
