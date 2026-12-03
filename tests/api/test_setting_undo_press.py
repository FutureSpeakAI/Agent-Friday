"""POST /api/settings/changes/<id>/undo (NS-44.2-2, PF-28): the Undo that would turn a power back on needs the
owner's press on Friday's own page on this PC; a preference's Undo does not."""
from __future__ import annotations

from agent_friday.services import setting_proposals as sp


def _press():
    from agent_friday.core import _current_api_token
    return {"Sec-Fetch-Site": "same-origin", "Origin": "http://localhost",
            "X-Friday-Token": _current_api_token(),
            "X-Friday-Desk": __import__("agent_friday.services.desk_press", fromlist=["x"])._KEY}


def test_the_undo_that_turns_a_power_back_on_needs_a_press(client, tmp_path, monkeypatch):
    monkeypatch.setattr(sp, "_store", lambda: tmp_path / "setting_changes.json")
    saved = []
    monkeypatch.setattr("agent_friday.core._save_settings", lambda d: saved.append(d))
    row = sp.record_change("live_laya", label="Laya acting on her own during cloud calls", old="on", new="off",
                           snapshot={"voice_live_reflex": "on"}, by="Friday, on your words", power_off=True)
    r = client.post("/api/settings/changes/%s/undo" % row["id"])
    assert r.status_code == 403 and r.get_json()["error"] == "desk_proof_required"
    r = client.post("/api/settings/changes/%s/undo" % row["id"], headers=_press(),
                    environ_base={"REMOTE_ADDR": "203.0.113.7"})
    assert r.status_code in (401, 403), "a press from another machine is not a press on this PC"
    assert saved == [], "nothing was turned back on"
    r = client.post("/api/settings/changes/%s/undo" % row["id"], headers=_press())
    assert r.status_code == 200, r.get_json()
    assert saved == [{"voice_live_reflex": "on"}]


def test_a_preference_undo_needs_no_press(client, tmp_path, monkeypatch):
    monkeypatch.setattr(sp, "_store", lambda: tmp_path / "setting_changes.json")
    saved = []
    monkeypatch.setattr("agent_friday.core._save_settings", lambda d: saved.append(d))
    row = sp.record_change("big_mode", label="big mode", old="off", new="on", snapshot={"big_mode": False},
                           by="Friday, by a proposal you accepted")
    assert client.post("/api/settings/changes/%s/undo" % row["id"]).status_code == 200
    assert saved == [{"big_mode": False}]
