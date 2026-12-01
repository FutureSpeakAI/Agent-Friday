"""GET/POST /api/sovereignty-setup (NS-37.9-2, NS-37.9-7): marks need the owner's press on this PC."""
import json

import pytest


@pytest.fixture()
def client(tmp_path, monkeypatch):
    from agent_friday.services import sovereignty_setup as ss
    monkeypatch.setattr(ss, "FRIDAY_DIR", tmp_path, raising=False)
    monkeypatch.setattr(ss, "applies", lambda fresh=None: True)
    monkeypatch.setattr(ss, "READERS", {k: (lambda: {"state": "to_do", "detail": "x"}) for k in ss.STEP_ORDER})
    from flask import Flask
    from agent_friday.routes import sovereignty_setup as route
    app = Flask(__name__)
    app.register_blueprint(route.sovereignty_setup_bp)
    app.config["LOGIN_DISABLED"] = True
    return app.test_client(), route


def test_the_setup_lists_its_steps(client):
    c, _route = client
    d = json.loads(c.get("/api/sovereignty-setup").data)
    assert d["status"] == "ok" and d["applies"] is True
    assert [s["id"] for s in d["steps"]][0] == "encryption"


def test_autonomy_changes_need_a_screen_press(client, monkeypatch):
    c, route = client
    from agent_friday.services import sovereignty_setup as ss
    monkeypatch.setattr(route, "_press_here", lambda: False)
    r = c.post("/api/sovereignty-setup", json={"step": "autonomy", "mark": "done"})
    assert r.status_code == 403
    assert ss._marks() == {}
    monkeypatch.setattr(route, "_press_here", lambda: True)
    r = c.post("/api/sovereignty-setup", json={"step": "autonomy", "mark": "done"})
    assert r.status_code == 200
    assert ss._marks()["autonomy"]["mark"] == "done"


def test_a_mark_friday_checks_herself_is_refused(client, monkeypatch):
    c, route = client
    monkeypatch.setattr(route, "_press_here", lambda: True)
    r = c.post("/api/sovereignty-setup", json={"step": "backup", "mark": "done"})
    assert r.status_code == 409
    assert "checks this step herself" in json.loads(r.data)["error"]
