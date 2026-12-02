"""GET/POST /api/sovereignty-setup (NS-37.9-2, NS-37.9-7): anyone on Friday's page can read the steps; every mark
needs the owner's press on Friday's own page, on this PC."""
from __future__ import annotations

import pytest


def _press():
    from agent_friday.core import _current_api_token
    return {"Sec-Fetch-Site": "same-origin", "Origin": "http://localhost",
            "X-Friday-Token": _current_api_token(),
            "X-Friday-Desk": __import__("agent_friday.services.desk_press", fromlist=["x"])._KEY}


@pytest.fixture()
def ss(tmp_path, monkeypatch):
    from agent_friday.services import sovereignty_setup as mod
    monkeypatch.setattr(mod, "FRIDAY_DIR", tmp_path, raising=False)
    monkeypatch.setattr(mod, "applies", lambda fresh=None: True)
    monkeypatch.setattr(mod, "READERS", {k: (lambda: {"state": "to_do", "detail": "x"}) for k in mod.STEP_ORDER})
    return mod


def test_the_setup_lists_its_steps(client, ss):
    d = client.get("/api/sovereignty-setup").get_json()
    assert d["status"] == "ok" and d["applies"] is True
    assert [s["id"] for s in d["steps"]] == list(ss.STEP_ORDER)


def test_autonomy_changes_need_a_screen_press(client, ss):
    assert client.post("/api/sovereignty-setup", json={"step": "autonomy", "mark": "done"}).status_code == 403
    r = client.post("/api/sovereignty-setup", json={"step": "autonomy", "mark": "done"}, headers=_press(),
                    environ_base={"REMOTE_ADDR": "203.0.113.7"})
    assert r.status_code in (401, 403), "a press from another machine is not a press on this PC"
    assert ss._marks() == {}
    r = client.post("/api/sovereignty-setup", json={"step": "autonomy", "mark": "done"}, headers=_press())
    assert r.status_code == 200
    assert ss._marks()["autonomy"]["mark"] == "done"
    steps = {s["id"]: s for s in r.get_json()["steps"]}
    assert steps["autonomy"]["state"] == "done"


def test_a_mark_friday_checks_herself_is_refused(client, ss):
    r = client.post("/api/sovereignty-setup", json={"step": "backup", "mark": "done"}, headers=_press())
    assert r.status_code == 409
    assert "checks this step herself" in r.get_json()["error"]
