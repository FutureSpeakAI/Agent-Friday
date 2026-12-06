"""PC files on an owner's phone or tablet, read-only: browse and search by name (MP-5a, decision D5 = c).

Spec: ftv/program/specs/MOBILE_FULL_PARITY_STORM_2026-11-28.md, section 5.3. Routes (tv_gateway/pc_files.py):

    GET /tv/v1/files                              the roots: a handle, a label and a tier each
    GET /tv/v1/files/list?in=<handle>&cursor=     one folder's entries
    GET /tv/v1/files/search?q=&cursor=            entries whose names match, across the roots

These tests hold: only an owner device with the pc_files right reads files (a device without it gets the PC's card,
never a list); entries are reached by handles the PC mints for that device and that day, never by a path; an answer
carries a name, kind, size, modified time, tier and root label, never a host path; hidden and secret names, Friday's
own data and the vault, and anything the owner marked private are never listed or reached; search reads names only,
within the roots. Synthetic data only.
"""
import json
import os
from types import SimpleNamespace

import pytest

from agent_friday.services import device_pairing, file_grants, file_search, studio_files
from agent_friday.tv_gateway import pairing, pc_files
from tests.unit import test_tv_pc_read as shared

client = shared.client
_clean = shared._clean


@pytest.fixture(autouse=True)
def tree(tmp_path, monkeypatch):
    base = tmp_path / "home"
    roots = {rid: base / label for rid, label in (("creations", "Creations"), ("documents", "Documents"),
                                                  ("desktop", "Desktop"), ("downloads", "Downloads"),
                                                  ("projects", "Projects"))}
    for p in roots.values():
        p.mkdir(parents=True)
    docs = roots["documents"]
    (docs / "Report.pdf").write_bytes(b"%PDF-1.4 sample")
    (docs / "notes.txt").write_text("sample notes")
    (docs / "Taxes").mkdir()
    (docs / "Taxes" / "2025 return.pdf").write_bytes(b"%PDF-1.4")
    (docs / ".env").write_text("SECRET=1")
    (docs / "id_rsa").write_text("private key")
    (docs / ".git").mkdir()
    (docs / "private-plans").mkdir()
    (docs / "private-plans" / "secret.docx").write_bytes(b"x")
    (docs / "vault-store").mkdir()
    (docs / "vault-store" / "keys.bin").write_bytes(b"x")
    (roots["creations"] / "poster.png").write_bytes(b"\x89PNG")
    monkeypatch.setattr(studio_files, "roots", lambda: dict(roots))
    monkeypatch.setattr(file_search, "_vault_root", lambda: docs / "vault-store")

    def denied(path):
        return SimpleNamespace(state="denied" if "private-plans" in str(path) else "unset")
    monkeypatch.setattr(file_grants, "check_grant", denied)
    monkeypatch.setattr(studio_files._DenyMatcher, "denied", lambda self, p: "private-plans" in str(p))
    pc_files.reset_for_tests()
    return SimpleNamespace(base=base, roots=roots)


def device(files=True, member="stephen"):
    dev = shared.paired(member=member)
    if files:
        device_pairing.set_right(dev.id, "pc_files", True)
    return dev


def get(client, dev, path):
    return shared.get(client, dev, path)


def roots_of(client, dev):
    r = get(client, dev, "/tv/v1/files")
    assert r.status_code == 200, r.get_json()
    return {x["label"]: x for x in r.get_json()["roots"]}


def listing(client, dev, handle, extra=""):
    r = get(client, dev, "/tv/v1/files/list?in=%s%s" % (handle, extra))
    assert r.status_code == 200, r.get_json()
    return r.get_json()


# ── who ────────────────────────────────────────────────────────────────────

def test_without_the_files_right_the_device_gets_the_pcs_card_never_a_list(client, monkeypatch):
    offered = []
    monkeypatch.setattr(pairing, "offer_right", lambda device_id, right, **k: offered.append(right))
    r = get(client, device(files=False), "/tv/v1/files")
    assert r.status_code == 403 and r.get_json()["code"] == "needs_right" and r.get_json()["needs_right"] == "pc_files"
    assert offered == ["pc_files"]


def test_the_files_right_is_its_own_right_with_its_own_card():
    assert "pc_files" in device_pairing.PC_RIGHTS
    assert "pc_files" in pairing.RIGHT_CARDS
    title, body = pairing.RIGHT_CARDS["pc_files"]
    assert "read" in body.lower() and "cannot change" in body.lower()


def test_a_device_not_bound_to_the_owner_reads_no_files(client):
    r = get(client, device(member=None), "/tv/v1/files")
    assert r.status_code == 403


# ── roots and handles ──────────────────────────────────────────────────────

def test_the_roots_carry_a_label_a_tier_and_an_opaque_handle(client, tree):
    got = roots_of(client, device())
    assert set(got) == {"Creations", "Documents", "Desktop", "Downloads", "Projects"}
    assert got["Creations"]["tier"] == "open" and got["Documents"]["tier"] == "unlock"
    for r in got.values():
        assert pc_files.HANDLE.fullmatch(r["handle"]), r
    assert str(tree.base) not in json.dumps(got) and "\\\\" not in json.dumps(got)


def test_a_folder_lists_names_kinds_sizes_and_times_never_a_path(client, tree):
    dev = device()
    got = listing(client, dev, roots_of(client, dev)["Documents"]["handle"])
    names = [e["name"] for e in got["entries"]]
    assert names == ["Taxes", "notes.txt", "Report.pdf"]
    by = {e["name"]: e for e in got["entries"]}
    assert by["Taxes"]["kind"] == "folder" and by["Report.pdf"]["kind"] == "pdf"
    assert by["Report.pdf"]["size"] == len(b"%PDF-1.4 sample") and by["Report.pdf"]["modified"].endswith("Z")
    assert set(by["Report.pdf"]) == {"handle", "name", "kind", "size", "modified", "tier", "root"}
    assert by["Report.pdf"]["root"] == "Documents" and by["Report.pdf"]["tier"] == "unlock"
    text = json.dumps(got)
    assert str(tree.base) not in text and "Documents/" not in text and ":\\\\" not in text


def test_folders_come_first_then_names(client):
    dev = device()
    got = listing(client, dev, roots_of(client, dev)["Documents"]["handle"])
    kinds = [e["kind"] == "folder" for e in got["entries"]]
    assert kinds == sorted(kinds, reverse=True)
    files = [e["name"].lower() for e in got["entries"] if e["kind"] != "folder"]
    assert files == sorted(files)


def test_hidden_secret_private_and_friday_own_data_are_never_listed(client):
    dev = device()
    names = {e["name"] for e in listing(client, dev, roots_of(client, dev)["Documents"]["handle"])["entries"]}
    for never in (".env", "id_rsa", ".git", "private-plans", "vault-store"):
        assert never not in names, never


def test_a_subfolder_opens_by_its_handle(client):
    dev = device()
    docs = listing(client, dev, roots_of(client, dev)["Documents"]["handle"])
    taxes = next(e for e in docs["entries"] if e["name"] == "Taxes")
    inner = listing(client, dev, taxes["handle"])
    assert [e["name"] for e in inner["entries"]] == ["2025 return.pdf"]
    assert inner["folder"] == "Taxes" and inner["root"] == "Documents"


def test_a_file_handle_is_not_a_folder(client):
    dev = device()
    docs = listing(client, dev, roots_of(client, dev)["Documents"]["handle"])
    pdf = next(e for e in docs["entries"] if e["name"] == "Report.pdf")
    assert get(client, dev, "/tv/v1/files/list?in=" + pdf["handle"]).status_code == 404


@pytest.mark.parametrize("bad", ["", "C:/", "../etc", "documents", "documents/Taxes", "f" + "0" * 24, "f" + "z" * 24,
                                 "%2e%2e%2f", "f" + "a" * 500])
def test_anything_but_a_live_handle_is_refused_without_touching_the_disk(client, monkeypatch, bad):
    dev = device()
    roots_of(client, dev)
    touched = []
    monkeypatch.setattr(studio_files, "scan", lambda *a, **k: touched.append(a) or {})
    r = get(client, dev, "/tv/v1/files/list?in=" + bad)
    assert r.status_code in (400, 404), (bad, r.status_code)
    assert touched == []


def test_a_handle_belongs_to_one_device(client):
    dev, other = device(), device()
    handle = roots_of(client, dev)["Documents"]["handle"]
    roots_of(client, other)
    assert get(client, other, "/tv/v1/files/list?in=" + handle).status_code == 404


def test_a_handle_ends_with_its_day(client, monkeypatch):
    dev = device()
    handle = roots_of(client, dev)["Documents"]["handle"]
    monkeypatch.setattr(pc_files, "_day", lambda: "2999-01-01")
    assert get(client, dev, "/tv/v1/files/list?in=" + handle).status_code == 404


def test_a_folder_marked_private_after_listing_is_refused_on_open(client, tree, monkeypatch):
    dev = device()
    docs = listing(client, dev, roots_of(client, dev)["Documents"]["handle"])
    taxes = next(e for e in docs["entries"] if e["name"] == "Taxes")
    monkeypatch.setattr(file_grants, "check_grant", lambda p: SimpleNamespace(state="denied"))
    assert get(client, dev, "/tv/v1/files/list?in=" + taxes["handle"]).status_code == 404


def test_a_long_folder_pages(client, tree):
    for i in range(130):
        (tree.roots["downloads"] / ("file%03d.txt" % i)).write_text("x")
    dev = device()
    h = roots_of(client, dev)["Downloads"]["handle"]
    first = listing(client, dev, h, "&limit=50")
    assert len(first["entries"]) == 50 and first["next"]
    second = listing(client, dev, h, "&limit=50&cursor=" + first["next"])
    assert second["entries"][0]["name"] == "file050.txt"


# ── search ─────────────────────────────────────────────────────────────────

def test_search_finds_names_across_the_roots_as_handles(client, tree):
    dev = device()
    r = get(client, dev, "/tv/v1/files/search?q=return")
    assert r.status_code == 200, r.get_json()
    got = r.get_json()["entries"]
    assert [e["name"] for e in got] == ["2025 return.pdf"]
    assert got[0]["root"] == "Documents" and pc_files.HANDLE.fullmatch(got[0]["handle"])
    assert str(tree.base) not in json.dumps(r.get_json())


def test_search_never_finds_what_browsing_never_shows(client):
    dev = device()
    for q in ("secret", "keys", "env", "id_rsa"):
        got = get(client, dev, "/tv/v1/files/search?q=" + q).get_json()["entries"]
        assert got == [], (q, got)


def test_a_search_handle_opens_its_folder_or_file_like_a_listed_one(client):
    dev = device()
    hit = get(client, dev, "/tv/v1/files/search?q=taxes").get_json()["entries"][0]
    assert hit["kind"] == "folder"
    assert [e["name"] for e in listing(client, dev, hit["handle"])["entries"]] == ["2025 return.pdf"]


@pytest.mark.parametrize("q,code", [("", 400), (" ", 400), ("x" * 201, 413)])
def test_a_search_must_say_something_short(client, q, code):
    assert get(client, device(), "/tv/v1/files/search?q=" + q).status_code == code


def test_every_kind_of_reading_is_receipted(client, monkeypatch):
    seen = []
    monkeypatch.setattr(device_pairing, "_receipt", lambda kind, dev, **extra: seen.append((kind, extra.get("area"))))
    dev = device()
    roots_of(client, dev)
    assert ("device_read", "files") in seen


# ── Windows junctions (critic round 1, #1206) ──────────────────────────────

def _junction(link, target):
    import _winapi
    _winapi.CreateJunction(str(target), str(link))


@pytest.mark.skipif(os.name != "nt", reason="directory junctions are a Windows reparse point; Q3 exception, expires 2027-06-02")
def test_a_junction_out_of_a_root_or_into_the_vault_is_never_walked(client, tree):
    outside = tree.base.parent / "outside"
    outside.mkdir()
    (outside / "OutsideSecret.txt").write_text("not in any root")
    docs = tree.roots["documents"]
    _junction(docs / "Shortcut out", outside)
    _junction(docs / "Shortcut vault", docs / "vault-store")
    dev = device()
    names = {e["name"] for e in listing(client, dev, roots_of(client, dev)["Documents"]["handle"])["entries"]}
    assert "Shortcut out" not in names and "Shortcut vault" not in names
    for q in ("OutsideSecret", "keys", "Shortcut"):
        assert get(client, dev, "/tv/v1/files/search?q=" + q).get_json()["entries"] == [], q
