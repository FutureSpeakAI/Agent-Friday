"""Opening a PC file on an owner's phone or tablet, read-only, by handle (MP-5b, decision D5 = c).

Spec: ftv/program/specs/MOBILE_FULL_PARITY_STORM_2026-11-28.md, section 5.3. Routes (tv_gateway/pc_files_open.py):

    POST   /tv/v1/files/unlock/challenge   {root}: a nonce for opening one "unlock" root (approving device only)
    POST   /tv/v1/files/unlock             {root, nonce, time, sig} signed by the approval key -> a short grant
    DELETE /tv/v1/files/unlock             the device leaves: its grant in HEADER ends now
    GET    /tv/v1/files/raw?h=<handle>     the file's bytes, in ranges of at most MAX_CHUNK
    GET    /tv/v1/files/preview?h=<handle> a small JPEG of an image file

These tests hold: a file is reached only by a handle the PC minted for that device and that day; Creations opens with
the pc_files right alone, while Documents, Desktop, Downloads and Projects open only with a live grant from a fresh
device unlock for that root, that device, and at most OPEN_TTL_S; the grant comes only from the approval key's
signature over a nonce spent before the signature is looked at; every open re-checks the folder rules (hidden, secret,
Friday's own data, marked private); bytes go in capped ranges; only images, audio, video and PDF are shown inline
(never SVG or HTML), everything else is an attachment with nosniff and a sandbox; a preview is a small JPEG of an
image and never a decoded bomb; one receipt per open from byte 0 with the handle, size and kind, never the name or a
path. Synthetic data only.
"""
import base64
import io
import json
import time

import pytest
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec

from agent_friday.services import approvals as ap, device_pairing, file_grants, studio_files
from agent_friday.tv_gateway import household, pairing, pc_files, pc_files_open, pc_read
from tests.desk_press_support import pressed
from tests.ledger_support import rows, text
from tests.unit import test_pc_files as files_tests
from tests.unit import test_tv_pc_approve_decide as approve_decide
from tests.unit import test_tv_pc_read as shared

client = approve_decide.client
_clean = approve_decide._clean
tree = files_tests.tree

# Stephen 12-08: a risky card needs a device unlock. The approval-key card the owner presses at the PC is
# classed risky, so that press is confirmed with Windows Hello (a synthetic Verified, tests/conftest).
pytestmark = pytest.mark.usefixtures("hello_verified")

PNG = b"\x89PNG\r\n\x1a\n" + b"\x00" * 64


@pytest.fixture(autouse=True)
def _open_state(monkeypatch, tree):
    monkeypatch.setattr(pc_read, "_AUDITED", {})
    pc_files_open.reset_for_tests()
    (tree.roots["creations"] / "poster.png").write_bytes(PNG)
    (tree.roots["documents"] / "big.bin").write_bytes(bytes(range(256)) * 40)          # 10240 bytes
    (tree.roots["documents"] / "page.html").write_text("<script>alert(1)</script>")
    (tree.roots["documents"] / "logo.svg").write_text("<svg xmlns='http://www.w3.org/2000/svg'><script/></svg>")
    (tree.roots["downloads"] / "song.mp3").write_bytes(b"ID3" + b"\x00" * 32)
    yield
    pc_files_open.reset_for_tests()


#: What a key asks for on every use: the device's own unlock (PIN, or a fingerprint or face), a fingerprint alone, or nothing.
DEVICE, FINGERPRINT_ONLY, NO_AUTH = "device", "fingerprint_only", "no_auth"
KEY_BODY = {DEVICE: {"biometric": False, "unlock": "device", "per_use": True},
            FINGERPRINT_ONLY: {"biometric": True}, NO_AUTH: {"biometric": False}}


class Owner(approve_decide.Enrolled):
    """An owner phone that may approve (an active approval key of the given kind) and holds pc_files."""

    def __init__(self, client, files=True, key=DEVICE, kind="phone"):
        self.client = client
        self.token = None
        self.tv = approve_decide.FakeTv()
        device_pairing.add_device(self.tv.spki, name="Stephen's phone", kind=kind)
        household.bind_device(self.tv.id, "stephen")
        device_pairing.set_right(self.tv.id, "pc_read", True)
        self.id = self.tv.id
        self.key = ec.generate_private_key(ec.SECP256R1())
        self.enrol(key)
        if files:
            device_pairing.set_right(self.id, "pc_files", True)

    def enrol(self, key):
        """A new approval key of this kind, made active by the owner's press at the PC."""
        self.key = ec.generate_private_key(ec.SECP256R1())
        spki = self.key.public_key().public_bytes(serialization.Encoding.DER,
                                                  serialization.PublicFormat.SubjectPublicKeyInfo)
        r = self.post("/tv/v1/approvals/key", {"spki": base64.b64encode(spki).decode(), **KEY_BODY[key]})
        assert r.status_code in (200, 202), r.get_json()
        [card] = [c for c in ap.list_approvals(status="pending") if c.get("kind") == pairing.RIGHT_KIND]
        with pressed():
            ap.decide_with_outcome(card["approval_id"], "approve", decided_by="owner:ui")
        active = device_pairing.approval_key(device_pairing.get_device(self.id))
        assert active is not None and active.biometric == (key == FINGERPRINT_ONLY)
        assert active.unlock == ("device" if key == DEVICE else None)

    def get(self, path, grant=None):
        headers = dict(self.session())
        if grant:
            headers[pc_files_open.HEADER] = grant
        return self.client.get(path, headers=headers)

    def delete(self, path, grant):
        return self.client.delete(path, headers={**self.session(), pc_files_open.HEADER: grant})

    def roots(self):
        r = self.get("/tv/v1/files")
        assert r.status_code == 200, r.get_json()
        return {x["label"]: x["handle"] for x in r.get_json()["roots"]}

    def handle(self, label, name):
        r = self.get("/tv/v1/files/list?in=%s" % self.roots()[label])
        assert r.status_code == 200, r.get_json()
        [e] = [e for e in r.get_json()["entries"] if e["name"] == name]
        return e["handle"]

    def unlock(self, label, *, when=None, sign_root=None, key=None, nonce=None):
        root = self.roots()[label]
        ch = self.post("/tv/v1/files/unlock/challenge", {"root": root})
        assert ch.status_code == 200, ch.get_json()
        c = ch.get_json()
        when = when if when is not None else int(time.time())
        action = c["action"] if sign_root is None else pc_files_open.SIGN_PREFIX + sign_root
        fp = c["action_fp"] if sign_root is None else pc_files_open.open_fp(sign_root)
        message = pc_files_open.av.signing_message(action, fp, nonce or c["nonce"], self.id, when)
        sig = base64.b64encode((key or self.key).sign(message, ec.ECDSA(hashes.SHA256()))).decode()
        return self.post("/tv/v1/files/unlock", {"root": root, "nonce": nonce or c["nonce"], "time": when,
                                                 "sig": sig}), c

    def grant(self, label):
        r, _ = self.unlock(label)
        assert r.status_code == 200, r.get_json()
        return r.get_json()["grant"]


def raw(dev, handle, grant=None, rng=None):
    headers = dict(dev.session())
    if grant:
        headers[pc_files_open.HEADER] = grant
    if rng:
        headers["Range"] = rng
    return dev.client.get("/tv/v1/files/raw?h=%s" % handle, headers=headers)


# ── who ────────────────────────────────────────────────────────────────────

def test_without_the_files_right_nothing_opens(client):
    dev = Owner(client)
    h = dev.handle("Creations", "poster.png")
    device_pairing.set_right(dev.id, "pc_files", False)
    r = raw(dev, h)
    assert r.status_code == 403 and r.get_json()["code"] == "needs_right"


def test_a_device_that_cannot_approve_gets_no_unlock(client):
    dev = shared.paired()
    device_pairing.set_right(dev.id, "pc_files", True)
    token = shared.open_session(client, dev)
    roots = {x["label"]: x["handle"] for x in client.get("/tv/v1/files", headers=shared.auth(token)).get_json()["roots"]}
    r = client.post("/tv/v1/files/unlock/challenge", json={"root": roots["Documents"]}, headers=shared.auth(token))
    assert r.status_code == 403


# ── the open tier ──────────────────────────────────────────────────────────

def test_a_creation_opens_with_the_files_right_alone(client):
    dev = Owner(client)
    r = raw(dev, dev.handle("Creations", "poster.png"))
    assert r.status_code == 200 and r.get_data() == PNG
    assert r.mimetype == "image/png" and "attachment" not in r.headers.get("Content-Disposition", "")
    assert r.headers["X-Content-Type-Options"] == "nosniff" and r.headers["Cache-Control"] == "no-store"


# ── the unlock tier ────────────────────────────────────────────────────────

def test_a_document_without_a_grant_asks_for_an_unlock_and_reads_nothing(client, monkeypatch):
    dev = Owner(client)
    h = dev.handle("Documents", "Report.pdf")
    opened = []
    monkeypatch.setattr(pc_files_open, "_read_range", lambda *a, **k: opened.append(a) or b"")
    r = raw(dev, h)
    assert r.status_code == 403 and r.get_json()["code"] == "needs_unlock"
    assert r.get_json()["unlock"] == dev.roots()["Documents"]
    assert opened == [] and rows("file_opened") == []


def test_a_fresh_unlock_opens_that_root_for_that_device(client):
    dev = Owner(client)
    grant = dev.grant("Documents")
    r = raw(dev, dev.handle("Documents", "Report.pdf"), grant)
    assert r.status_code == 200 and r.get_data() == b"%PDF-1.4 sample" and r.mimetype == "application/pdf"
    assert "attachment" not in r.headers.get("Content-Disposition", "")
    assert raw(dev, dev.handle("Documents", "notes.txt"), grant).status_code == 200


def test_a_grant_for_one_root_opens_no_other(client):
    dev = Owner(client)
    grant = dev.grant("Documents")
    r = raw(dev, dev.handle("Downloads", "song.mp3"), grant)
    assert r.status_code == 403 and r.get_json()["code"] == "needs_unlock"


def test_a_grant_is_for_the_device_that_unlocked(client):
    mine, other = Owner(client), Owner(client)
    grant = mine.grant("Documents")
    r = raw(other, other.handle("Documents", "Report.pdf"), grant)
    assert r.status_code == 403 and r.get_json()["code"] == "needs_unlock"


def test_a_grant_ends_after_its_time(client, monkeypatch):
    dev = Owner(client)
    grant = dev.grant("Documents")
    h = dev.handle("Documents", "Report.pdf")
    later = time.time() + pc_files_open.OPEN_TTL_S + 1
    monkeypatch.setattr(pc_files_open, "_now", lambda: later)
    assert raw(dev, h, grant).status_code == 403
    assert pc_files_open.OPEN_TTL_S <= 600


def test_leaving_ends_the_grant_now(client):
    dev = Owner(client)
    grant = dev.grant("Documents")
    assert dev.delete("/tv/v1/files/unlock", grant).status_code == 200
    assert raw(dev, dev.handle("Documents", "Report.pdf"), grant).status_code == 403


def test_withdrawing_the_approving_right_closes_the_grant(client):
    dev = Owner(client)
    grant = dev.grant("Documents")
    device_pairing.set_right(dev.id, "pc_approve", False)
    assert raw(dev, dev.handle("Documents", "Report.pdf"), grant).status_code == 403


def test_a_signature_for_another_root_opens_nothing(client):
    dev = Owner(client)
    r, _ = dev.unlock("Documents", sign_root="downloads")
    assert r.status_code in (400, 401, 403) and "grant" not in (r.get_json() or {})


def test_a_signature_by_another_key_opens_nothing(client):
    dev = Owner(client)
    r, _ = dev.unlock("Documents", key=ec.generate_private_key(ec.SECP256R1()))
    assert r.status_code in (401, 403) and "grant" not in (r.get_json() or {})


def test_a_nonce_is_spent_once(client):
    dev = Owner(client)
    r, c = dev.unlock("Documents")
    assert r.status_code == 200
    again, _ = dev.unlock("Documents", nonce=c["nonce"])
    assert again.status_code != 200 and "grant" not in (again.get_json() or {})


def test_an_old_signature_opens_nothing(client):
    dev = Owner(client)
    r, _ = dev.unlock("Documents", when=int(time.time()) - 3600)
    assert r.status_code != 200 and "grant" not in (r.get_json() or {})


def test_an_approving_device_without_the_files_right_gets_no_unlock(client):
    dev = Owner(client)
    root = dev.roots()["Documents"]
    device_pairing.set_right(dev.id, "pc_files", False)
    r = dev.post("/tv/v1/files/unlock/challenge", {"root": root})
    assert r.status_code == 403 and "nonce" not in (r.get_json() or {})


@pytest.mark.parametrize("key", [FINGERPRINT_ONLY, NO_AUTH])
def test_a_key_that_is_not_the_devices_own_unlock_gets_no_challenge(client, key):
    """MOBILE-PARITY 19:10: only a key the device's own unlock opens on every use (PIN, or a fingerprint or face)
    may open these folders; a fingerprint-only key and a key that asks for nothing are refused, as for the vault."""
    dev = Owner(client, key=key)
    r = dev.post("/tv/v1/files/unlock/challenge", {"root": dev.roots()["Documents"]})
    assert r.status_code == 403 and r.get_json()["code"] == "needs_device_unlock_key"
    assert "nonce" not in r.get_json()


@pytest.mark.parametrize("key", [FINGERPRINT_ONLY, NO_AUTH])
def test_a_signature_from_a_key_that_is_not_the_devices_own_unlock_opens_nothing(client, monkeypatch, key):
    """Even with a nonce in hand (minted while the key was a device-unlock key), the opening re-checks the key."""
    dev = Owner(client, key=key)
    root = dev.roots()["Documents"]
    challenge = pc_files_open.av.mint(dev.id, pc_files_open.SIGN_PREFIX + "documents", pc_files_open.open_fp("documents"))
    when = int(time.time())
    message = pc_files_open.av.signing_message(pc_files_open.SIGN_PREFIX + "documents", pc_files_open.open_fp("documents"),
                                               challenge.nonce, dev.id, when)
    sig = base64.b64encode(dev.key.sign(message, ec.ECDSA(hashes.SHA256()))).decode()
    r = dev.post("/tv/v1/files/unlock", {"root": root, "nonce": challenge.nonce, "time": when, "sig": sig})
    assert r.status_code == 403 and "grant" not in (r.get_json() or {})
    assert rows("files_unlocked") == []


@pytest.mark.parametrize("key", [FINGERPRINT_ONLY, NO_AUTH])
def test_a_grant_ends_when_the_key_stops_being_the_devices_own_unlock(client, key):
    dev = Owner(client)
    grant = dev.grant("Documents")
    h = dev.handle("Documents", "Report.pdf")
    assert raw(dev, h, grant).status_code == 200
    dev.enrol(key)
    r = raw(dev, h, grant)
    assert r.status_code == 403 and r.get_json()["code"] == "needs_unlock"


def test_a_fingerprint_key_is_refused_even_if_it_names_the_device_unlock(client, monkeypatch):
    """The vault's rule exactly: biometric (fingerprint-only) refuses whatever unlock the record names."""
    dev = Owner(client)
    real = device_pairing.approval_key(device_pairing.get_device(dev.id))
    monkeypatch.setattr(device_pairing, "approval_key", lambda d: device_pairing.ApprovalKey(
        real.spki, True, False, device_pairing.DEVICE_UNLOCK) if d else None)
    r = dev.post("/tv/v1/files/unlock/challenge", {"root": dev.roots()["Documents"]})
    assert r.status_code == 403 and r.get_json()["code"] == "needs_device_unlock_key"


def test_a_device_unlock_key_on_a_tablet_opens_too(client):
    dev = Owner(client, kind="tablet")
    assert raw(dev, dev.handle("Documents", "Report.pdf"), dev.grant("Documents")).status_code == 200


def test_only_an_unlock_root_has_an_unlock(client):
    dev = Owner(client)
    for handle in (dev.roots()["Creations"], dev.handle("Documents", "Taxes"), "f" + "0" * 24):
        r = dev.post("/tv/v1/files/unlock/challenge", {"root": handle})
        assert r.status_code == 404, handle
    assert dev.post("/tv/v1/files/unlock/challenge", {"root": "../Documents"}).status_code == 400


def test_every_unlock_is_receipted_without_a_path(client, tree):
    dev = Owner(client)
    dev.grant("Documents")
    [rec] = rows("files_unlocked")
    assert rec["root"] == "Documents" and str(tree.base) not in json.dumps(rec)


# ── handles and the folder rules ───────────────────────────────────────────

def test_a_value_that_is_not_a_handle_is_refused_before_the_disk(client):
    dev = Owner(client)
    for bad in ("../../Windows/win.ini", "C:%5CUsers", "", "f123"):
        assert raw(dev, bad).status_code == 400, bad


def test_a_folder_or_another_devices_handle_does_not_open(client):
    mine, other = Owner(client), Owner(client)
    grant = mine.grant("Documents")
    assert raw(mine, mine.handle("Documents", "Taxes"), grant).status_code == 404
    assert raw(mine, other.handle("Creations", "poster.png")).status_code == 404


def test_a_folder_handle_is_refused_before_the_disk(client, monkeypatch):
    dev = Owner(client)
    grant = dev.grant("Documents")
    h = dev.handle("Documents", "Taxes")
    looked = []
    real = studio_files.resolve
    monkeypatch.setattr(studio_files, "resolve", lambda *a, **k: looked.append(a) or real(*a, **k))
    assert raw(dev, h, grant).status_code == 404
    assert dev.get("/tv/v1/files/preview?h=%s" % h, grant=grant).status_code == 404
    assert looked == []


def test_a_file_marked_private_after_it_was_listed_does_not_open(client, monkeypatch):
    dev = Owner(client)
    grant = dev.grant("Documents")
    h = dev.handle("Documents", "notes.txt")
    monkeypatch.setattr(file_grants, "check_grant",
                        lambda p: type("G", (), {"state": "denied" if "notes" in str(p) else "unset"})())
    assert raw(dev, h, grant).status_code == 404


def test_a_file_swapped_for_a_folder_does_not_open(client, tree):
    dev = Owner(client)
    grant = dev.grant("Documents")
    h = dev.handle("Documents", "notes.txt")
    (tree.roots["documents"] / "notes.txt").unlink()
    (tree.roots["documents"] / "notes.txt").mkdir()
    assert raw(dev, h, grant).status_code == 404


# ── bytes ──────────────────────────────────────────────────────────────────

def test_bytes_go_in_capped_ranges(client, monkeypatch):
    monkeypatch.setattr(pc_files_open, "MAX_CHUNK", 4096)
    dev = Owner(client)
    grant = dev.grant("Documents")
    h = dev.handle("Documents", "big.bin")
    whole = bytes(range(256)) * 40
    first = raw(dev, h, grant)
    assert first.status_code == 206 and first.get_data() == whole[:4096]
    assert first.headers["Content-Range"] == "bytes 0-4095/10240" and first.headers["Accept-Ranges"] == "bytes"
    piece = raw(dev, h, grant, "bytes=5-9")
    assert piece.status_code == 206 and piece.get_data() == whole[5:10]
    assert piece.headers["Content-Range"] == "bytes 5-9/10240"
    greedy = raw(dev, h, grant, "bytes=0-")
    assert len(greedy.get_data()) == 4096
    tail = raw(dev, h, grant, "bytes=-100")
    assert tail.get_data() == whole[-100:] and tail.headers["Content-Range"] == "bytes 10140-10239/10240"
    past = raw(dev, h, grant, "bytes=20000-20010")
    assert past.status_code == 416 and past.headers["Content-Range"] == "bytes */10240"


def test_the_cap_matches_the_media_route():
    assert pc_files_open.MAX_CHUNK == pc_read.MAX_FILE_CHUNK == 8 * 1024 * 1024


@pytest.mark.parametrize("name", ["notes.txt", "page.html", "logo.svg", "big.bin"])
def test_anything_but_image_audio_video_or_pdf_is_an_attachment(client, name):
    dev = Owner(client)
    grant = dev.grant("Documents")
    r = raw(dev, dev.handle("Documents", name), grant)
    assert r.status_code in (200, 206)
    assert r.headers["Content-Disposition"] == "attachment"
    assert r.headers["X-Content-Type-Options"] == "nosniff"
    assert "sandbox" in r.headers["Content-Security-Policy"]
    assert not r.mimetype.startswith("text/html") and r.mimetype != "image/svg+xml"


def test_audio_plays_inline(client):
    dev = Owner(client)
    grant = dev.grant("Downloads")
    r = raw(dev, dev.handle("Downloads", "song.mp3"), grant)
    assert r.status_code == 200 and r.mimetype == "audio/mpeg"
    assert "attachment" not in r.headers.get("Content-Disposition", "")


def test_no_header_names_the_file_or_a_path(client, tree):
    dev = Owner(client)
    grant = dev.grant("Documents")
    r = raw(dev, dev.handle("Documents", "notes.txt"), grant)
    blob = json.dumps(dict(r.headers))
    assert "notes" not in blob and str(tree.base).replace("\\", "\\\\") not in blob


# ── receipts ───────────────────────────────────────────────────────────────

def test_one_receipt_per_open_from_byte_zero_never_the_name(client, tree, monkeypatch):
    monkeypatch.setattr(pc_files_open, "MAX_CHUNK", 4096)
    dev = Owner(client)
    grant = dev.grant("Documents")
    h = dev.handle("Documents", "big.bin")
    raw(dev, h, grant)
    raw(dev, h, grant, "bytes=4096-8191")
    [rec] = rows("file_opened")
    assert rec["handle"] == h and rec["size"] == 10240 and rec["file_kind"] == "bin" and rec["tier"] == "unlock"
    blob = text("file_opened")
    assert "big.bin" not in blob and str(tree.base).replace("\\", "\\\\") not in blob


# ── previews ───────────────────────────────────────────────────────────────

def _jpeg_like(size=(1600, 900)):
    from PIL import Image
    buf = io.BytesIO()
    Image.new("RGB", size, (40, 90, 160)).save(buf, "PNG")
    return buf.getvalue()


def test_a_preview_is_a_small_jpeg_of_an_image(client, tree):
    pytest.importorskip("PIL")
    (tree.roots["creations"] / "wide.png").write_bytes(_jpeg_like())
    dev = Owner(client)
    r = dev.get("/tv/v1/files/preview?h=%s" % dev.handle("Creations", "wide.png"))
    assert r.status_code == 200 and r.mimetype == "image/jpeg"
    from PIL import Image
    w, h = Image.open(io.BytesIO(r.get_data())).size
    assert max(w, h) <= pc_files_open.PREVIEW_EDGE and r.headers["Cache-Control"] == "no-store"


def test_a_preview_needs_the_same_unlock(client, tree):
    pytest.importorskip("PIL")
    (tree.roots["documents"] / "scan.png").write_bytes(_jpeg_like((40, 40)))
    dev = Owner(client)
    h = dev.handle("Documents", "scan.png")
    r = dev.get("/tv/v1/files/preview?h=%s" % h)
    assert r.status_code == 403 and r.get_json()["code"] == "needs_unlock"
    assert dev.get("/tv/v1/files/preview?h=%s" % h, grant=dev.grant("Documents")).status_code == 200


def test_a_file_that_is_not_an_image_has_no_preview(client):
    dev = Owner(client)
    grant = dev.grant("Documents")
    for name in ("notes.txt", "logo.svg", "Report.pdf"):
        r = dev.get("/tv/v1/files/preview?h=%s" % dev.handle("Documents", name), grant=grant)
        assert r.status_code == 404 and r.get_json()["code"] == "no_preview", name


def test_a_decompression_bomb_is_refused(client, tree, monkeypatch):
    pytest.importorskip("PIL")
    monkeypatch.setattr(pc_files_open, "PREVIEW_PIXELS_MAX", 100 * 100)
    (tree.roots["creations"] / "bomb.png").write_bytes(_jpeg_like((400, 400)))
    dev = Owner(client)
    r = dev.get("/tv/v1/files/preview?h=%s" % dev.handle("Creations", "bomb.png"))
    assert r.status_code in (404, 413) and r.mimetype != "image/jpeg"


def test_a_preview_reads_no_more_than_its_cap(client, tree, monkeypatch):
    monkeypatch.setattr(pc_files_open, "PREVIEW_SOURCE_MAX", 10)
    dev = Owner(client)
    r = dev.get("/tv/v1/files/preview?h=%s" % dev.handle("Creations", "poster.png"))
    assert r.status_code == 413 and r.get_json()["code"] == "too_big"


# ── wiring ─────────────────────────────────────────────────────────────────

def test_the_routes_are_served(client):
    rules = {r.rule for r in client.application.url_map.iter_rules()}
    for rule in ("/tv/v1/files/raw", "/tv/v1/files/preview", "/tv/v1/files/unlock", "/tv/v1/files/unlock/challenge"):
        assert rule in rules
    assert pc_files_open.SIGN_PREFIX not in (pc_files.HANDLE.pattern, "wsopen:")
