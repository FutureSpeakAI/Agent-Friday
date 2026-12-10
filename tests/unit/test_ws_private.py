"""A private workspace opens on a device only after a fresh device unlock the PC checks (MP-3b part 2a, decision D2a).

Spec: ftv/program/specs/MOBILE_FULL_PARITY_STORM_2026-11-28.md, section 3.4 (O2a). Dispatch 2026-11-28: "Private ones need
device unlock" on every opening (BIOMETRIC_STRONG | DEVICE_CREDENTIAL on the phone, never fingerprint-only). Routes
(tv_gateway/ws_private.py):

    POST   /tv/v1/workspaces/<ws>/unlock/challenge   a nonce for one opening (approving device, private block only)
    POST   /tv/v1/workspaces/<ws>/unlock             {nonce, time, sig} signed by the approval key -> a short grant
    DELETE /tv/v1/workspaces/<ws>/unlock             the device leaves: its grant ends now

These tests hold: with no live grant a private workspace's view, list, search, item and changes are 404 and nothing is
read; the grant comes only from the approval key's signature over a nonce spent before the signature is looked at, in the
time window; it opens that workspace for that device only, for at most OPEN_TTL_S; leaving ends it; a device without the
approving right or key gets no challenge; a workspace that is not private has no unlock; the list marks a private one,
and its live line says nothing; every opening is receipted. Synthetic data only.
"""
import base64
import hashlib
import time

import pytest
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec

from agent_friday.services import approvals as ap, device_pairing
from agent_friday.tv_gateway import approval_verify as av
from agent_friday.tv_gateway import household, pairing, ws_code, ws_content, ws_device, ws_private
from tests.desk_press_support import pressed
from tests.unit import test_tv_pc_approve_decide as approve_decide

#: What a key asks for on every use: the device's own unlock (PIN, or a fingerprint or face), a fingerprint alone, or nothing.
DEVICE, FINGERPRINT_ONLY, NO_AUTH = "device", "fingerprint_only", "no_auth"
KEY_BODY = {DEVICE: {"biometric": False, "unlock": "device", "per_use": True},
            FINGERPRINT_ONLY: {"biometric": True}, NO_AUTH: {"biometric": False}}


class Enrolled(approve_decide.Enrolled):
    """An owner phone that may approve, with an active approval key of the given kind (a device-unlock key unless
    said; before 12-03 these tests inherited a fingerprint-only key, which hid the finding below)."""

    def __init__(self, client, key=DEVICE, kind="phone"):
        self.client = client
        self.token = None
        self.tv = approve_decide.FakeTv()
        device_pairing.add_device(self.tv.spki, name="Stephen's phone", kind=kind)
        household.bind_device(self.tv.id, "stephen")
        device_pairing.set_right(self.tv.id, "pc_read", True)
        self.id = self.tv.id
        self.enrol(key)

    def enrol(self, key):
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
# the shared fixtures, bound by name so pytest finds them in this module
client = approve_decide.client
_clean = approve_decide._clean

# Stephen 12-08: a risky card needs a device unlock. The approval-key card a phone enrols on is classed risky,
# so the owner's press at the PC is confirmed with Windows Hello (a synthetic Verified, tests/conftest).
pytestmark = pytest.mark.usefixtures("hello_verified")

WS = "code"
READS = ("view", "list", "search?q=garden", "changes")


def repo(name):
    return {"ref": "repo:" + name, "kind": "repo", "title": name, "line": "main · clean", "when": None,
            "state": "clean", "thumb": None, "lives_on": "pc", "sensitivity": "private", "taint": None}


@pytest.fixture(autouse=True)
def private_code(monkeypatch, tmp_path):
    from agent_friday.services import a2ui_store as store
    monkeypatch.setattr(store, "VIEWS_DIR", tmp_path / "liquid" / "views")
    real = ws_device.device_block

    def marked(manifest):
        block = real(manifest)
        if block is not None and (manifest or {}).get("id") == WS:
            block = {**block, "sensitivity": "private"}
        return block
    monkeypatch.setattr(ws_device, "device_block", marked)
    reads = {"n": 0}

    def pages(sensitivity):
        reads["n"] += 1
        return [repo("garden"), repo("kite")]
    monkeypatch.setattr(ws_code, "pages", pages)
    ws_private.reset_for_tests()
    return reads


def fp(ws):
    return hashlib.sha256(("open|" + ws).encode("utf-8")).hexdigest()


def unlock(dev, ws=WS, *, when=None, tamper_ws=None, key=None):
    ch = dev.post("/tv/v1/workspaces/%s/unlock/challenge" % ws, {})
    assert ch.status_code == 200, ch.get_json()
    c = ch.get_json()
    when = when if when is not None else int(time.time())
    signed = tamper_ws or ws
    message = av.signing_message(ws_private.SIGN_PREFIX + signed, fp(signed), c["nonce"], dev.id, when)
    sig = base64.b64encode((key or dev.key).sign(message, ec.ECDSA(hashes.SHA256()))).decode()
    return dev.post("/tv/v1/workspaces/%s/unlock" % ws, {"nonce": c["nonce"], "time": when, "sig": sig}), c


def read(dev, path, grant=None, ws=WS):
    headers = dict(dev.session())
    if grant:
        headers[ws_private.HEADER] = grant
    return dev.client.get("/tv/v1/workspaces/%s/%s" % (ws, path), headers=headers)


# ── closed until unlocked ──────────────────────────────────────────────────

def test_with_no_grant_a_private_workspace_answers_nothing_and_reads_nothing(client, private_code):
    dev = Enrolled(client)
    for path in READS:
        assert read(dev, path).status_code == 404, path
    assert private_code["n"] == 0


def test_a_signed_unlock_opens_it_for_this_device(client, private_code):
    dev = Enrolled(client)
    r, _ = unlock(dev)
    assert r.status_code == 200, r.get_json()
    body = r.get_json()
    assert body["ok"] is True and 0 < body["ttl_s"] <= ws_private.OPEN_TTL_S
    grant = body["grant"]
    got = read(dev, "list", grant)
    assert got.status_code == 200 and [row["title"] for row in got.get_json()["rows"]] == ["garden", "kite"]
    assert read(dev, "view", grant).status_code == 200


def test_a_grant_opens_only_its_own_workspace_and_device(client, monkeypatch):
    from agent_friday.tv_gateway import ws_news
    monkeypatch.setattr(ws_news, "pages", lambda sensitivity: [dict(repo("headline"), ref="news:1", kind="story")])
    dev, other = Enrolled(client), Enrolled(client)
    grant = unlock(dev)[0].get_json()["grant"]
    assert read(other, "list", grant).status_code == 404, "another device's grant opens nothing"
    assert read(dev, "list", grant, ws="news").status_code == 200, "news is not private: served as ever"
    real = ws_device.device_block

    def news_too(manifest):
        block = real(manifest)
        if block is not None and (manifest or {}).get("id") == "news":
            block = {**block, "sensitivity": "private"}
        return block
    monkeypatch.setattr(ws_device, "device_block", news_too)
    assert read(dev, "list", grant, ws="news").status_code == 404, "a code grant does not open news"


def test_a_grant_ends_at_its_time(client, monkeypatch):
    dev = Enrolled(client)
    grant = unlock(dev)[0].get_json()["grant"]
    later = time.time() + ws_private.OPEN_TTL_S + 1
    monkeypatch.setattr(ws_private, "_now", lambda: later)
    assert read(dev, "list", grant).status_code == 404


def test_leaving_ends_the_grant(client):
    dev = Enrolled(client)
    grant = unlock(dev)[0].get_json()["grant"]
    headers = {**dev.session(), ws_private.HEADER: grant}
    assert client.delete("/tv/v1/workspaces/%s/unlock" % WS, headers=headers).status_code == 200
    assert read(dev, "list", grant).status_code == 404


def test_a_made_up_grant_opens_nothing(client):
    dev = Enrolled(client)
    unlock(dev)
    for fake in ("x" * 32, "", "a" * 500):
        assert read(dev, "list", fake).status_code == 404, fake


# ── the unlock itself ──────────────────────────────────────────────────────

def test_a_signature_over_another_workspace_or_by_another_key_is_refused(client):
    dev = Enrolled(client)
    r, _ = unlock(dev, tamper_ws="news")
    assert r.status_code == 403 and r.get_json()["code"] == "bad_signature"
    r, _ = unlock(dev, key=ec.generate_private_key(ec.SECP256R1()))
    assert r.status_code == 403 and r.get_json()["code"] == "bad_signature"


def test_a_nonce_is_spent_once_even_by_a_bad_signature(client):
    dev = Enrolled(client)
    ch = dev.post("/tv/v1/workspaces/%s/unlock/challenge" % WS, {}).get_json()
    when = int(time.time())
    good = base64.b64encode(dev.key.sign(av.signing_message(ws_private.SIGN_PREFIX + WS, fp(WS), ch["nonce"], dev.id,
                                                            when), ec.ECDSA(hashes.SHA256()))).decode()
    bad = dev.post("/tv/v1/workspaces/%s/unlock" % WS, {"nonce": ch["nonce"], "time": when, "sig": "AAAA"})
    assert bad.status_code == 403
    replay = dev.post("/tv/v1/workspaces/%s/unlock" % WS, {"nonce": ch["nonce"], "time": when, "sig": good})
    assert replay.status_code == 403 and replay.get_json()["code"] == "bad_nonce"


def test_a_signature_out_of_the_time_window_is_refused(client):
    dev = Enrolled(client)
    r, _ = unlock(dev, when=int(time.time()) - av.TIME_WINDOW_S - 30)
    assert r.status_code == 403 and r.get_json()["code"] == "bad_time"


def test_a_device_that_may_not_approve_gets_no_challenge(client):
    dev = Enrolled(client)
    device_pairing.set_right(dev.id, "pc_approve", False)
    r = dev.post("/tv/v1/workspaces/%s/unlock/challenge" % WS, {})
    assert r.status_code == 403


@pytest.mark.parametrize("key", [FINGERPRINT_ONLY, NO_AUTH])
def test_a_key_that_is_not_the_devices_own_unlock_gets_no_challenge(client, key):
    """MOBILE-PARITY 12-03 19:10 (found on #1222, same class here): only a key the device's own unlock opens on every
    use (PIN, or a fingerprint or face) opens a private workspace; never fingerprint-only, never one that asks nothing."""
    dev = Enrolled(client, key=key)
    r = dev.post("/tv/v1/workspaces/%s/unlock/challenge" % WS, {})
    assert r.status_code == 403 and r.get_json()["code"] == "needs_device_unlock_key"
    assert "nonce" not in r.get_json()


@pytest.mark.parametrize("key", [FINGERPRINT_ONLY, NO_AUTH])
def test_a_signature_from_a_key_that_is_not_the_devices_own_unlock_opens_nothing(client, private_code, key):
    dev = Enrolled(client, key=key)
    c = av.mint(dev.id, ws_private.SIGN_PREFIX + WS, fp(WS))
    when = int(time.time())
    message = av.signing_message(ws_private.SIGN_PREFIX + WS, fp(WS), c.nonce, dev.id, when)
    sig = base64.b64encode(dev.key.sign(message, ec.ECDSA(hashes.SHA256()))).decode()
    r = dev.post("/tv/v1/workspaces/%s/unlock" % WS, {"nonce": c.nonce, "time": when, "sig": sig})
    assert r.status_code == 403 and "grant" not in (r.get_json() or {})


@pytest.mark.parametrize("key", [FINGERPRINT_ONLY, NO_AUTH])
def test_a_grant_ends_when_the_key_stops_being_the_devices_own_unlock(client, private_code, key):
    dev = Enrolled(client)
    r, _ = unlock(dev)
    grant = r.get_json()["grant"]
    assert read(dev, "view", grant).status_code == 200
    dev.enrol(key)
    assert read(dev, "view", grant).status_code == 404


def test_a_fingerprint_key_is_refused_even_if_it_names_the_device_unlock(client, monkeypatch):
    dev = Enrolled(client)
    real = device_pairing.approval_key(device_pairing.get_device(dev.id))
    monkeypatch.setattr(device_pairing, "approval_key", lambda d: device_pairing.ApprovalKey(
        real.spki, True, False, device_pairing.DEVICE_UNLOCK) if d else None)
    r = dev.post("/tv/v1/workspaces/%s/unlock/challenge" % WS, {})
    assert r.status_code == 403 and r.get_json()["code"] == "needs_device_unlock_key"


def test_a_workspace_that_is_not_private_has_no_unlock(client):
    dev = Enrolled(client)
    for ws in ("news", "health", "no-such", ".."):
        assert dev.post("/tv/v1/workspaces/%s/unlock/challenge" % ws, {}).status_code == 404, ws


def test_a_session_without_a_device_cannot_unlock(client):
    assert client.post("/tv/v1/workspaces/%s/unlock/challenge" % WS, json={}).status_code in (401, 403)


# ── what else knows ────────────────────────────────────────────────────────

def test_the_list_marks_a_private_workspace_and_its_live_line_says_nothing(client, private_code):
    dev = Enrolled(client)
    rows = dev.get("/tv/v1/workspaces").get_json()["workspaces"]
    code = next(w for w in rows if w["id"] == WS)
    assert code.get("private") is True and code.get("renderer") == "a2ui"
    assert all(w.get("private") is not True for w in rows if w["id"] != WS)
    assert private_code["n"] == 0, "the list and its live lines read nothing of a private workspace"


def test_every_opening_is_receipted(client, monkeypatch):
    seen = []
    monkeypatch.setattr(device_pairing, "_receipt", lambda kind, dev, **extra: seen.append((kind, extra)))
    dev = Enrolled(client)
    unlock(dev)
    assert ("workspace_unlocked", {"workspace": WS}) in [(k, {"workspace": e.get("workspace")}) for k, e in seen]


def test_grants_per_device_are_capped(client):
    dev = Enrolled(client)
    grants = [unlock(dev)[0].get_json()["grant"] for _ in range(ws_private.MAX_GRANTS + 2)]
    assert read(dev, "list", grants[-1]).status_code == 200
    assert read(dev, "list", grants[0]).status_code == 404, "the oldest grant ends when the cap is passed"


def test_withdrawing_the_approving_right_closes_a_live_grant(client):
    dev = Enrolled(client)
    grant = unlock(dev)[0].get_json()["grant"]
    assert read(dev, "list", grant).status_code == 200
    device_pairing.set_right(dev.id, "pc_approve", False)
    assert read(dev, "list", grant).status_code == 404, "the right is checked on every read, not only at the unlock"


def test_a_bad_signature_raises_the_devices_alarm(client, monkeypatch):
    seen = []
    monkeypatch.setattr(device_pairing, "note_bad_signature", lambda device_id: seen.append(device_id))
    dev = Enrolled(client)
    unlock(dev, key=ec.generate_private_key(ec.SECP256R1()))
    assert seen == [dev.id]
