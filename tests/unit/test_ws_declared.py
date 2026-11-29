"""The declarative mapper (MP-3b): workspace sections served from an allow-listed desktop route, mapped in code.

Spec: ftv/program/specs/MOBILE_FULL_PARITY_STORM_2026-11-28.md, sections 3.4 (O1a) and 3.5. tv_gateway/ws_declared.py
holds one reviewed table: ROUTES (each desktop GET route a device may be served from, and exactly which of its fields
may leave the PC, and how each is read) and DECLARED (a workspace section and the route fields that fill its roles).
These tests hold:
* every declared mapping names an allow-listed route and only that route's allowed fields; a route off the list, a
  field off the list, or a role read the wrong way is refused;
* a row carries the four roles and nothing else of the desktop's answer (notes, evidence, prompts, paths, emails stay);
* a key field is only ever hashed into the ref, so no name rides in a URL;
* times are read as the route gives them (epoch or ISO) and anything else is no time;
* 10,000 rows are capped, a URL never reaches a row, and an answer of the wrong shape is a 503, never an empty list;
* People, Career, Workflows and Library are served to a device, and each gets an A2UI view.
Synthetic data only.
"""
import json

import pytest

from agent_friday.services import a2ui_workspaces as aws
from agent_friday.tv_gateway import pc_read, ws_content, ws_declared
from tests.unit import test_tv_pc_read as shared
from tests.unit.test_tv_pc_read import get, paired

client = shared.client
_clean = shared._clean

SERVED = {"contacts": "people", "career": "entries", "workflows": "workflows", "library": "documents"}


def person(name, **more):
    return {"name": name, "company": "Sample Co", "last_interaction": "2026-11-20T10:00:00Z", "overall": 0.8,
            "aliases": ["the nickname"], "evidence_count": 3, "domains": ["work"], "sources": ["mail"],
            "evidence": [{"note": "a private note about them"}], "emails": ["sample@example.test"], **more}


ANSWERS = {
    "/api/contacts": {"contacts": [person("Sample Person Two"), person("Sample Person One")]},
    "/api/career-ops/tracker": {"source": "/srv/sample/career/tracker.md", "raw": "the whole file", "entries": [
        {"num": 1, "date": "2026-11-18", "company": "Sample Co", "role": "Engineer", "score": "4.2", "status": "Applied",
         "notes": "private interview notes", "pdf": "D:/cv/sample.pdf", "report": "D:/cv/report.md", "raw": ["x"]}]},
    "/api/workflows/overview": {"routines": [], "workflows": [
        {"id": "wf1", "slug": "morning-brief", "name": "Morning brief", "description": "the secret description",
         "steps": [{"prompt": "a private prompt"}], "when_text": "Every day at 7:00", "enabled": True, "running": False,
         "next_run": 1764500000, "last_run": {"at": 1764400000, "status": "done", "summary": "a private summary"},
         "inputs": {"token": "opaque-sample"}}]},
    "/api/library/tree": {"nodes": [
        {"id": 1, "kind": "folder", "title": "A folder", "documents": 2},
        {"id": 7, "kind": "document", "title": "Sample handbook", "ext": "pdf", "pages": 12, "shelf": "open",
         "indexed_at": 1764300000.5, "path": "D:/library/hidden-plan.pdf", "parent": "f:1"},
        {"id": 8, "kind": "section", "title": "Chapter one", "level": 1}]},
}


class Desk:
    def __init__(self):
        self.calls, self.answers, self.down = [], json.loads(json.dumps(ANSWERS)), False

    def __call__(self, path, params=None):
        self.calls.append((path, dict(params or {})))
        if self.down or path not in self.answers:
            return 500, b"{}", "application/json"
        return 200, json.dumps({"ok": True, **self.answers[path]}).encode(), "application/json"


@pytest.fixture
def desk(monkeypatch):
    d = Desk()
    monkeypatch.setattr(pc_read, "_desk", d)
    return d


def rows(ws, section=None):
    return ws_content.ADAPTERS[ws][section or SERVED[ws]].pages("personal")


# ── the table ──────────────────────────────────────────────────────────────

def test_every_declared_mapping_names_an_allowed_route_and_only_its_allowed_fields():
    assert set(ws_declared.DECLARED) == set(SERVED)
    for ws, sections in ws_declared.DECLARED.items():
        for section, mapping in sections.items():
            assert ws_declared.problems(mapping) == [], (ws, section)


@pytest.mark.parametrize("change,why", [
    ({"route": "/api/settings"}, "route"),                                  # off the allow-list
    ({"title": ("evidence",)}, "field"),                                    # a field the route may not give
    ({"detail": ("emails",)}, "field"),
    ({"state": "aliases"}, "field"),
    ({"key": ("notes",)}, "field"),
    ({"when": "company"}, "time"),                                          # a text field read as a time
    ({"title": ("last_interaction",)}, "text"),                             # a time field shown as words
])
def test_a_mapping_off_the_allow_list_is_refused(change, why):
    bad = ws_declared.Mapping(**{**ws_declared.DECLARED["contacts"]["people"].__dict__, **change})
    found = ws_declared.problems(bad)
    assert found and any(why in p for p in found), found


def test_no_declared_route_lets_a_secret_shaped_field_out():
    secretish = ("evidence", "emails", "email", "notes", "payload", "path", "prompt", "steps", "summary", "inputs",
                 "description", "raw", "pdf", "report", "source", "token", "aliases")
    for route, spec in ws_declared.ROUTES.items():
        for field in spec.fields:
            assert not any(s == part for s in secretish for part in field.split(".")), (route, field)


# ── rows ───────────────────────────────────────────────────────────────────

def test_a_row_carries_the_four_roles_and_nothing_else_of_the_answer(desk):
    for ws in SERVED:
        got = rows(ws)
        assert got, ws
        text = json.dumps(got)
        for leaked in ("private", "secret", "hidden-plan", "opaque-sample", "sample@example", "nickname", "whole file",
                       "/srv/sample", "D:/"):
            assert leaked not in text, (ws, leaked)
        for r in got:
            assert set(r) == {"ref", "kind", "title", "line", "when", "state", "thumb", "lives_on", "sensitivity",
                              "taint"}, (ws, r)


def test_people_career_workflows_and_library_read_as_their_roles(desk):
    assert [(r["title"], r["line"], r["when"]) for r in rows("contacts")] == [
        ("Sample Person One", "Sample Co", "2026-11-20T10:00:00Z"), ("Sample Person Two", "Sample Co", "2026-11-20T10:00:00Z")]
    (job,) = rows("career")
    assert (job["title"], job["line"], job["when"], job["state"]) == ("Sample Co · Engineer", "4.2", "2026-11-18", "Applied")
    (wf,) = rows("workflows")
    assert (wf["title"], wf["line"], wf["when"], wf["state"]) == ("Morning brief", "Every day at 7:00",
                                                                  "2025-11-29T07:06:40Z", "done")
    (doc,) = rows("library")
    assert (doc["title"], doc["line"], doc["when"], doc["state"]) == ("Sample handbook", "", "2025-11-28T03:20:00Z", "pdf")


def test_only_rows_the_mapping_selects_are_read(desk):
    assert [r["title"] for r in rows("library")] == ["Sample handbook"], "folders and sections are not documents"


def test_the_desktop_is_asked_only_the_allowed_route_with_its_fixed_params(desk):
    rows("library")
    assert desk.calls == [("/api/library/tree", {"depth": "4"})]


def test_a_ref_is_opaque_and_opens_its_own_row(desk):
    for ws in SERVED:
        for r in rows(ws):
            assert r["title"].split(" · ")[0] not in r["ref"], (ws, r["ref"])
            adapter = ws_content.ADAPTERS[ws][SERVED[ws]]
            item = adapter.item(r["ref"], "personal", 0, 60)
            assert item["title"] == r["title"] and item["ref"] == r["ref"]
    with pytest.raises(ws_declared.Missing):
        ws_content.ADAPTERS["contacts"]["people"].item("contacts.people:" + "0" * 16, "personal", 0, 60)


@pytest.mark.parametrize("value,expect", [
    ("2026-11-20T10:00:00Z", "2026-11-20T10:00:00Z"), ("2026-11-20", "2026-11-20"),
    ("next tuesday", None), (12345, None), (True, None), (None, None), ("2026-11-20T10:00:00+05:00x", None)])
def test_an_iso_time_is_kept_only_when_it_is_one(desk, value, expect):
    desk.answers["/api/contacts"]["contacts"] = [person("Sample Person One", last_interaction=value)]
    assert rows("contacts")[0]["when"] == expect


@pytest.mark.parametrize("value,expect", [(1764400000, "2025-11-29T07:06:40Z"), (-5, None), (10 ** 12, None),
                                          (True, None), ("1764400000", None)])
def test_an_epoch_time_is_kept_only_when_it_is_one(desk, value, expect):
    desk.answers["/api/workflows/overview"]["workflows"][0]["last_run"]["at"] = value
    assert rows("workflows")[0]["when"] == expect


def test_ten_thousand_rows_are_capped(desk):
    desk.answers["/api/contacts"]["contacts"] = [person("Sample Person %05d" % i) for i in range(10_000)]
    assert len(rows("contacts")) == ws_declared.ROWS_MAX


def test_a_url_never_reaches_a_row_and_a_row_with_no_title_is_left_out(desk):
    desk.answers["/api/contacts"]["contacts"] = [person("see https://example.test/x"), person(""),
                                                 person("Sample Person One", company="www.example.test")]
    got = rows("contacts")
    assert "example.test" not in json.dumps(got)
    assert [r["title"] for r in got] == ["Sample Person One"]


def test_text_is_plain_and_one_line(desk):
    desk.answers["/api/contacts"]["contacts"] = [person("Sample\u202e Person\nOne\x07")]
    assert rows("contacts")[0]["title"] == "Sample Person One"


def test_an_answer_of_the_wrong_shape_is_unavailable_never_empty(desk):
    desk.answers["/api/contacts"] = {"contacts": {"not": "a list"}}
    with pytest.raises(ws_declared.Unavailable):
        rows("contacts")
    desk.down = True
    with pytest.raises(ws_declared.Unavailable):
        rows("career")


# ── served ─────────────────────────────────────────────────────────────────

def test_each_declared_workspace_is_served_to_a_device_with_a_view(client, desk):
    for ws, section in SERVED.items():
        r = get(client, paired(), "/tv/v1/workspaces/%s/list?section=%s" % (ws, section))
        assert r.status_code == 200, (ws, r.get_json())
        assert r.get_json()["rows"], ws
        assert ws_content.view_block(ws) is not None, ws
        assert aws.current(ws) is not None and not aws.current(ws)["stored"], ws


def test_a_wrong_shape_is_a_503_on_the_device_route(client, desk):
    desk.down = True
    r = get(client, paired(), "/tv/v1/workspaces/contacts/list")
    assert r.status_code == 503 and r.get_json()["code"] == "pc_unavailable"


def test_the_manifest_roles_match_the_mapping():
    # a generated view draws a column for each role the manifest fills; the mapping must fill exactly those
    from agent_friday.services import laya_manifests as lm
    for ws, sections in ws_declared.DECLARED.items():
        block = lm.get(ws)["device"]
        for section, mapping in sections.items():
            roles = block["kinds"][block["sections"][section]["kind"]]["roles"]
            assert bool(roles.get("line")) == bool(mapping.detail), (ws, "line")
            assert bool(roles.get("when")) == bool(mapping.when), (ws, "when")
            assert bool(roles.get("state")) == bool(mapping.state), (ws, "state")
            assert block["sensitivity"] != "private", ws


def test_a_mapping_with_problems_is_not_served(monkeypatch):
    bad = ws_declared.Mapping("/api/contacts", "person", key=("name",), title=("evidence",))
    monkeypatch.setitem(ws_declared.DECLARED, "contacts", {"people": bad})
    assert "contacts" not in ws_declared._adapters()
    assert set(ws_declared._adapters()) == set(SERVED) - {"contacts"}, "only the bad one is held back"


def test_a_vault_document_never_reaches_a_device_vault_open_or_not(desk):
    # D5a, "the vault never": the Library tree hides vault documents only while the vault is locked, so the route
    # itself admits only rows on the open shelf, before any field of the row is read
    nodes = desk.answers["/api/library/tree"]["nodes"]
    nodes += [{"id": 9, "kind": "document", "title": "Sample vault scan", "shelf": "vault", "ext": "pdf",
               "indexed_at": 1764300000},
              {"id": 10, "kind": "document", "title": "Sample unshelved", "ext": "pdf", "indexed_at": 1764300000}]
    assert [r["title"] for r in rows("library")] == ["Sample handbook"]
    assert ws_declared.ROUTES["/api/library/tree"].only == (("shelf", "open"),)


def test_a_ref_not_in_the_sections_own_form_is_missing(desk):
    adapter = ws_content.ADAPTERS["library"]["documents"]
    good = rows("library")[0]["ref"]
    asked = len(desk.calls)
    for bad in (good.upper(), good + "0", good[:-1], "contacts.people:" + good.split(":")[1], "", "library.documents:"):
        with pytest.raises(ws_declared.Missing):
            adapter.item(bad, "personal", 0, 60)
    assert len(desk.calls) == asked, "a ref not in the section's form is refused before the desktop is asked"


def test_rows_without_the_old_key_are_each_their_own_row(desk):
    # six live workflows had no slug: keyed by slug they collapsed into one ref and five were dropped as duplicates
    wf = desk.answers["/api/workflows/overview"]["workflows"]
    base = wf[0]
    wf += [dict(base, id="wf%d" % i, slug=None, name="Sample routine %d" % i) for i in range(2, 6)]
    assert [r["title"] for r in rows("workflows")] == ["Morning brief"] + ["Sample routine %d" % i for i in range(2, 6)]


def test_a_row_missing_a_key_field_is_left_out_never_merged(desk):
    entries = desk.answers["/api/career-ops/tracker"]["entries"]
    entries += [dict(entries[0], num=None, company="Other Co"), dict(entries[0], num=None, company="Third Co")]
    assert [r["title"] for r in rows("career")] == ["Sample Co · Engineer"]
