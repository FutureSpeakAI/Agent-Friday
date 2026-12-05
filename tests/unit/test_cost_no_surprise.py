"""NS-12.9-7, the no-surprise rule: a cloud model call whose cost cannot be estimated is blocked when the rule is on.

Before: a cloud model with no known rate metered as $0 (an unknown id) or NULL (UNPRICED_MODELS), so the spending
cap could not see it and nothing stopped it. Now services/cost_estimate.estimable(provider, model) says whether a
call's cost can be known (local: free; a priced model: known; an unpriced model or an unknown cloud rate: not), and
spend_guard.check, the choke point every paid model call passes, refuses an unknown-cost cloud call in plain words
when cost_budget.no_surprise_enabled is on, with one notification per model per day. The rule ships OFF (it changes
what Friday will do; the default is the owner's call). Synthetic model ids only.
"""
from __future__ import annotations

import pytest

from agent_friday.services import cost_meter as cm
from agent_friday.services import spend_guard as sg

UNKNOWN = "acme-labs/brand-new-model-9"


@pytest.fixture(autouse=True)
def _fresh(friday_dir, monkeypatch):
    cm.reset_for_tests()
    sg.reset_for_tests()
    try:
        from agent_friday.services import cost_estimate
        cost_estimate.reset_for_tests()
    except ImportError:
        pass
    monkeypatch.setattr(sg, "HALT_LOG", friday_dir / "spend_halts.jsonl")
    pushed = []
    import agent_friday.notifications_engine as ne
    monkeypatch.setattr(ne, "push", lambda **kw: pushed.append(kw) or kw)
    monkeypatch.setattr(cm, "_push_budget_alert", lambda *a, **k: None)
    yield pushed
    cm.reset_for_tests()
    sg.reset_for_tests()


def _rule(monkeypatch, on: bool):
    monkeypatch.setattr(cm, "_load_settings", lambda: {"cost_budget": {"no_surprise_enabled": on}})


def test_what_can_be_estimated():
    from agent_friday.services import cost_estimate as ce
    assert ce.estimable("anthropic", "claude-sonnet-5") == (True, "priced")
    assert ce.estimable("deepseek", "deepseek-chat") == (False, "unpriced")
    assert ce.estimable("openrouter", UNKNOWN) == (False, "unknown_rate")
    assert ce.estimable("ollama", "gemma4:latest")[0] is True


def test_the_rule_ships_off_and_is_a_budget_setting(monkeypatch):
    monkeypatch.setattr(cm, "_load_settings", lambda: {})
    assert cm.get_budget()["no_surprise_enabled"] is False
    assert "no_surprise_enabled" in cm.BUDGET_KEYS
    sg.check("openrouter", what="a model call", model=UNKNOWN)     # off: allowed, as before


def test_with_the_rule_on_an_unknown_cost_cloud_call_is_refused_in_plain_words(monkeypatch, _fresh):
    from agent_friday.services import cost_estimate as ce
    from agent_friday.user_errors import UserFacingError
    _rule(monkeypatch, True)
    with pytest.raises(ce.CostUnknown) as ei:
        sg.check("openrouter", what="a model call", model=UNKNOWN)
    assert isinstance(ei.value, UserFacingError) and isinstance(ei.value, RuntimeError)
    msg = str(ei.value)
    assert UNKNOWN in msg and "Settings > Spending" in msg and "cost" in msg.lower()
    with pytest.raises(ce.CostUnknown):
        sg.check("deepseek", what="a model call", model="deepseek-chat")
    # once a day per model, not once a call
    assert [p["dedupe_key"].split(":")[1] for p in _fresh].count(UNKNOWN) == 1
    with pytest.raises(ce.CostUnknown):
        sg.check("openrouter", what="a model call", model=UNKNOWN)
    assert [p["dedupe_key"].split(":")[1] for p in _fresh].count(UNKNOWN) == 1


def test_with_the_rule_on_priced_local_and_non_model_calls_still_go(monkeypatch):
    _rule(monkeypatch, True)
    sg.check("anthropic", what="a model call", model="claude-sonnet-5")
    sg.check("ollama", what="a model call", model="gemma4:latest")
    sg.check("firecrawl", what="a Firecrawl scrape call")           # priced by its own meter, no model id


def test_the_router_choke_point_refuses_it(monkeypatch):
    from agent_friday.services import cost_estimate as ce
    from agent_friday.services import model_router as mr
    import agent_friday.services.egress_gate as eg
    monkeypatch.setattr(eg, "gate_operational", lambda: True)
    monkeypatch.setattr(eg, "seal_outbound", lambda payload, provider, **k: payload)
    _rule(monkeypatch, True)
    with pytest.raises(ce.CostUnknown):
        mr._seal_or_block({"messages": []}, "openrouter", UNKNOWN)
    assert mr._seal_or_block({"messages": []}, "anthropic", "claude-sonnet-5") == {"messages": []}
