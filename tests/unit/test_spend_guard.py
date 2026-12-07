"""The hard spending cap must actually stop spend -- proven by driving REAL
recorded spend past the threshold through cost_meter's own DB and asserting
the real cloud choke points refuse the next call.

A spending limit that reports itself as set and stops nothing is a placebo.
So the test proves the stop actually stops: it drives real spend past the
threshold and asserts the work halts, not merely that a flag flipped.

Two caps: the alert cap (default, unchanged, never blocks) and the hard
stop (opt-in, blocks cloud, never local). Both are asserted here so a
future change cannot quietly turn the alert cap into a stop or the stop
into an alert.
"""
from __future__ import annotations

import json

import pytest

from agent_friday.services import cost_meter as cm
from agent_friday.services import spend_guard as sg


@pytest.fixture(autouse=True)
def _fresh(friday_dir, monkeypatch):
    cm.reset_for_tests()
    if cm.DB_PATH.exists():
        cm.DB_PATH.unlink()
    cm.reset_for_tests()
    sg.reset_for_tests()
    monkeypatch.setattr(sg, "HALT_LOG", friday_dir / "spend_halts.jsonl")
    if sg.HALT_LOG.exists():
        sg.HALT_LOG.unlink()          # the test home is shared across tests
    pushed = []
    import agent_friday.notifications_engine as ne
    monkeypatch.setattr(ne, "push", lambda **kw: pushed.append(kw) or kw)
    # cost_meter's own alert path reads a different engine handle; silence it.
    monkeypatch.setattr(cm, "_push_budget_alert", lambda *a, **k: None)
    yield pushed
    cm.reset_for_tests()


def _settings(monkeypatch, **cost_budget):
    monkeypatch.setattr(cm, "_load_settings", lambda: {"cost_budget": cost_budget})


def _spend(usd: float, **attr):
    """Record a real cloud call with an authoritative cost into costs.db."""
    cm.record("anthropic", "claude-sonnet-5", 100, 50, cost_usd=usd, **attr)


# ── the stop actually stops ──────────────────────────────────────────────────

def test_real_spend_past_hard_cap_halts_the_next_cloud_call(monkeypatch, _fresh):
    from agent_friday.services import model_router as mr
    _settings(monkeypatch, hard_stop_monthly=1.0, hard_stop_monthly_enabled=True)

    _spend(0.60)
    # Below the cap: the real router choke point lets a cloud call through
    # to the gate (we stop it there by stubbing the gate itself).
    import agent_friday.services.egress_gate as eg
    monkeypatch.setattr(eg, "gate_operational", lambda: True)
    monkeypatch.setattr(eg, "seal_outbound", lambda payload, provider, **k: payload)
    assert mr._seal_or_block({"messages": []}, "anthropic") == {"messages": []}
    assert sg.tripped() is None

    _spend(0.60)   # 1.20 total -- crosses the $1.00 cap
    with pytest.raises(sg.SpendCapReached) as ei:
        mr._seal_or_block({"messages": []}, "anthropic")
    msg = str(ei.value)
    assert "$1.20" in msg and "$1.00" in msg and "a month" in msg
    assert "raise the cap" in msg and "Models on this computer keep working" in msg

    # Loud: the trip notification fired at the crossing (from record()),
    # and the halt itself is both notified and written to the ledger.
    titles = [p["title"] for p in _fresh]
    assert any("Spending cap reached: paid cloud work is paused" in t for t in titles), titles
    assert any("Paused by your spending cap" in t for t in titles), titles
    trip = next(p for p in _fresh if "Spending cap reached" in p["title"])
    assert trip["priority"] == "high" and "$1.20" in trip["body"] and "$1.00" in trip["body"]
    rows = [json.loads(l) for l in sg.HALT_LOG.read_text(encoding="utf-8").splitlines()]
    assert rows and rows[-1]["spend"] == 1.2 and rows[-1]["limit"] == 1.0
    assert "anthropic model call" in rows[-1]["what"]


def test_alert_only_cap_never_halts(monkeypatch, _fresh):
    """The default cap is the alert cap: it warns and work continues."""
    _settings(monkeypatch, monthly=1.0, monthly_enabled=True)
    _spend(5.00)
    sg.check("anthropic", what="a chat turn")          # no raise
    assert sg.tripped() is None
    assert not sg.HALT_LOG.exists()


def test_hard_stop_is_off_when_no_cap_is_stored(monkeypatch):
    """A cost_budget with no hard-stop keys is no cap. A new install stores the
    daily cap on (north-star A17); an older install that never set one keeps
    none (tests/unit/test_daily_spending_cap_on.py)."""
    _settings(monkeypatch)
    _spend(1000.0)
    sg.check("anthropic")
    assert sg.enabled() is False


def test_local_provider_is_never_halted(monkeypatch):
    _settings(monkeypatch, hard_stop_monthly=1.0, hard_stop_monthly_enabled=True)
    _spend(5.00)
    assert sg.tripped() is not None
    sg.check("ollama", what="a local call")             # no raise
    with pytest.raises(sg.SpendCapReached):
        sg.check("openai", what="a cloud call")


def test_switching_the_stop_off_resumes_cloud_work(monkeypatch):
    _settings(monkeypatch, hard_stop_daily=1.0, hard_stop_daily_enabled=True)
    _spend(2.00)
    with pytest.raises(sg.SpendCapReached):
        sg.check("anthropic")
    _settings(monkeypatch, hard_stop_daily=1.0, hard_stop_daily_enabled=False)
    sg.check("anthropic")                               # resumes
    _settings(monkeypatch, hard_stop_daily=3.0, hard_stop_daily_enabled=True)
    sg.check("anthropic")                               # raised cap resumes too


# ── the other choke points ───────────────────────────────────────────────────

def test_creative_generation_is_halted_with_a_legible_envelope(monkeypatch):
    from agent_friday.services import creative_engine as ce
    _settings(monkeypatch, hard_stop_monthly=1.0, hard_stop_monthly_enabled=True)
    _spend(1.50)
    out = ce.generate_image("a lighthouse at dusk")
    assert out["status"] == "blocked" and out.get("spend_cap") is True
    assert "Paused by your spending cap" in out["reason"] and "image generation" in out["reason"]
    out = ce.generate_video("a lighthouse at dusk")
    assert out["status"] == "blocked" and "video generation" in out["reason"]


def test_firecrawl_is_halted_before_the_wire(monkeypatch):
    import requests
    from agent_friday.services import firecrawl as fc
    _settings(monkeypatch, hard_stop_monthly=1.0, hard_stop_monthly_enabled=True)
    _spend(1.50)
    monkeypatch.setattr(fc, "key_stand_in", lambda: "fake-firecrawl-key")  # pragma: allowlist secret
    monkeypatch.setattr(requests, "post", lambda *a, **k: (_ for _ in ()).throw(AssertionError("wire touched")))
    out = fc.search("weather in Denver")
    assert out["ok"] is False and "Paused by your spending cap" in out["error"]


# ── boundary rules ───────────────────────────────────────────────────────────

def test_scheduled_job_halt_is_attributed_and_notified_separately(monkeypatch, _fresh):
    """Rule 3: a 3am scheduled run fails fast at the guard, costs nothing,
    and gets its own notification naming the schedule."""
    _settings(monkeypatch, hard_stop_monthly=1.0, hard_stop_monthly_enabled=True)
    _spend(1.50)
    cm.push_attribution(schedule_id="job-intel", workspace="career")
    try:
        with pytest.raises(sg.SpendCapReached) as ei:
            sg.check("anthropic", what="anthropic model call")
    finally:
        cm.pop_attribution()
    assert "scheduled job 'job-intel'" in str(ei.value)
    halt = [p for p in _fresh if p["title"].startswith("Paused by your spending cap:")]
    assert halt and "job-intel" in halt[-1]["body"]
    assert halt[-1]["dedupe_key"].endswith(":job-intel")
    # And it spent nothing: the rolling total is unchanged by the refusal.
    assert cm._rolling_spend()[1] == 1.5


def test_halt_notification_is_once_per_thing_per_period(monkeypatch, _fresh):
    _settings(monkeypatch, hard_stop_monthly=1.0, hard_stop_monthly_enabled=True)
    _spend(1.50)
    for _ in range(3):
        with pytest.raises(sg.SpendCapReached):
            sg.check("anthropic", what="anthropic model call")
    halts = [p for p in _fresh if p["title"].startswith("Paused by your spending cap:")]
    assert len(halts) == 1
    rows = sg.HALT_LOG.read_text(encoding="utf-8").splitlines()
    assert len(rows) == 3, "every refusal is in the ledger even when the notification is deduped"


def test_status_reports_tripped_and_recent_halts(monkeypatch):
    _settings(monkeypatch, hard_stop_monthly=1.0, hard_stop_monthly_enabled=True)
    _spend(1.50)
    with pytest.raises(sg.SpendCapReached):
        sg.check("anthropic", what="anthropic model call")
    st = sg.status()
    assert st["enabled"] is True
    assert st["tripped"]["period"] == "monthly" and st["tripped"]["spend"] == 1.5
    assert st["recent_halts"][0]["what"].startswith("anthropic model call")
    assert "raise the cap" in st["resume"]


def test_guard_failure_does_not_halt_everything(monkeypatch):
    """A broken guard falls back to the alert cap, loudly, rather than
    becoming a stop nobody set."""
    _settings(monkeypatch, hard_stop_monthly=1.0, hard_stop_monthly_enabled=True)
    monkeypatch.setattr(cm, "_rolling_spend", lambda: (_ for _ in ()).throw(OSError("db locked")))
    sg.check("anthropic")                               # no raise


def test_budget_settings_round_trip_the_hard_stop_keys(monkeypatch):
    saved = {}
    from agent_friday import core
    monkeypatch.setattr(core, "_load_settings_raw", lambda: {"cost_budget": {"monthly": 50.0}})
    monkeypatch.setattr(core, "_save_settings", lambda patch: saved.update(patch))
    monkeypatch.setattr(cm, "_load_settings",
                        lambda: {"cost_budget": saved.get("cost_budget", {})})
    b = cm.set_budget({"hard_stop_monthly": 20, "hard_stop_monthly_enabled": True})
    assert saved["cost_budget"]["hard_stop_monthly"] == 20
    assert saved["cost_budget"]["monthly"] == 50.0, "the alert cap is untouched"
    assert b["hard_stop_monthly_enabled"] is True


# ── a daily cap for each provider (NS-12.9-4) ────────────────────────────────

def _provider_caps(monkeypatch, caps, **cost_budget):
    monkeypatch.setattr(cm, "_load_settings",
                        lambda: {"cost_budget": cost_budget, "spending_caps": {"provider_daily": caps}})


def _spend_with(provider: str, usd: float):
    cm.record(provider, "sample-model", 100, 50, cost_usd=usd)


def test_a_provider_over_its_own_cap_is_refused_while_others_run(monkeypatch):
    _provider_caps(monkeypatch, {"google": 0.50})
    _spend_with("gemini", 0.30)
    _spend_with("google-gemini", 0.25)          # both are Google: 0.55 of its 0.50
    _spend_with("anthropic", 5.00)              # another provider's spend never counts against Google
    with pytest.raises(sg.SpendCapReached):
        sg.check("gemini", what="a Gemini Live voice session")
    with pytest.raises(sg.SpendCapReached):
        sg.check("google-gemini", what="google-gemini model call", model="gemini-2.5-pro")
    sg.check("anthropic", what="anthropic model call")       # no cap of its own, global cap off
    sg.check("openai", what="OpenAI voice")


def test_provider_caps_ship_off(monkeypatch):
    from agent_friday.core import DEFAULT_SETTINGS
    from agent_friday.services import spending_caps as sc
    assert sc.provider_daily_caps(DEFAULT_SETTINGS) == {}
    assert sc.provider_daily_caps({}) == {}
    monkeypatch.setattr(cm, "_load_settings", lambda: dict(DEFAULT_SETTINGS))
    _spend_with("gemini", 500.0)
    _spend_with("openai", 500.0)
    sg.check("gemini", what="x")                                 # nothing per provider is on by default
    sg.check("openai", what="x")


def test_local_providers_ignore_provider_caps(monkeypatch):
    _provider_caps(monkeypatch, {"ollama-local": 0.01, "local-comfyui": 0.01, "llama-cpp-local": 0.01})
    for p in ("ollama-local", "local-comfyui", "llama-cpp-local"):
        _spend_with(p, 1.0)
        sg.check(p, what="a local call")                         # never raises: local work costs nothing


def test_the_halt_card_names_the_provider(monkeypatch, _fresh):
    _provider_caps(monkeypatch, {"kie": 1.00})
    _spend_with("kie", 1.20)
    with pytest.raises(sg.SpendCapReached) as ei:
        sg.check("kie", what="image generation")
    msg = str(ei.value)
    assert "for Kie" in msg and "$1.20" in msg and "$1.00" in msg and "a day" in msg
    assert "Models on this computer keep working" in msg
    card = next(p for p in _fresh if p["title"].startswith("Paused by your spending cap"))
    assert "for Kie" in card["body"] and card["actions"] == sg.CAP_ACTIONS
    rows = sg.recent_halts()
    assert rows and rows[0]["provider_family"] == "kie" and rows[0]["period"] == "daily"


def test_caller_names_map_to_one_provider_family():
    from agent_friday.services import spending_caps as sc
    want = {
        # the direct callers of spend_guard.check
        "twilio": "twilio", "gemini": "google", "firecrawl": "firecrawl", "openai": "openai",
        # model_router / egress_gate pass the registry name, the same name cost_meter records spend under
        "anthropic": "anthropic", "google-gemini": "google", "openrouter": "openrouter", "groq": "groq",
        "together": "together", "fireworks": "fireworks", "mistral": "mistral", "deepseek": "deepseek",
        "xai": "xai", "perplexity": "perplexity", "cohere": "cohere", "huggingface": "huggingface",
        # creative backends, and the other metered names
        "kie": "kie", "higgsfield": "higgsfield", "elevenlabs": "elevenlabs", "brave": "brave",
        # spelling a caller might use for the same family
        "Google": "google", "GEMINI": "google", " openai ": "openai", "kie.ai": "kie",
    }
    for name, family in want.items():
        assert sc.provider_family(name) == family, name
    # creative-cloud names no one provider: its backend is checked when it is chosen
    assert sc.provider_family("creative-cloud") is None
    assert sc.provider_family("") is None and sc.provider_family(None) is None
    # every family has a plain label to show and say
    assert all(sc.family_label(f) for f in set(want.values()))


def test_a_creative_backend_over_its_cap_is_refused_when_it_is_chosen(monkeypatch):
    from agent_friday.services import creative_engine as ce
    _provider_caps(monkeypatch, {"kie": 0.10})
    _spend_with("kie", 0.20)
    assert ce._spend_cap_halt("image generation") is None                # the entry check: no family yet
    halted = ce._spend_cap_halt("image generation", provider="kie")
    assert halted and halted["status"] == "blocked" and halted["spend_cap"] is True
    assert ce._spend_cap_halt("image generation", provider="higgsfield") is None


def test_a_bad_cap_figure_is_no_cap(monkeypatch):
    from agent_friday.services import spending_caps as sc
    assert sc.provider_daily_caps({"spending_caps": {"provider_daily": {
        "google": "two", "kie": -1, "openai": 0, "anthropic": 1.5, "nonsense!": 1, 3: 4}}}) == {"anthropic": 1.5}
    assert sc.provider_daily_caps({"spending_caps": {"provider_daily": ["google"]}}) == {}


def test_status_lists_each_provider_cap_with_todays_spend(monkeypatch):
    _provider_caps(monkeypatch, {"google": 1.00, "kie": 0.50})
    _spend_with("gemini", 0.40)
    _spend_with("kie", 0.60)
    rows = {r["family"]: r for r in sg.status()["provider_caps"]}
    assert rows["google"]["spent_today"] == pytest.approx(0.40) and rows["google"]["tripped"] is False
    assert rows["kie"]["tripped"] is True and rows["kie"]["label"] == "Kie"


def test_a_provider_cap_counts_only_today(monkeypatch):
    """Today is since local midnight: yesterday's spend never counts, so a provider stopped yesterday runs today."""
    import time as _time
    _provider_caps(monkeypatch, {"kie": 1.00})
    _spend_with("kie", 2.00)
    cm.flush()
    conn = cm._conn()
    with cm._CONN_LOCK:
        conn.execute("UPDATE cost_calls SET ts = ? WHERE provider = 'kie'", (_time.time() - 86400 * 1.5,))
        conn.commit()
    _spend_with("kie", 0.20)
    assert sg.family_spend_today("kie") == pytest.approx(0.20)
    sg.check("kie", what="image generation")                    # over yesterday, under today: it runs
    _spend_with("kie", 0.90)
    with pytest.raises(sg.SpendCapReached):
        sg.check("kie", what="image generation")


def test_higgsfield_is_refused_only_while_its_spend_is_unmetered():
    """A provider whose spend never reaches the cost meter cannot be capped: its spend always reads $0. Higgsfield
    is refused for that reason, and this fails the day its generations are metered, so the refusal comes off then."""
    from pathlib import Path
    from agent_friday.services import spending_caps as sc
    src = (Path(sc.__file__).parent / "higgsfield_generate.py").read_text(encoding="utf-8")
    metered = "cost_meter" in src or "_cm.record" in src
    assert ("higgsfield" in sc.NOT_CAPPABLE) is (not metered)


def test_spelling_with_spaces_or_underscores_finds_the_family():
    from agent_friday.services import spending_caps as sc
    assert sc.provider_family("google_gemini") == "google" and sc.provider_family("Google Gemini") == "google"
    assert sc.provider_family("kie_ai") == "kie"
