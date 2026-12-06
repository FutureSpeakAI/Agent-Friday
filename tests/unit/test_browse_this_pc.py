"""Browse this PC: the owner's on-screen file browser reaches every drive, read-only, and never the places no one
needs to see (VIEWERS FB1; spec ftv/program/specs/VIEWERS_FILE_BROWSER_STORM_2026-12-06.md section 3).

The PC scope is separate from studio_files.roots(): Friday's own file actions, skills and phones (pc_files) keep
exactly the roots they had. A fake drive in tmp_path stands in for C:, with a Windows folder, Program Files, another
account's profile, the owner's profile holding AppData, .ssh and Friday's own home.
"""
from __future__ import annotations

import os
import sys
from types import SimpleNamespace

import pytest

from agent_friday.services import file_grants, file_search, studio_files


@pytest.fixture(autouse=True)
def pc(tmp_path, monkeypatch):
    drive = tmp_path / "drive"
    home = drive / "Users" / "owner"
    friday = home / ".friday"
    for d in ("Windows/System32", "Program Files/App", "Program Files (x86)/Old", "ProgramData/Vendor", "Recovery",
              "Photos/2026", "Users/other/Documents", "Users/owner/Documents/Taxes", "Users/owner/Pictures",
              "Users/owner/AppData/Roaming/Microsoft/Credentials", "Users/owner/AppData/Local/Chrome",
              "Users/owner/.ssh", "Users/owner/.aws", "Users/owner/Projects", "Users/owner/Desktop",
              "Users/owner/Downloads", "Users/owner/.friday/vault"):
        (drive / d).mkdir(parents=True, exist_ok=True)
    files = {
        "pagefile.sys": b"x", "hiberfil.sys": b"x", "Windows/System32/kernel32.dll": b"MZ",
        "Program Files/App/app.exe": b"MZ", "ProgramData/Vendor/license.dat": b"x",
        "Photos/2026/trip.jpg": b"\xff\xd8\xff", "Users/other/Documents/their.txt": b"theirs",
        "Users/owner/Documents/report.md": b"# Report", "Users/owner/Documents/Taxes/2025.pdf": b"%PDF-1.4",
        "Users/owner/Pictures/cat.png": b"\x89PNG", "Users/owner/AppData/Roaming/secret.txt": b"secret",
        "Users/owner/AppData/Roaming/Microsoft/Credentials/blob": b"cred", "Users/owner/.ssh/id_ed25519": b"key",
        "Users/owner/.aws/credentials": b"key", "Users/owner/.friday/SOUL.md": b"soul",
        "Users/owner/.friday/settings.json": b"{}", "Users/owner/.friday/vault/k.bin": b"k",
    }
    for rel, body in files.items():
        (drive / rel).write_bytes(body)
    import agent_friday.core as core
    monkeypatch.setattr(core, "HOME", home)
    monkeypatch.setattr(core, "FRIDAY_DIR", friday)
    monkeypatch.setenv("USERPROFILE", str(home))
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("FRIDAY_SANDBOX_ROOT", str(home))
    monkeypatch.setenv("APPDATA", str(home / "AppData" / "Roaming"))
    monkeypatch.setenv("LOCALAPPDATA", str(home / "AppData" / "Local"))
    monkeypatch.setenv("WINDIR", str(drive / "Windows"))
    monkeypatch.setenv("SystemRoot", str(drive / "Windows"))
    monkeypatch.setenv("ProgramFiles", str(drive / "Program Files"))
    monkeypatch.setenv("ProgramFiles(x86)", str(drive / "Program Files (x86)"))
    monkeypatch.setenv("ProgramW6432", str(drive / "Program Files"))
    monkeypatch.setenv("ProgramData", str(drive / "ProgramData"))
    monkeypatch.setenv("SystemDrive", str(drive))
    known = {"documents": home / "Documents", "downloads": home / "Downloads", "desktop": home / "Desktop",
             "creations": home / "Desktop", "projects": home / "Projects"}
    monkeypatch.setattr(studio_files, "roots", lambda: dict(known))
    monkeypatch.setattr(studio_files, "_drives", lambda: [drive])
    monkeypatch.setattr(file_search, "_vault_root", lambda: friday / "vault")
    monkeypatch.setattr(file_grants, "check_grant", lambda p: SimpleNamespace(state="unset"))
    monkeypatch.setattr(studio_files._DenyMatcher, "denied", lambda self, p: False)
    return SimpleNamespace(drive=drive, home=home, friday=friday, drive_id=studio_files.drive_id(drive))


def _names(listing):
    return {e[0].rsplit("/", 1)[-1] for e in listing["entries"]}


def test_the_pc_scope_offers_every_drive_home_and_the_known_folders(pc):
    got = {r["id"]: r for r in studio_files.list_browse_roots()}
    assert got[pc.drive_id]["group"] == "drives" and got[pc.drive_id]["available"]
    assert got["home"]["group"] == "places" and got["home"]["available"]
    for rid in ("documents", "downloads", "desktop", "pictures"):
        assert rid in got, rid


def test_a_drive_lists_the_owners_things_and_none_of_the_system(pc):
    names = _names(studio_files.scan(pc.drive_id, "", max_depth=1, scope="pc"))
    assert {"Photos", "Users"} <= names
    assert not names & {"Windows", "Program Files", "Program Files (x86)", "ProgramData", "Recovery",
                        "pagefile.sys", "hiberfil.sys"}, names


def test_users_shows_only_the_owners_own_profile(pc):
    assert _names(studio_files.scan(pc.drive_id, "Users", max_depth=1, scope="pc")) == {"owner"}


def test_home_hides_application_data_sign_in_stores_and_fridays_own_home(pc):
    names = _names(studio_files.scan("home", "", max_depth=1, scope="pc"))
    assert {"Documents", "Pictures", "Projects"} <= names
    assert not names & {"AppData", ".ssh", ".aws", ".friday"}, names


def test_a_deep_scan_never_walks_into_a_refused_place(pc):
    every = {e[0] for e in studio_files.scan(pc.drive_id, "", max_depth=8, scope="pc")["entries"]}
    for bad in ("Windows", "Program Files", "ProgramData", "Users/other", "Users/owner/AppData", "Users/owner/.ssh",
                "Users/owner/.friday"):
        assert not [e for e in every if e == bad or e.startswith(bad + "/")], bad
    assert "Photos/2026/trip.jpg" in every and "Users/owner/Documents/Taxes/2025.pdf" in every


@pytest.mark.parametrize("root,rel", [
    ("drive", "Windows/System32/kernel32.dll"), ("drive", "Program Files/App/app.exe"),
    ("drive", "ProgramData/Vendor/license.dat"), ("drive", "pagefile.sys"),
    ("drive", "Users/other/Documents/their.txt"), ("drive", "Users/owner/AppData/Roaming/secret.txt"),
    ("drive", "Users/owner/AppData/Roaming/Microsoft/Credentials/blob"), ("home", ".ssh/id_ed25519"),
    ("home", ".aws/credentials"), ("home", ".friday/SOUL.md"), ("home", ".friday/vault/k.bin"),
    ("home", "Documents/../AppData/Roaming/secret.txt"), ("home", "../other/Documents/their.txt"),
])
def test_naming_a_refused_place_directly_is_refused(pc, root, rel):
    rid = pc.drive_id if root == "drive" else root
    with pytest.raises(studio_files.Denied):
        studio_files.resolve(rid, rel, scope="pc")


@pytest.mark.skipif(sys.platform != "win32", reason="directory junctions are a Windows feature")
def test_a_junction_into_a_refused_place_is_neither_walked_nor_followed(pc):
    import _winapi
    _winapi.CreateJunction(str(pc.drive / "Windows"), str(pc.home / "Documents" / "sys-link"))
    assert "sys-link" not in _names(studio_files.scan("documents", "", max_depth=1, scope="pc"))
    with pytest.raises(studio_files.Denied):
        studio_files.resolve("documents", "sys-link/System32/kernel32.dll", scope="pc")


def test_an_ordinary_file_on_the_drive_resolves(pc):
    assert studio_files.resolve(pc.drive_id, "Photos/2026/trip.jpg", scope="pc").name == "trip.jpg"
    assert studio_files.resolve("pictures", "cat.png", scope="pc").name == "cat.png"


def test_without_the_pc_scope_nothing_widens(pc):
    """Friday's own file actions, skills and phones read studio_files.roots() and the default scope: no drive there."""
    assert set(studio_files.roots()) == {"documents", "downloads", "desktop", "creations", "projects"}
    with pytest.raises(studio_files.Denied):
        studio_files.resolve(pc.drive_id, "Photos/2026/trip.jpg")
    with pytest.raises(studio_files.Denied):
        studio_files.scan("home", "")
    from agent_friday.tv_gateway import pc_files
    assert set(pc_files._available_roots()) <= set(pc_files.TIERS)


def test_browsing_indexes_and_sends_nothing(pc, monkeypatch):
    from agent_friday.services import media_index
    from agent_friday.services.library import indexer

    def boom(*a, **k):
        raise AssertionError("browsing started an index")
    monkeypatch.setattr(indexer, "sweep_scope", boom)
    monkeypatch.setattr(media_index, "ensure_fresh", boom)
    studio_files.scan(pc.drive_id, "", max_depth=3, scope="pc")
    studio_files.resolve(pc.drive_id, "Photos/2026/trip.jpg", scope="pc")


# ── routes ────────────────────────────────────────────────────────────────────

@pytest.fixture
def client(pc):
    from flask import Flask
    from agent_friday.routes.studio_files import studio_files_bp
    app = Flask(__name__)
    app.secret_key = "test"
    app.register_blueprint(studio_files_bp)
    return app.test_client()


def test_the_routes_take_the_pc_scope_from_this_machine(client, pc):
    r = client.get("/api/studio-files/roots?scope=pc")
    assert r.status_code == 200 and any(x["id"] == pc.drive_id for x in r.get_json()["roots"])
    r = client.get("/api/studio-files/scan?scope=pc&root=%s&path=Photos&depth=1" % pc.drive_id)
    assert r.status_code == 200, r.get_json()
    assert [e[0] for e in r.get_json()["entries"]] == ["Photos/2026"]
    r = client.get("/api/studio-files/raw?scope=pc&root=home&path=Documents/report.md")
    assert r.status_code == 200 and r.data == b"# Report"
    r = client.get("/api/studio-files/raw?scope=pc&root=%s&path=Windows/System32/kernel32.dll" % pc.drive_id)
    assert r.status_code == 403


def test_the_pc_scope_is_refused_from_another_machine(client, pc):
    for url in ("/api/studio-files/roots?scope=pc", "/api/studio-files/scan?scope=pc&root=home",
                "/api/studio-files/raw?scope=pc&root=home&path=Documents/report.md"):
        r = client.get(url, environ_base={"REMOTE_ADDR": "192.168.1.50"})
        assert r.status_code in (401, 403), (url, r.status_code)
        assert b"# Report" not in r.data


def test_changes_are_never_offered_in_the_pc_scope(client, pc):
    r = client.post("/api/studio-files/request-change", json={"op": "delete", "root": pc.drive_id, "path": "Photos",
                                                              "scope": "pc"})
    assert r.status_code == 403
    assert (pc.drive / "Photos").is_dir()


def test_a_signed_in_session_from_another_machine_still_cannot_browse_this_pc(client, pc, monkeypatch):
    """With remote access on (FRIDAY_REMOTE_KEY) a signed-in LAN session passes login_required; the PC scope is still
    this PC's own: the folders Friday already shares answer, the drives do not."""
    import agent_friday.core as core
    monkeypatch.setattr(core, "_HTTP_AUTH_KEY", "remote-key")
    with client.session_transaction() as sess:
        sess["authenticated"] = True
    lan = {"REMOTE_ADDR": "192.168.1.50"}
    assert client.get("/api/studio-files/roots", environ_base=lan).status_code == 200
    for url in ("/api/studio-files/roots?scope=pc", "/api/studio-files/scan?scope=pc&root=home",
                "/api/studio-files/raw?scope=pc&root=home&path=Documents/report.md",
                "/api/studio-files/thumb?scope=pc&root=pictures&path=cat.png"):
        r = client.get(url, environ_base=lan)
        assert r.status_code == 403, (url, r.status_code)
        assert b"# Report" not in r.data
    r = client.post("/api/studio-files/reveal", json={"scope": "pc", "root": "home", "path": "Documents"}, environ_base=lan)
    assert r.status_code == 403
