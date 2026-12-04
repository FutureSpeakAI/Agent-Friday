"""/api/v1 slice 4: Idempotency-Key on the v1 writes speaks v1 (NS-31.1-3, NS-31.1-4).

Idempotency-Key already covers every /api/ write (services/idempotency, BD-11a), /api/v1 included. Before this
slice its refusals on a v1 route came back in the old shape ({"status": "error", "code"}) that the v1 contract
does not declare, and the contract said nothing about the header. Now, on /api/v1 only: a bad key, a key still
running or already used, and a key reused for a different request answer {"error": {"code", "message"}}; a replay
carries Friday-API-Version like any v1 answer; and the contract names the header, the replay marker and those codes
on each write route. The /api routes keep their shapes. Synthetic titles only.
"""
from __future__ import annotations

import pytest

from agent_friday.services import conversations as convs

KEY = {"Idempotency-Key": "v1-retry-0001-abcdef"}
IDEM_CODES = {"bad_idempotency_key", "idempotency_in_progress", "idempotency_used", "idempotency_key_reused",
              "idempotency_may_have_run"}


@pytest.fixture()
def store(tmp_path, monkeypatch):
    from agent_friday.services import idempotency, swr_cache
    swr_cache.invalidate("conversations:live-seats")
    monkeypatch.setattr(convs, "_root", lambda: tmp_path / "conversations")
    idempotency.reset_for_tests()
    yield convs
    idempotency.reset_for_tests()


def _v1_error(r, status, code):
    from agent_friday.routes import api_v1
    assert r.status_code == status, (r.status_code, r.get_json())
    body = r.get_json()
    assert api_v1.ERROR.check(body) == [], body
    assert body["error"]["code"] == code
    assert r.headers.get("Friday-API-Version") == "1"


def test_a_retried_v1_write_runs_once_and_its_replay_is_a_v1_answer(client, store):
    r1 = client.post("/api/v1/conversations", json={"title": "Harbour"}, headers=KEY)
    r2 = client.post("/api/v1/conversations", json={"title": "Harbour"}, headers=KEY)
    assert r1.status_code == r2.status_code == 201
    assert r2.get_json() == r1.get_json()
    assert r2.headers.get("Idempotent-Replayed") == "true"
    assert r2.headers.get("Friday-API-Version") == "1"
    assert [c["title"] for c in store.list_all()].count("Harbour") == 1


def test_a_key_reused_for_another_v1_request_is_a_typed_422(client, store):
    client.post("/api/v1/conversations", json={"title": "Harbour"}, headers=KEY)
    r = client.post("/api/v1/conversations", json={"title": "Ferry"}, headers=KEY)
    _v1_error(r, 422, "idempotency_key_reused")
    assert "Ferry" not in [c["title"] for c in store.list_all()]


def test_a_bad_key_on_v1_is_a_typed_400(client, store):
    r = client.post("/api/v1/conversations", json={"title": "Harbour"}, headers={"Idempotency-Key": "short"})
    _v1_error(r, 400, "bad_idempotency_key")
    assert store.list_all() == []


def test_a_key_still_running_on_v1_is_a_typed_409(client, store, monkeypatch):
    from agent_friday.services import idempotency
    monkeypatch.setattr(idempotency, "begin", lambda *a, **k: ("running", None))
    r = client.post("/api/v1/conversations", json={"title": "Harbour"}, headers=KEY)
    _v1_error(r, 409, "idempotency_in_progress")
    assert store.list_all() == []


def test_the_api_routes_keep_their_idempotency_shapes(client, store):
    r = client.post("/api/conversations", json={"title": "v0"}, headers={"Idempotency-Key": "short"})
    assert r.status_code == 400
    assert r.get_json()["status"] == "error" and r.get_json()["code"] == "bad_idempotency_key"
    assert "Friday-API-Version" not in r.headers


def test_the_contract_declares_idempotency_on_every_write(client):
    c = client.get("/api/v1").get_json()
    idem = c["idempotency"]
    assert idem["header"] == "Idempotency-Key" and idem["replayed_header"] == "Idempotent-Replayed"
    assert set(idem["errors"]) == IDEM_CODES
    assert idem["errors"]["idempotency_key_reused"] == 422 and idem["errors"]["bad_idempotency_key"] == 400
    assert idem["kept_s"] == 24 * 3600
    for r in c["routes"]:
        if r["method"] == "GET":
            assert r["idempotent"] is False and not IDEM_CODES & set(r["errors"]), r["path"]
        else:
            assert r["idempotent"] is True, r["path"]
            assert IDEM_CODES <= set(r["errors"]), r["path"]
