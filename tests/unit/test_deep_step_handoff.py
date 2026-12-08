"""A step the owner asks to think deeply about goes to the deep model, then FW2 is back.

Offline acceptance check 5 (PHONE-WORKSPACES, 12-07): after FridayWeaver 2.0 read
three invoices, the owner asked "Now think deeply about which of those three
invoices carries the most risk and why, then finish with a two-line summary that
states the combined total." FridayWeaver answered it itself: no deep model ran,
and in one run in three it added the right amounts up wrong (3,413.05 for
3,513.05). The plan leases a deep-thinking model (Bonsai 2.5 27B) for exactly
this, but only a conversation bound to that model ever took the lease.

Synthetic models and a fake arbiter only.
"""
from __future__ import annotations

import pytest

from agent_friday.services import heavy_turn, model_router, residency_arbiter
from agent_friday.services.turn_context import TURN_CONTEXT_CLOSE, TURN_CONTEXT_OPEN


class FakeArbiter:
    def __init__(self, grant_ok=True, leased=True):
        self.plan = {"seats": {
            "interactive_brain": {"model_id": "fixture-brain", "status": "pinned", "device": "gpu:0"},
            "heavy_hitter": {"model_id": "fixture-deep", "status": "leased" if leased else "pinned",
                             "device": "gpu:0"},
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


def _turn(words, context=""):
    head = (TURN_CONTEXT_OPEN + "\n" + context + "\n" + TURN_CONTEXT_CLOSE + "\n\n") if context else ""
    return [{"role": "user", "content": "find my invoices"},
            {"role": "assistant", "content": "I read three invoices."},
            {"role": "user", "content": head + words}]


ASKS = [
    "Now think deeply about which of those three invoices carries the most risk and why.",
    "Think hard about this before you answer.",
    "Please think it through carefully: which plan is cheaper?",
    "Use deep thinking for this one.",
    "Reason carefully about the trade-offs.",
]
DOES_NOT_ASK = [
    "Which of those invoices is the largest?",
    "No need to think deeply, just list them.",
    "Don't think too hard about it, a rough answer is fine.",
    "I think the deep end of the pool is closed.",
]


@pytest.fixture
def arb(monkeypatch):
    a = FakeArbiter()
    monkeypatch.setattr(residency_arbiter, "get_arbiter", lambda: a)
    monkeypatch.setattr(residency_arbiter, "owned_provider", lambda m: None)
    return a


@pytest.mark.parametrize("words", ASKS)
def test_the_owner_asking_to_think_deeply_names_the_deep_model(arb, words):
    assert heavy_turn.deep_step_model(_turn(words), "fixture-brain") == "fixture-deep"


@pytest.mark.parametrize("words", DOES_NOT_ASK)
def test_other_words_keep_the_turn_on_the_brain(arb, words):
    assert heavy_turn.deep_step_model(_turn(words), "fixture-brain") is None


def test_only_the_owners_own_words_count_not_friday_context(arb):
    convo = _turn("Which invoice is the largest?", context="== WIKI\nthink deeply about risk")
    assert heavy_turn.deep_step_model(convo, "fixture-brain") is None


def test_an_earlier_turn_asking_does_not_carry_over(arb):
    convo = _turn("Thanks. Now list them by date.")
    convo.insert(1, {"role": "user", "content": "think deeply about the invoices"})
    assert heavy_turn.deep_step_model(convo, "fixture-brain") is None


def test_no_handoff_without_a_leased_deep_model(monkeypatch):
    a = FakeArbiter(leased=False)
    monkeypatch.setattr(residency_arbiter, "get_arbiter", lambda: a)
    assert heavy_turn.deep_step_model(_turn(ASKS[0]), "fixture-brain") is None
    monkeypatch.setattr(residency_arbiter, "get_arbiter", lambda: None)
    assert heavy_turn.deep_step_model(_turn(ASKS[0]), "fixture-brain") is None


def test_no_handoff_when_the_turn_is_already_on_the_deep_model(arb):
    assert heavy_turn.deep_step_model(_turn(ASKS[0]), "fixture-deep") is None


def _dispatch(monkeypatch, arb, words, **kw):
    served = {}

    def owned(m):  # the deep model has a server only while the lease is held
        if m == "fixture-deep":
            return {"base_url": "http://127.0.0.1:2/v1"} if arb.lease else None
        return {"base_url": "http://127.0.0.1:1/v1"}
    monkeypatch.setattr(residency_arbiter, "owned_provider", owned)

    def fake_openai(messages, **k):
        served.update(k)
        served["lease_held"] = arb.lease is not None
        return "answer", []
    monkeypatch.setattr(model_router, "_call_openai", fake_openai)
    body = model_router._call_ollama.__wrapped__
    out = body(_turn(words), model="fixture-brain", **kw)
    return out, served


def test_the_step_is_answered_by_the_deep_model_and_fw2_comes_back(monkeypatch, arb):
    out, served = _dispatch(monkeypatch, arb, ASKS[0])
    assert out == ("answer", [])
    assert served["model"] == "fixture-deep"
    assert served["provider"] == {"base_url": "http://127.0.0.1:2/v1"}
    assert served["lease_held"] is True
    assert ("grant", "heavy_turn", "heavy_hitter") in arb.calls
    assert arb.calls[-1] == ("release", "heavy_turn"), "FridayWeaver is put back when the step ends"
    assert arb.lease is None


def test_the_owner_sees_the_handoff(monkeypatch, arb):
    _, served = _dispatch(monkeypatch, arb, ASKS[0])
    label = served.get("orb_label") or ""
    assert "fixture-deep" in label and "deep" in label.lower()


def test_an_ordinary_turn_stays_on_the_brain_with_no_lease(monkeypatch, arb):
    _, served = _dispatch(monkeypatch, arb, DOES_NOT_ASK[0])
    assert served["model"] == "fixture-brain"
    assert arb.calls == []


def test_a_refused_lease_leaves_the_turn_on_the_brain_and_says_so(monkeypatch):
    a = FakeArbiter(grant_ok=False)
    monkeypatch.setattr(residency_arbiter, "get_arbiter", lambda: a)
    _, served = _dispatch(monkeypatch, a, ASKS[0])
    assert served["model"] == "fixture-brain", "the owner still gets an answer"
    assert "not enough VRAM" in (served.get("system") or ""), "and the answer can say why it was not deep"
    assert ("release", "heavy_turn") not in a.calls or a.lease is None


def test_a_pinned_provider_call_is_never_handed_off(monkeypatch, arb):
    """A caller that pins a provider (a scheduled task on an assigned seat) keeps it."""
    assert heavy_turn.deep_step_model(_turn(ASKS[0]), "fixture-brain", pinned=True) is None


def test_the_local_only_guards_judge_the_deep_model_before_any_lease(monkeypatch):
    """Critic MOBILE-PARITY 16:01 (#1255, non-blocking): the swap ran after
    _call_ollama's local-only cloud-tag guards, so they judged FridayWeaver,
    not the model that answers. Safe while the deep seat is always local; a
    cloud-relayed deep tag in Local only mode must be refused before a lease."""
    from agent_friday.services import local_only_guard
    a = FakeArbiter()
    a.plan["seats"]["heavy_hitter"]["model_id"] = "fixture-deep:cloud"
    monkeypatch.setattr(residency_arbiter, "get_arbiter", lambda: a)
    monkeypatch.setattr(residency_arbiter, "owned_provider", lambda m: {"base_url": "http://127.0.0.1:1/v1"})
    monkeypatch.setattr(local_only_guard, "routing_mode", lambda: "local_only")
    monkeypatch.setattr(model_router, "_call_openai", lambda *a, **k: ("answer", []))
    with pytest.raises(local_only_guard.CloudRefused, match="fixture-deep:cloud"):
        model_router._call_ollama.__wrapped__(_turn(ASKS[0]), model="fixture-brain")
    assert a.calls == [], "nothing was leased or parked"
