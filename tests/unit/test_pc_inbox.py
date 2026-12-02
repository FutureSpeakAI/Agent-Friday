"""Files from the owner's phone or tablet to a dedicated Inbox folder on the PC (MP-5c; Stephen 12-02: D6 "Yes, absolutely").

    POST /tv/v1/files/inbox?name=<file name>      the file's bytes as the body

Stephen's terms, each held here: files go into a dedicated Inbox folder; nothing opens or runs automatically (a received
file is marked as from the internet); every file is scanned, size-capped and type-checked (its extension on an allow-list
and its first bytes matching it), with a sanitised name that cannot leave the Inbox; only the owner's paired devices with
the pc_send right may send; each received file is in the activity record Governance reads, with the kind of device it
came from and never its name. A file waits in a staging folder until every check has passed; a scan that cannot run
keeps it there (fail closed). Synthetic data only.
"""
import io
import json
import os
import zipfile

import pytest

from agent_friday.services import activity_ledger, device_pairing
from agent_friday.tv_gateway import pairing, pc_inbox
from tests.unit import test_tv_pc_read as shared

client = shared.client
_clean = shared._clean

PDF = b"%PDF-1.4\n1 0 obj<<>>endobj\n%%EOF\n"
PNG = b"\x89PNG\r\n\x1a\n" + b"\x00" * 32


def docx(macro=False):
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        z.writestr("[Content_Types].xml", "<Types/>")
        z.writestr("word/document.xml", "<w:document/>")
        if macro:
            z.writestr("word/vbaProject.bin", b"\x00macro")
    return buf.getvalue()


@pytest.fixture(autouse=True)
def folders(tmp_path, monkeypatch):
    inbox, staging = tmp_path / "Documents" / "Friday Inbox", tmp_path / "friday" / "inbox-staging"
    monkeypatch.setattr(pc_inbox, "_inbox_dir", lambda: inbox)
    monkeypatch.setattr(pc_inbox, "_staging_dir", lambda: staging)
    monkeypatch.setattr(pc_inbox, "_scan", lambda path: "clean")
    rows = []
    monkeypatch.setattr(activity_ledger, "record", lambda kind, **fields: rows.append((kind, fields)))
    pc_inbox.reset_for_tests()
    return type("F", (), {"inbox": inbox, "staging": staging, "rows": rows, "base": tmp_path})


def device(send=True, member="stephen", kind="phone"):
    dev = shared.paired(kind=kind, member=member)
    if send:
        device_pairing.set_right(dev.id, "pc_send", True)
    return dev


_SESSIONS: dict = {}


def send(client, dev, name, body):
    # one session per device, as a phone keeps one: opening a session per file would meet the gateway's own limit
    if dev.id not in _SESSIONS:
        _SESSIONS[dev.id] = shared.auth(shared.open_session(client, dev))
    headers = dict(_SESSIONS[dev.id])
    headers["Content-Type"] = "application/octet-stream"
    q = "" if name is None else "?name=" + name
    return client.post("/tv/v1/files/inbox" + q, data=body, headers=headers)


def inbox_names(folders):
    return sorted(p.name for p in folders.inbox.iterdir()) if folders.inbox.exists() else []


def staged(folders):
    return sorted(p.name for p in folders.staging.iterdir()) if folders.staging.exists() else []


# ── who ────────────────────────────────────────────────────────────────────

def test_without_the_send_right_the_pc_asks_on_its_screen_and_keeps_nothing(client, folders, monkeypatch):
    offered = []
    monkeypatch.setattr(pairing, "offer_right", lambda device_id, right, **k: offered.append(right))
    r = send(client, device(send=False), "Report.pdf", PDF)
    assert r.status_code == 403 and r.get_json()["needs_right"] == "pc_send"
    assert offered == ["pc_send"] and inbox_names(folders) == [] and staged(folders) == []


def test_the_read_only_files_right_does_not_let_a_device_send(client, folders):
    dev = device(send=False)
    device_pairing.set_right(dev.id, "pc_files", True)
    assert send(client, dev, "Report.pdf", PDF).status_code == 403


def test_a_device_not_bound_to_the_owner_cannot_send(client, folders):
    assert send(client, device(member=None), "Report.pdf", PDF).status_code == 403
    assert inbox_names(folders) == []


def test_the_send_right_is_its_own_right_with_a_card_and_a_note():
    from agent_friday.services import ecosystem
    assert "pc_send" in device_pairing.PC_RIGHTS and "pc_send" in pairing.RIGHT_CARDS and "pc_send" in ecosystem.RIGHT_NOTES
    assert "never opened" in pairing.RIGHT_CARDS["pc_send"][1].lower()


# ── a file that passes ─────────────────────────────────────────────────────

def test_a_clean_file_lands_in_the_inbox_with_a_dated_name_and_nothing_is_left_staged(client, folders):
    r = send(client, device(), "Report.pdf", PDF)
    assert r.status_code == 200, r.get_json()
    body = r.get_json()
    (name,) = inbox_names(folders)
    assert name == body["name"] and name.endswith(" Report.pdf") and name[:10].count("-") == 2
    assert (folders.inbox / name).read_bytes() == PDF
    assert body["size"] == len(PDF) and body["kind"] == "pdf"
    assert staged(folders) == []
    assert str(folders.base) not in json.dumps(body)


def test_a_second_file_with_the_same_name_keeps_both(client, folders):
    dev = device()
    send(client, dev, "Report.pdf", PDF)
    send(client, dev, "Report.pdf", PDF)
    assert len(inbox_names(folders)) == 2


@pytest.mark.skipif(os.name != "nt", reason="Mark-of-the-Web is an NTFS alternate data stream; Q3 exception, expires 2027-06-02")
def test_a_received_file_is_marked_as_from_the_internet(client, folders):
    name = send(client, device(), "Report.pdf", PDF).get_json()["name"]
    with open(str(folders.inbox / name) + ":Zone.Identifier", encoding="utf-8") as f:
        assert "ZoneId=3" in f.read()


@pytest.mark.parametrize("name,body,kind", [("photo.png", PNG, "png"), ("notes.txt", "plain words\n".encode(), "txt"),
                                            ("letter.docx", docx(), "docx"), ("song.mp3", b"ID3" + b"\x00" * 20, "mp3")])
def test_the_allowed_kinds_pass_when_their_bytes_match(client, folders, name, body, kind):
    r = send(client, device(), name, body)
    assert r.status_code == 200, (name, r.get_json())
    assert r.get_json()["kind"] == kind


# ── what never gets in ─────────────────────────────────────────────────────

def test_a_file_over_the_cap_is_refused_before_it_is_kept(client, folders):
    r = send(client, device(), "big.pdf", PDF + b"\x00" * pc_inbox.MAX_BYTES)
    assert r.status_code == 413
    assert inbox_names(folders) == [] and staged(folders) == []


@pytest.mark.parametrize("name", ["setup.exe", "run.bat", "script.ps1", "page.js", "link.lnk", "install.msi",
                                  "bundle.zip", "macro.docm", "app.apk", "screen.scr", "page.html", "image.svg",
                                  "noext", "report.pdf.exe"])
def test_a_kind_off_the_list_is_refused(client, folders, name):
    r = send(client, device(), name, PDF)
    assert r.status_code == 415 and r.get_json()["code"] == "kind_not_allowed", name
    assert inbox_names(folders) == [] and staged(folders) == []


@pytest.mark.parametrize("name,body", [("photo.png", PDF), ("report.pdf", b"MZ\x90\x00" + b"\x00" * 40),
                                       ("notes.txt", b"text\x00with a nul"), ("letter.docx", docx(macro=True)),
                                       ("letter.docx", PDF), ("song.mp3", PDF)])
def test_bytes_that_do_not_match_their_kind_are_refused(client, folders, name, body):
    r = send(client, device(), name, body)
    assert r.status_code == 415 and r.get_json()["code"] == "kind_mismatch", name
    assert inbox_names(folders) == []


@pytest.mark.parametrize("name", ["../../evil.pdf", "..\\..\\evil.pdf", "C:\\Windows\\evil.pdf", "/etc/evil.pdf",
                                  "CON.pdf", "a\u202ebd.pdf", "  .pdf", "x" * 300 + ".pdf", "nul .pdf",
                                  "trailing dots....pdf", "tab\tname.pdf"])
def test_a_hostile_name_is_sanitised_and_never_leaves_the_inbox(client, folders, name):
    r = send(client, device(), name, PDF)
    assert r.status_code == 200, (name, r.get_json())
    (saved,) = inbox_names(folders)
    assert (folders.inbox / saved).resolve().parent == folders.inbox.resolve()
    assert len(saved) <= pc_inbox.NAME_MAX and saved.endswith(".pdf")
    assert not any(c in saved for c in '<>:"/\\|?*\t\u202e') and saved.split(" ", 2)[-1] not in ("CON.pdf", "nul .pdf")
    assert not (folders.base / "evil.pdf").exists()


def test_a_missing_name_is_refused(client, folders):
    assert send(client, device(), None, PDF).status_code == 400


# ── the scan ───────────────────────────────────────────────────────────────

def test_a_file_the_scan_flags_is_deleted_never_delivered(client, folders, monkeypatch):
    monkeypatch.setattr(pc_inbox, "_scan", lambda path: "threat")
    r = send(client, device(), "Report.pdf", PDF)
    assert r.status_code == 422 and r.get_json()["code"] == "threat"
    assert inbox_names(folders) == [] and staged(folders) == []


def test_when_no_scan_can_run_the_file_stays_held_never_delivered(client, folders, monkeypatch):
    monkeypatch.setattr(pc_inbox, "_scan", lambda path: "unavailable")
    r = send(client, device(), "Report.pdf", PDF)
    assert r.status_code == 503 and r.get_json()["code"] == "scan_unavailable"
    assert inbox_names(folders) == [] and len(staged(folders)) == 1


def test_the_scan_reads_the_staged_file_never_the_inbox(client, folders, monkeypatch):
    seen = []
    monkeypatch.setattr(pc_inbox, "_scan", lambda path: seen.append(path) or "clean")
    send(client, device(), "Report.pdf", PDF)
    (p,) = seen
    assert os.path.dirname(str(p)) == str(folders.staging)


# ── one at a time, and not too many ────────────────────────────────────────

def test_one_file_at_a_time_per_device(client, folders):
    dev = device()
    pc_inbox._BUSY.add(dev.id)
    r = send(client, dev, "Report.pdf", PDF)
    assert r.status_code == 409 and inbox_names(folders) == []


def test_too_many_files_in_an_hour_slow_down(client, folders):
    dev = device()
    for _ in range(pc_inbox.PER_HOUR):
        assert send(client, dev, "Report.pdf", PDF).status_code == 200
    assert send(client, dev, "Report.pdf", PDF).status_code == 429


# ── the record Governance reads ────────────────────────────────────────────

@pytest.mark.parametrize("scan,outcome", [("clean", "kept"), ("threat", "refused"), ("unavailable", "held")])
def test_each_file_is_recorded_with_where_it_came_from_and_never_its_name(client, folders, monkeypatch, scan, outcome):
    monkeypatch.setattr(pc_inbox, "_scan", lambda path: scan)
    send(client, device(kind="tablet"), "Secret plan.pdf", PDF)
    (kind, fields), = [r for r in folders.rows if r[0] == "file_received"]
    assert fields["device"] == "tablet" and fields["outcome"] == outcome
    assert fields["type"] == "pdf" and fields["size"] == len(PDF)
    assert "Secret" not in json.dumps(fields) and "plan" not in json.dumps(fields)


def test_a_refused_kind_is_recorded_too(client, folders):
    send(client, device(), "setup.exe", PDF)
    assert [(k, f["outcome"]) for k, f in folders.rows if k == "file_received"] == [("file_received", "refused")]


def test_a_chunked_upload_with_no_length_is_still_capped(client, folders):
    # no Content-Length to refuse early: the read itself stops at the cap
    dev = device()
    headers = dict(shared.auth(shared.open_session(client, dev)))
    headers.update({"Content-Type": "application/octet-stream", "Transfer-Encoding": "chunked"})
    big = io.BytesIO(PDF + b"\x00" * (pc_inbox.MAX_BYTES + 10))
    r = client.post("/tv/v1/files/inbox?name=big.pdf", input_stream=big, headers=headers,
                    environ_base={"wsgi.input_terminated": True})      # what a server sets for a chunked body
    assert r.status_code == 413
    assert inbox_names(folders) == [] and staged(folders) == []


@pytest.mark.parametrize("name,ends", [(r"C:\Windows\evil.pdf", " evil.pdf"), ("../../up/evil.pdf", " evil.pdf"),
                                       (r"folder/sub\Report.pdf", " Report.pdf")])
def test_only_the_base_name_is_kept(client, folders, name, ends):
    saved = send(client, device(), name, PDF).get_json()["name"]
    assert saved.endswith(ends) and saved.count(" ") == ends.count(" ") + 1, saved

def test_reserved_characters_never_reach_the_name():
    # critic 16:05 M2: dropping the reserved-character rule must fail a test (the route alone may still save on some systems)
    assert pc_inbox.clean_name('a<b>c:d"e|f?g*h.pdf') == ("abcdefgh", "pdf")
    assert pc_inbox.clean_name('<>:"|?*.pdf') == ("file", "pdf")
