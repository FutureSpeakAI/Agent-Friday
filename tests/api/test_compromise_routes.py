"""The compromise state on the Doctor page (NS-26.25-2): read by anyone on Friday's page; confirm and clear only with
a press on Friday's own page, on this PC."""
from __future__ import annotations


def _press():
    from agent_friday.core import _current_api_token
    return {"Sec-Fetch-Site": "same-origin", "Origin": "http://localhost",
            "X-Friday-Token": _current_api_token(),
            "X-Friday-Desk": __import__("agent_friday.services.desk_press", fromlist=["x"])._KEY}


def test_confirm_and_clear_need_a_press_on_this_pc(client, monkeypatch):
    from agent_friday.services import authority, compromise
    authority._SEEN.clear()
    monkeypatch.setattr(compromise, "_ledger_break", lambda: "a break")
    monkeypatch.setattr(compromise, "_claws_mismatch", lambda: None)
    assert client.get("/api/security/compromise").get_json()["state"] == "suspected"
    assert client.post("/api/security/compromise/confirm", json={}).status_code == 403
    r = client.post("/api/security/compromise/confirm", json={}, headers=_press(),
                    environ_base={"REMOTE_ADDR": "203.0.113.7"})
    assert r.status_code in (401, 403)
    assert client.post("/api/security/compromise/clear", json={}).status_code == 403
    r = client.post("/api/security/compromise/clear", json={}, headers=_press())
    assert r.status_code == 200 and r.get_json()["state"] == "clear"


def test_the_doctor_page_has_the_controls():
    from pathlib import Path
    html = (Path(__file__).resolve().parents[2] / "static" / "doctor.html").read_text(encoding="utf-8")
    assert 'id="compromise"' in html and "/api/security/compromise" in html
    assert 'id="compromise-confirm"' in html and 'id="compromise-clear"' in html
