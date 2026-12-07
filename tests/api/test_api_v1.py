"""/api/v1: a typed, versioned API alongside the existing /api routes, which do not change (NS-31.1-3).

Dispatch's ruling (12-02 16:55): add a typed, versioned /api/v1 alongside the existing routes, with no breaking
changes. Every v1 route declares its query and its response in services/api_types; GET /api/v1 serves that
contract; docs/api/v1.json is the checked-in copy and must match it. Every v1 answer carries Friday-API-Version: 1
and errors are typed ({"error": {"code", "message"}}). v1 sits under /api/, so the same sign-in rules apply.
"""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from agent_friday.services import conversations as convs

REPO = Path(__file__).resolve().parents[2]


@pytest.fixture()
def store(tmp_path, monkeypatch):
    from agent_friday.services import swr_cache
    swr_cache.invalidate("conversations:live-seats")
    monkeypatch.setattr(convs, "_root", lambda: tmp_path / "conversations")
    return convs


def _contract(client):
    r = client.get("/api/v1")
    assert r.status_code == 200
    return r.get_json()


def _route(contract, method, path):
    hits = [x for x in contract["routes"] if x["method"] == method and x["path"] == path]
    assert hits, "%s %s is not in the contract" % (method, path)
    return hits[0]


def _typed(client, method, path, resp):
    """The response matches the type its route declares."""
    from agent_friday.routes import api_v1
    errs = api_v1.check_response(method, path, resp.get_json())
    assert errs == [], errs


def test_the_index_serves_the_contract(client):
    c = _contract(client)
    assert c["version"] == 1 and c["base"] == "/api/v1"
    paths = {(r["method"], r["path"]) for r in c["routes"]}
    for want in [("GET", "/api/v1/health"), ("GET", "/api/v1/conversations"),
                 ("GET", "/api/v1/conversations/<cid>"), ("GET", "/api/v1/conversations/<cid>/messages"),
                 ("GET", "/api/v1/library/cards"), ("GET", "/api/v1/library/cards/<card_id>"),
                 ("GET", "/api/v1/settings/changes")]:
        assert want in paths, want
    for r in c["routes"]:
        assert r["response"]["type"] == "object" and "query" in r and "errors" in r, r["path"]


def test_every_v1_flask_route_is_in_the_contract(client):
    """A v1 route with no declared types cannot be added by accident."""
    from flask import current_app
    with client.application.app_context():
        rules = {(m, str(rule.rule)) for rule in current_app.url_map.iter_rules()
                 if str(rule.rule).startswith("/api/v1") for m in rule.methods if m in ("GET", "POST", "PATCH", "DELETE")}
    declared = {(r["method"], r["path"]) for r in _contract(client)["routes"]} | {("GET", "/api/v1")}
    assert rules == declared


def test_the_checked_in_contract_matches(client):
    on_disk = json.loads((REPO / "docs" / "api" / "v1.json").read_text(encoding="utf-8"))
    assert on_disk == _contract(client), "run: python scripts/api_v1_contract.py --write"


def test_every_v1_answer_says_its_version(client, store):
    for path in ("/api/v1", "/api/v1/health", "/api/v1/conversations", "/api/v1/conversations/nope"):
        assert client.get(path).headers.get("Friday-API-Version") == "1", path


def test_health(client):
    r = client.get("/api/v1/health")
    assert r.status_code == 200 and r.get_json()["version"] == 1
    _typed(client, "GET", "/api/v1/health", r)


def test_conversations_list_get_and_a_typed_404(client, store):
    cid = store.create(title="Harbour trip")["id"]
    r = client.get("/api/v1/conversations")
    assert r.status_code == 200
    _typed(client, "GET", "/api/v1/conversations", r)
    assert cid in [c["id"] for c in r.get_json()["conversations"]]
    r = client.get("/api/v1/conversations/%s" % cid)
    assert r.status_code == 200 and r.get_json()["conversation"]["title"] == "Harbour trip"
    _typed(client, "GET", "/api/v1/conversations/<cid>", r)
    r = client.get("/api/v1/conversations/conv-missing")
    assert r.status_code == 404 and r.get_json() == {"error": {"code": "not_found",
                                                               "message": "No such conversation."}}


def test_messages_are_typed_and_a_forgotten_turns_text_is_withheld(client, store, tmp_path, monkeypatch):
    from agent_friday.services import conversation_fts
    path = tmp_path / "forgotten-turns.json"
    monkeypatch.setattr(conversation_fts, "_durable_path", lambda: path)
    cid = store.create(title="t")["id"]
    a = store.append(cid, {"role": "user", "text": "plan the trip"})
    b = store.append(cid, {"role": "friday", "text": "Dana's address is 4 Elm Row"})
    path.write_text(json.dumps({"ids": [b["id"]]}), encoding="utf-8")
    r = client.get("/api/v1/conversations/%s/messages" % cid)
    assert r.status_code == 200
    _typed(client, "GET", "/api/v1/conversations/<cid>/messages", r)
    by = {m["id"]: m for m in r.get_json()["messages"]}
    assert by[a["id"]]["text"] == "plan the trip" and by[a["id"]]["forgotten"] is False
    assert by[b["id"]]["forgotten"] is True and by[b["id"]]["text"] == ""
    assert "Elm Row" not in r.get_data(as_text=True)


def test_a_bad_query_is_a_typed_400(client, store):
    r = client.get("/api/v1/conversations/x/messages?limit=lots")
    assert r.status_code == 400
    assert r.get_json()["error"]["code"] == "bad_request" and "limit" in r.get_json()["error"]["message"]
    r = client.get("/api/v1/library/cards?limit=-1")
    assert r.status_code == 400 and r.get_json()["error"]["code"] == "bad_request"


def test_library_cards_and_one_card(client):
    from agent_friday.services import media_index as mi
    card = mi.create_card(kind="draft", title="A note", body="A line.", status="draft")
    r = client.get("/api/v1/library/cards?view=all&limit=50")
    assert r.status_code == 200
    _typed(client, "GET", "/api/v1/library/cards", r)
    assert card["id"] in [c["id"] for c in r.get_json()["cards"]]
    r = client.get("/api/v1/library/cards/%s" % card["id"])
    assert r.status_code == 200 and r.get_json()["card"]["title"] == "A note"
    _typed(client, "GET", "/api/v1/library/cards/<card_id>", r)
    assert client.get("/api/v1/library/cards/none-such").status_code == 404


def test_settings_changes(client, tmp_path, monkeypatch):
    from agent_friday.services import setting_proposals as sp
    monkeypatch.setattr(sp, "_store", lambda: tmp_path / "setting_changes.json")
    sp.record_change("big_mode", label="big mode", old="off", new="on", snapshot={"big_mode": False},
                     by="Friday, by a proposal you accepted")
    r = client.get("/api/v1/settings/changes?limit=5")
    assert r.status_code == 200 and r.get_json()["changes"][0]["label"] == "big mode"
    _typed(client, "GET", "/api/v1/settings/changes", r)
    assert "snapshot" not in r.get_json()["changes"][0]


def test_the_existing_routes_do_not_change(client, store):
    """No breaking change: the v0 answers keep their shape."""
    d = client.get("/api/conversations").get_json()
    assert d["status"] == "ok" and "main_id" in d and "projects" in d
    assert client.get("/api/health").status_code == 200
    assert "Friday-API-Version" not in client.get("/api/health").headers


def test_v1_follows_the_same_sign_in_rules_as_api(client, store):
    """A request from another machine without the token is refused on v1 exactly as on /api/."""
    off = {"REMOTE_ADDR": "203.0.113.7"}
    v0 = client.get("/api/conversations", environ_base=off).status_code
    v1 = client.get("/api/v1/conversations", environ_base=off).status_code
    assert v0 in (401, 403) and v1 == v0


# -- slice 2: typed request bodies, conversation writes, projects and goals (NS-31.1-3) ---------------------------

def test_a_write_route_declares_its_body_in_the_contract(client):
    c = _contract(client)
    post = _route(c, "POST", "/api/v1/conversations")
    assert post["body"]["type"] == "object" and "title" in post["body"]["fields"]
    patch = _route(c, "PATCH", "/api/v1/conversations/<cid>")
    assert set(patch["body"]["fields"]) == {"title", "pinned", "archived", "project"}
    assert _route(c, "GET", "/api/v1/health")["body"] is None


def test_create_a_conversation(client, store):
    r = client.post("/api/v1/conversations", json={"title": "Harbour plans"})
    assert r.status_code == 201 and r.get_json()["conversation"]["title"] == "Harbour plans"
    _typed(client, "POST", "/api/v1/conversations", r)
    assert store.load(r.get_json()["conversation"]["id"]) is not None


def test_a_body_that_does_not_match_its_type_is_a_typed_400(client, store):
    for bad in ({"title": 5}, {"title": "x", "seat": {"model": "y"}}, ["not", "an", "object"]):
        r = client.post("/api/v1/conversations", json=bad)
        assert r.status_code == 400 and r.get_json()["error"]["code"] == "bad_request", bad
    r = client.post("/api/v1/conversations", json={"title": "x" * 121})
    assert r.status_code == 400 and "title" in r.get_json()["error"]["message"]


def test_rename_pin_archive_and_file_a_conversation(client, store):
    from agent_friday.services import projects
    cid = store.create(title="t")["id"]
    pid = projects.create(name="Boats")["id"]
    r = client.patch("/api/v1/conversations/%s" % cid,
                     json={"title": "Ferry", "pinned": True, "archived": True, "project": pid})
    assert r.status_code == 200, r.get_json()
    _typed(client, "PATCH", "/api/v1/conversations/<cid>", r)
    conv = r.get_json()["conversation"]
    assert conv["title"] == "Ferry" and conv["pinned"] is True and conv["status"] == "archived" and conv["project"] == pid
    r = client.patch("/api/v1/conversations/%s" % cid, json={"pinned": False, "archived": False, "project": None})
    conv = r.get_json()["conversation"]
    assert conv["pinned"] is False and conv["status"] == "active" and conv["project"] is None


def test_filing_into_a_project_that_is_not_there_is_a_typed_404(client, store):
    cid = store.create(title="t")["id"]
    r = client.patch("/api/v1/conversations/%s" % cid, json={"project": "proj-none"})
    assert r.status_code == 404 and r.get_json() == {"error": {"code": "not_found", "message": "No such project."}}
    assert store.load(cid).get("project") in (None, "")
    assert client.patch("/api/v1/conversations/conv-missing", json={"title": "x"}).status_code == 404


def test_branch_a_conversation(client, store):
    cid = store.create(title="Trip")["id"]
    ids = [store.append(cid, {"role": "user", "text": t})["id"] for t in ("one", "two")]
    r = client.post("/api/v1/conversations/%s/branch" % cid, json={"message_id": ids[0]})
    assert r.status_code == 201 and r.get_json()["conversation"]["title"] == "Branch of Trip"
    _typed(client, "POST", "/api/v1/conversations/<cid>/branch", r)
    assert client.post("/api/v1/conversations/%s/branch" % cid, json={"message_id": "nope"}).status_code == 404
    assert client.post("/api/v1/conversations/%s/branch" % cid, json={}).status_code == 400


def test_projects(client, store):
    from agent_friday.services import projects
    pid = projects.create(name="Boats")["id"]
    r = client.get("/api/v1/projects")
    assert r.status_code == 200 and pid in [p["id"] for p in r.get_json()["projects"]]
    _typed(client, "GET", "/api/v1/projects", r)


def test_goals(client, monkeypatch):
    from agent_friday.services import goals
    monkeypatch.setattr(goals, "list_goals", lambda status=None: [
        {"goal_id": "g1", "title": "Ship the ferry app", "status": "active", "deadline": "2026-12-20",
         "milestones": [{"status": "done"}, {"status": "pending"}], "created_at": "2026-12-01T10:00:00Z",
         "budget_cap_mψ": 5}])
    r = client.get("/api/v1/goals?status=live")
    assert r.status_code == 200
    _typed(client, "GET", "/api/v1/goals", r)
    g = r.get_json()["goals"][0]
    assert g == {"id": "g1", "title": "Ship the ferry app", "status": "active", "deadline": "2026-12-20",
                 "milestones": 2, "milestones_done": 1, "created_at": "2026-12-01T10:00:00Z"}
    assert client.get("/api/v1/goals?status=nonsense").status_code == 400


def test_the_v0_conversation_writes_do_not_change(client, store):
    r = client.post("/api/conversations", json={"title": "v0"})
    assert r.status_code == 201 and r.get_json()["status"] == "ok"
    cid = r.get_json()["conversation"]["id"]
    assert client.patch("/api/conversations/%s" % cid, json={"title": "v0 again"}).get_json()["status"] == "ok"


# -- slice 3: tasks and approvals, read-only (NS-31.1-3) ----------------------------------------------------------

def test_tasks_list_leaves_out_prompts_results_and_logs(client, monkeypatch):
    from agent_friday.services import agent
    monkeypatch.setattr(agent, "_task_snapshot", lambda *a, **k: [
        {"task_id": "t1", "name": "Summarise the harbour report", "status": "running", "created": 1000.0,
         "started": 1001.0, "ended": None, "elapsed": 42, "prompt": "PRIVATE PROMPT", "result": "PRIVATE RESULT",
         "log": ["PRIVATE LOG"], "description": "PRIVATE DESCRIPTION"}])
    r = client.get("/api/v1/tasks")
    assert r.status_code == 200
    _typed(client, "GET", "/api/v1/tasks", r)
    assert r.get_json()["tasks"] == [{"id": "t1", "name": "Summarise the harbour report", "status": "running",
                                      "created": 1000.0, "started": 1001.0, "ended": None, "elapsed_s": 42}]
    assert "PRIVATE" not in r.get_data(as_text=True)
    assert client.get("/api/v1/tasks?status=running").status_code == 200


def test_approvals_list_hides_private_detail_and_payload(client):
    from agent_friday.services import approvals
    plain = approvals.create_approval(kind="external_message", subject_type="email", subject_id="m:1",
                                      title="Send email to the harbour board", action_description="send it",
                                      force_gate=True, payload={"to": "PRIVATE ADDRESS"})
    private = approvals.create_approval(kind="tool_confirm", subject_type="tool_action", subject_id="t:1",
                                        title="Write PRIVATE PATH", action_description="write", force_gate=True)
    r = client.get("/api/v1/approvals?status=pending")
    assert r.status_code == 200
    _typed(client, "GET", "/api/v1/approvals", r)
    by = {a["id"]: a for a in r.get_json()["approvals"]}
    assert by[plain["approval_id"]]["title"] == "Send email to the harbour board"
    assert by[plain["approval_id"]]["detail_hidden"] is False
    assert by[private["approval_id"]]["detail_hidden"] is True
    assert "PRIVATE" not in r.get_data(as_text=True)
    assert client.get("/api/v1/approvals?status=nonsense").status_code == 400
