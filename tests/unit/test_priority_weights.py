"""The factors Friday weighs when she ranks Home's cards, with recommended weights the owner can change (NS-4.3-3).

Stephen's yes (2026-12-02 20:00): a simple page showing the factors Friday weighs when ranking (urgency, who it's from,
goals, and so on), with recommended defaults labelled; the owner can adjust the weights; voice can explain or reset
them; A2UI.

services/priority_weights: five factors, each scored 0 or 1 on a card (needs you, time, your goals, who it is from,
recent), each with a weight Off / Low / Normal / High (0-3) and a recommended weight. A card's priority is today's
priority plus (weight - recommended) * STEP for each factor it scores on, so at the recommended weights nothing moves.
The page is a desktop-only A2UI view (a2ui_workspaces "priorities") fed by a reviewed broker query; the weights are
changed by shell-owned Settings controls (A2UI never writes a setting). By voice, set_setting with the path
settings.home.priorities and no value explains them; "recommended" puts them back, on the usual setting card.
"""
import pytest

from agent_friday.services import priority_weights as pw


@pytest.fixture
def weights(monkeypatch):
    box = {}
    monkeypatch.setattr(pw, "_settings", lambda: {"priority_weights": dict(box)} if box else {})
    return box


def test_the_five_factors_and_their_recommended_weights():
    assert [f["id"] for f in pw.FACTORS] == ["needs_you", "time", "goals", "from_you", "recent"]
    assert pw.RECOMMENDED == {"needs_you": 3, "time": 3, "goals": 2, "from_you": 2, "recent": 1}
    assert pw.WORDS == ("Off", "Low", "Normal", "High")
    assert all(f["label"] and f["means"] for f in pw.FACTORS)


def test_the_weights_default_to_recommended_and_a_bad_value_falls_back(weights):
    assert pw.weights() == pw.RECOMMENDED
    weights.update({"recent": 3, "goals": "lots", "time": 9, "unknown": 2})
    w = pw.weights()
    assert w["recent"] == 3 and w["goals"] == 2 and w["time"] == 3 and "unknown" not in w


NOW = 1_000_000.0


def _row(**k):
    base = {"priority": 50, "state": "ready", "updated_at": NOW - 86400 * 3}
    base.update(k)
    return base


def test_at_the_recommended_weights_nothing_moves(weights):
    for kind, row, prefix in [("task", _row(priority=90, state="failed"), "auto"), ("goal", _row(priority=60), "auto"),
                              ("calendar", _row(priority=75, starts_at=NOW + 600), "track"),
                              ("project", _row(priority=45, updated_at=NOW - 60), "auto")]:
        assert pw.adjusted(kind, row, prefix=prefix, now=NOW) == row["priority"]


def test_raising_who_it_is_from_ranks_what_you_asked_to_track_higher(weights):
    weights.update({"from_you": 3})
    tracked = pw.adjusted("project", _row(), prefix="track", now=NOW)
    noticed = pw.adjusted("project", _row(), prefix="auto", now=NOW)
    assert tracked > noticed == 50


def test_turning_needs_you_off_lowers_a_failed_card(weights):
    weights.update({"needs_you": 0})
    assert pw.adjusted("task", _row(priority=90, state="failed"), prefix="auto", now=NOW) == 90 - 3 * pw.STEP
    assert pw.adjusted("task", _row(priority=80, state="running"), prefix="auto", now=NOW) == 80


def test_the_scores(weights):
    s = pw.scores("calendar", _row(starts_at=NOW + 3600, updated_at=NOW - 60, state="interrupted"),
                  prefix="track", now=NOW)
    assert s == {"needs_you": 1, "time": 1, "goals": 0, "from_you": 1, "recent": 1}
    assert pw.scores("goal", _row(), prefix="auto", now=NOW)["goals"] == 1


def test_home_cards_carry_the_adjusted_priority(weights, monkeypatch):
    from agent_friday.services import desktop_card_sources as dcs
    obs = {"project": {"kind": "project", "label": "Projects", "checked_at": NOW, "updated_at": NOW, "detail": "",
                       "records": {"p1": {"id": "p1", "title": "Harbour", "body": "", "priority": 45,
                                          "updated_at": NOW - 86400 * 3, "expires_at": None}}}}
    assert dcs.card_for("project", "p1", obs, prefix="track", now=NOW)["priority"] == 45
    weights.update({"from_you": 3})
    assert dcs.card_for("project", "p1", obs, prefix="track", now=NOW)["priority"] == 45 + pw.STEP


def test_explain_names_each_factor_its_weight_and_the_recommended_one(weights):
    weights.update({"recent": 3})
    text = pw.explain()
    for f in pw.FACTORS:
        assert f["label"] in text
    assert "High (recommended Low)" in text and "High (recommended)" in text


def test_by_voice_no_value_explains_and_recommended_raises_the_usual_card(weights, monkeypatch):
    from agent_friday.services import setting_proposals as sp
    said = sp.tool({"path": "settings.home.priorities"})
    assert said.startswith("PRIORITIES:") and "Needs you" in said
    held = []
    monkeypatch.setattr(sp, "hold", lambda tool, inp, **k: held.append((tool, k)) or "SETTING_NEEDS_YES: card")
    weights.update({"recent": 3})
    assert sp.tool({"path": "settings.home.priorities", "value": "recommended"}).startswith("SETTING_NEEDS_YES")
    assert held[0][0] == "priority_weights" and "recommended" in held[0][1]["new"]
    assert sp.CLASS_OF["priority_weights"] == "preference"


def test_the_cards_yes_puts_the_recommended_weights_back(weights, monkeypatch):
    from agent_friday.services import setting_proposals as sp
    saved = []
    monkeypatch.setattr("agent_friday.core._save_settings", lambda d: saved.append(d))
    monkeypatch.setattr(sp, "hold", lambda *a, **k: None)          # the approved card being carried out
    weights.update({"recent": 3})
    out = sp.tool({"path": "settings.home.priorities", "value": "recommended"})
    assert saved == [{"priority_weights": dict(pw.RECOMMENDED)}] and out.startswith("PRIORITIES_RESET")


def test_the_page_is_a_desktop_only_a2ui_view_fed_by_a_reviewed_query(weights):
    from agent_friday.services import a2ui_broker, a2ui_profile, a2ui_workspaces
    assert "priorities" in a2ui_workspaces.BUILTINS and "priorities" in a2ui_workspaces.DESKTOP_ONLY
    doc = a2ui_workspaces.BUILTINS["priorities"]()
    a2ui_profile.check(doc, a2ui_workspaces.ctx("priorities"))
    assert a2ui_broker.reads(doc) == frozenset({("priorities", "factors")})
    weights.update({"recent": 3})
    rows = a2ui_broker.resolve(doc, sensitivity="owner")["data"]["priorities"]["factors"]
    by = {r["factor"]: r for r in rows}
    assert set(by) == {f["label"] for f in pw.FACTORS}
    assert by["Recent"]["weight"] == "High" and by["Recent"]["recommended"] == "Low"
    assert by["Needs you"]["weight"] == "High" and by["Needs you"]["recommended"] == "High"


def test_the_settings_rows_are_in_both_ui_files():
    from pathlib import Path
    root = Path(__file__).resolve().parents[2]
    for f in ("ui_parts/app.html", "index.html"):
        text = (root / f).read_text(encoding="utf-8")
        assert "priority_weights" in text and "/liquid/priorities" in text and "(recommended)" in text, f
