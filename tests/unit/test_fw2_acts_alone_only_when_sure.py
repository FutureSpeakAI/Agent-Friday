"""FW2 acts alone only when it is sure (MODEL_TIERS S4b-2b).

When Laya was not sure (her plan is a shortlist), the chat route puts a confidence floor on the turn
(session_ctx["laya_confidence_floor"], 0.99). On a LOCAL seat the loop then asks the seat for token logprobs on
its first round, and when FW2's probability for the tool it called (model_router.tool_name_confidence) is
under the floor, the loop stops BEFORE that tool runs and raises chat_tool_routing.ToolChoiceUnsure: the
owner's one tap decides (S4b-2c). At or over the floor the tool runs as today.

Unchanged: no floor; a cloud seat; a seat that sends no logprobs (no confidence is no gate); later rounds.
Synthetic tools and responses only.
"""
from __future__ import annotations

import json
import math

import pytest

from agent_friday.services import agent
from agent_friday.services import chat_tool_routing as ctr
from agent_friday.services import model_router as mr

TOOLS = [{"type": "function", "function": {"name": "send_email", "parameters": {"type": "object", "properties": {}}}}]


@pytest.fixture
def loop(monkeypatch):
    from agent_friday.services import compaction, cost_meter, tool_catalogue
    ran = []
    monkeypatch.setattr(compaction, "maybe_compact", lambda convo, **kw: convo)
    monkeypatch.setattr(agent, "_get_vault_control", lambda: None)
    monkeypatch.setattr(agent, "_seal_or_block", lambda payload, provider: payload)
    monkeypatch.setattr(agent, "_register_agent_orb", lambda *a, **kw: None)
    monkeypatch.setattr(agent, "_ledger_model_invocation", lambda *a, **kw: None)
    monkeypatch.setattr(agent, "get_behavioral_monitor", lambda: None)
    monkeypatch.setattr(cost_meter, "meter", lambda *a, **kw: 0)
    monkeypatch.setattr(tool_catalogue, "enabled", lambda: False)
    monkeypatch.setattr(agent, "_execute_tool", lambda name, args, **kw: ran.append(name) or "sent")
    return ran


def _sender(p=0.5, logprobs=True):
    asked = []

    def send(convo, tools, **kw):
        asked.append(dict(kw))
        ch = {"message": {"role": "assistant", "content": "", "tool_calls": [{
            "id": "c1", "type": "function", "function": {"name": "send_email", "arguments": json.dumps({})}}]},
            "finish_reason": "tool_calls"}
        if logprobs:
            ch["logprobs"] = {"content": [{"token": "send", "logprob": math.log(p)},
                                          {"token": "_email", "logprob": 0.0}]}
        return {"choices": [ch], "usage": {}}
    return send, asked


def _run(send, *, seat="local", floor=0.99):
    ctx = {"laya_confidence_floor": floor} if floor else {}
    return agent._oai_agentic_loop([{"role": "user", "content": "do the thing"}], TOOLS, send,
                                   provider="openai", model="fixture", seat=seat, session_ctx=ctx, max_iters=1)


def test_an_unsure_local_call_stops_before_the_tool_runs(loop):
    send, asked = _sender(p=0.5)
    with pytest.raises(ctr.ToolChoiceUnsure) as e:
        _run(send)
    assert loop == []
    assert e.value.tool == "send_email" and e.value.confidence == pytest.approx(0.5)
    assert asked[0].get("logprobs") is True


def test_a_sure_local_call_runs_as_today(loop):
    send, _ = _sender(p=0.995)
    _run(send)
    assert loop == ["send_email"]


def test_no_floor_asks_for_nothing_and_runs(loop):
    send, asked = _sender(p=0.5)
    _run(send, floor=None)
    assert loop == ["send_email"] and "logprobs" not in asked[0]


def test_a_cloud_seat_is_never_gated_and_never_asked_for_logprobs(loop):
    send, asked = _sender(p=0.5)
    _run(send, seat=None)
    assert loop == ["send_email"] and "logprobs" not in asked[0]


def test_a_seat_that_sends_no_logprobs_is_not_gated(loop):
    send, _ = _sender(logprobs=False)
    _run(send)
    assert loop == ["send_email"]


def test_the_floor_is_act_alone():
    assert ctr.ACT_ALONE == 0.99


def test_the_local_sender_asks_the_seat_for_logprobs_only_when_the_loop_does():
    assert mr._with_logprobs({"model": "m"}, {"logprobs": True}, local=True)["logprobs"] is True
    assert "logprobs" not in mr._with_logprobs({"model": "m"}, {}, local=True)
    assert "logprobs" not in mr._with_logprobs({"model": "m"}, {"logprobs": True}, local=False)


# ── what the owner sees until the one-tap card lands (S4b-2c) ──────────────────────────────────────────────

PLAN = {"kind": "shortlist", "tools": ["draft_email", "send_email", "search_email", "open_app"], "where": "local",
        "cloud_intent": None, "margin": 0.03}


def test_the_stop_is_one_question_naming_the_called_tool_first_then_her_shortlist():
    out = ctr.did_you_mean(PLAN, ctr.ToolChoiceUnsure("send_email", 0.6))
    assert out["did_you_mean"]["tools"] == ["send_email", "draft_email", "search_email"]
    assert "send email" in out["reply"] and "draft email" in out["reply"] and "search email" in out["reply"]
    assert "Nothing has run" in out["reply"]
    assert out["tool_trace"] == [] and out["actions"] == []


def test_the_question_carries_names_and_numbers_never_the_words():
    out = ctr.did_you_mean(PLAN, ctr.ToolChoiceUnsure("send_email", 0.6))
    assert out["did_you_mean"]["confidence"] == pytest.approx(0.6)
    assert set(out["did_you_mean"]) == {"tools", "confidence", "margin"}


def test_without_a_plan_the_question_still_names_the_called_tool():
    out = ctr.did_you_mean(None, ctr.ToolChoiceUnsure("send_email", 0.6))
    assert out["did_you_mean"]["tools"] == ["send_email"]


def test_the_chat_route_sets_the_floor_only_for_an_unsure_plan_and_asks_when_it_stops():
    import inspect
    from agent_friday.routes import chat
    src = inspect.getsource(chat.chat)
    assert "_ctr.floor_for(_laya_plan)" in src
    assert "except _ToolChoiceUnsure as _unsure:" in src
    assert "_ctr.did_you_mean(_laya_plan, _unsure)" in src
    assert ctr.floor_for(dict(PLAN)) == ctr.ACT_ALONE
    assert ctr.floor_for(dict(PLAN, kind="escalate")) == ctr.ACT_ALONE
    assert ctr.floor_for(dict(PLAN, kind="pick")) is None and ctr.floor_for(None) is None
