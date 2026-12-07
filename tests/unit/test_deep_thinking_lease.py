"""Deep thinking on a LEASED model: the chat may pick it, and the turn leases it.

Live 12-06 (b180): Settings bound deep thinking to Bonsai 2.5 27B, which the plan
leases beside FridayWeaver 2.0 (pinned). Picking it for a chat was refused with
"gemma4:e2b-fridayweaver-2.0 is already serving on this machine and there is only
room for one local model at a time", and binding FridayWeaver itself drew the same
sentence because the CPU-only Ternary sidekick was up. Even with the bind allowed,
a chat turn never took the arbiter's heavy_turn lease, so the model had no server.
Synthetic models and a fake arbiter only.
"""
from __future__ import annotations

import pytest

from agent_friday.routes import conversations
from agent_friday.services import local_seats, residency_arbiter, swr_cache


class FakeArbiter:
    def __init__(self, grant_ok=True):
        self.plan = {"seats": {
            "interactive_brain": {"model_id": "fixture-brain", "status": "pinned", "device": "gpu:0"},
            "heavy_hitter": {"model_id": "fixture-deep", "status": "leased", "device": "gpu:0"},
            "sidekick": {"model_id": "fixture-helper", "status": "pinned", "device": "cpu"},
        }}
        self.lease = None
        self.calls = []
        self._grant_ok = grant_ok

    def grant(self, kind, **kw):
        self.calls.append(("grant", kind, kw.get("role")))
        if not self._grant_ok:
            return {"ok": False, "error": "not enough VRAM left for the desktop"}
        self.lease = {"kind": kind, "model_id": "fixture-deep", "displaced": ["interactive_brain"]}
        return {"ok": True}

    def release(self, kind=None):
        self.calls.append(("release", kind))
        self.lease = None
        return {"ok": True}


@pytest.fixture(autouse=True)
def _fresh_survey():
    swr_cache.invalidate("conversations:live-seats")
    yield
    swr_cache.invalidate("conversations:live-seats")


def _live(monkeypatch, live, arb):
    from agent_friday.services import machine_probe
    monkeypatch.setattr(local_seats, "_is_local_name", lambda _m: True)
    monkeypatch.setattr(residency_arbiter, "get_arbiter", lambda: arb)
    monkeypatch.setattr(machine_probe, "snapshot",
                        lambda *a, **k: ({"live": dict(live), "failed": False}, 0.0, "fresh"))


def test_the_chat_may_pick_the_leased_deep_thinking_model_while_the_brain_serves(monkeypatch):
    _live(monkeypatch, {"fixture-brain": 8090, "fixture-helper": 8091}, FakeArbiter())
    assert conversations._why_this_seat_cannot_be_bound({"model": "fixture-deep"}) is None


def test_a_cpu_only_helper_does_not_block_binding_the_brain(monkeypatch):
    _live(monkeypatch, {"fixture-brain": 8090, "fixture-helper": 8091}, FakeArbiter())
    assert conversations._why_this_seat_cannot_be_bound({"model": "fixture-brain"}) is None


def test_a_second_model_outside_the_plan_is_still_refused(monkeypatch):
    _live(monkeypatch, {"fixture-brain": 8090}, FakeArbiter())
    why = conversations._why_this_seat_cannot_be_bound({"model": "fixture-other"})
    assert why and "fixture-brain is already serving" in why


def test_a_turn_on_the_leased_model_leases_it_and_gives_it_back(monkeypatch):
    from agent_friday.services import heavy_turn
    arb = FakeArbiter()
    monkeypatch.setattr(residency_arbiter, "get_arbiter", lambda: arb)
    monkeypatch.setattr(residency_arbiter, "owned_provider", lambda m: None)
    held = heavy_turn.take_if_needed("fixture-deep")
    assert held is arb and arb.calls[0][:2] == ("grant", "heavy_turn")
    heavy_turn.give_back(held)
    assert arb.calls[-1] == ("release", "heavy_turn"), "FridayWeaver comes back when the turn ends"


def test_no_lease_for_the_brain_or_a_deep_model_already_running(monkeypatch):
    from agent_friday.services import heavy_turn
    arb = FakeArbiter()
    monkeypatch.setattr(residency_arbiter, "get_arbiter", lambda: arb)
    monkeypatch.setattr(residency_arbiter, "owned_provider", lambda m: None)
    assert heavy_turn.take_if_needed("fixture-brain") is None
    monkeypatch.setattr(residency_arbiter, "owned_provider", lambda m: {"base_url": "x"})
    assert heavy_turn.take_if_needed("fixture-deep") is None
    assert arb.calls == []


def test_a_refused_lease_says_why(monkeypatch):
    from agent_friday.services import heavy_turn
    monkeypatch.setattr(residency_arbiter, "get_arbiter", lambda: FakeArbiter(grant_ok=False))
    monkeypatch.setattr(residency_arbiter, "owned_provider", lambda m: None)
    with pytest.raises(heavy_turn.HeavyTurnUnavailable, match="not enough VRAM"):
        heavy_turn.take_if_needed("fixture-deep")


def test_the_local_dispatch_releases_the_lease_even_when_the_turn_fails(monkeypatch):
    from agent_friday.services import heavy_turn, model_router
    arb = FakeArbiter()
    served = {}
    monkeypatch.setattr(residency_arbiter, "get_arbiter", lambda: arb)

    def owned(m):  # nothing serves it until the lease is taken
        return {"base_url": "http://127.0.0.1:1/v1"} if arb.lease else None
    monkeypatch.setattr(residency_arbiter, "owned_provider", owned)

    def boom(*a, **k):
        served["provider"] = k.get("provider")
        raise RuntimeError("seat dropped mid-turn")
    monkeypatch.setattr(model_router, "_call_openai", boom)
    # The body, not the scheduler's wrapper: admission waits for a local-turn slot,
    # which is the turn queue's business, not this test's (on CI it waited forever).
    body = model_router._call_ollama.__wrapped__
    with pytest.raises(RuntimeError, match="mid-turn"):
        body([{"role": "user", "content": "hi"}], model="fixture-deep")
    assert served["provider"] == {"base_url": "http://127.0.0.1:1/v1"}
    assert ("release", "heavy_turn") in arb.calls
    assert arb.lease is None
