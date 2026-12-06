"""A private workspace opens on an owner's phone or tablet only after a fresh device unlock the PC checks (decision D2a).

Spec: ftv/program/specs/MOBILE_FULL_PARITY_STORM_2026-11-28.md, section 3.4 (O2a). The phone opens its system prompt
(BIOMETRIC_STRONG | DEVICE_CREDENTIAL, never fingerprint-only) with the approval key as the prompt's CryptoObject, so the
key signs once, only right after he unlocks. The same nonce and signature checks as an approval (approval_verify) and a
signed workspace edit (ws_view) hold here:

    POST   /tv/v1/workspaces/<ws>/unlock/challenge   a nonce for one opening; an approving device and a private block only
    POST   /tv/v1/workspaces/<ws>/unlock             {nonce, time, sig}: nonce spent first, then the time window, then the
                                                     approval key's signature over SIGN_PREFIX + ws -> a grant
    DELETE /tv/v1/workspaces/<ws>/unlock             the device leaves; the grant in HEADER ends now

Only a key the device's own unlock opens on every use (its PIN, or a fingerprint or face; unlock "device", not
biometric) opens a private workspace, the vault's rule (vault_lock.unlock_refusal): a fingerprint-only key or a key that
asks for nothing gets no challenge, no grant, and loses a grant it holds (MOBILE-PARITY 12-03 19:10, found on #1222).
A grant opens that workspace for that device only, for at most OPEN_TTL_S, and lives only in this process (a restart
ends every grant). ws_content serves a private block only to a request carrying a live grant (unlocked()).
tests/unit/test_ws_private.py holds each rule.
"""
from __future__ import annotations

import hashlib
import re
import secrets
import threading
import time
from typing import Optional

from flask import Flask, Response, g, has_request_context, jsonify, request

from agent_friday.services import device_pairing
from agent_friday.tv_gateway import approval_verify as av
from agent_friday.tv_gateway import pc_read
from agent_friday.tv_gateway.approval_verify import Refusal, Rejected

SIGN_PREFIX = "wsopen:"
HEADER = "X-Friday-Open"
OPEN_TTL_S = 600
MAX_GRANTS = 4
PRIVATE = "private"
_GRANT = re.compile(r"^[A-Za-z0-9_-]{24,64}$")

_LOCK = threading.Lock()
#: grant -> (device id, workspace, expires at)
_GRANTS: dict = {}


def device_unlock_key(dev: Optional[dict]) -> bool:
    """The device's approval key asks for its own unlock on every use (PIN, or a fingerprint or face): never a
    fingerprint-only key, never a key that asks for nothing. The rule vault_lock.unlock_refusal holds for the vault."""
    key = device_pairing.approval_key(dev)
    return key is not None and not key.biometric and key.unlock == device_pairing.DEVICE_UNLOCK


def _now() -> float:
    return time.time()


def reset_for_tests() -> None:
    with _LOCK:
        _GRANTS.clear()


def open_fp(ws: str) -> str:
    """What the approval key signs for opening ws: the workspace, so a signature for one opens no other."""
    return hashlib.sha256(("open|" + ws).encode("utf-8")).hexdigest()


def block_of(ws: str) -> Optional[dict]:
    """ws's exposed device block, held or not; None for a workspace this PC does not serve a device at all."""
    from agent_friday.services import laya_manifests as lm
    from agent_friday.services import workspace_registry as reg
    from agent_friday.tv_gateway import ws_device
    entry = reg.get(ws) if pc_read.ID_PATTERN.match(ws or "") else None
    return ws_device.device_block(lm.get(ws)) if entry is not None and not reg.is_held(entry) else None


def is_private(ws: str) -> bool:
    return (block_of(ws) or {}).get("sensitivity") == PRIVATE


def unlocked(ws: str) -> bool:
    """True when the current request carries a live grant for ws from the device making it, and that device may still
    approve: withdrawing the right closes every grant it holds at the next read (g.device is re-read from the store on
    every request, device_pairing.check_session)."""
    if not has_request_context():
        return False
    token, dev = request.headers.get(HEADER) or "", getattr(g, "device", None)
    if (not _GRANT.fullmatch(token) or not pc_read.allowed(dev) or not device_pairing.can_approve(dev)
            or not device_unlock_key(dev)):
        return False
    with _LOCK:
        held = _GRANTS.get(token)
        if held is None:
            return False
        if held[2] <= _now():
            _GRANTS.pop(token, None)
            return False
        return held[0] == dev.get("id") and held[1] == ws


def _grant(device_id: str, ws: str) -> str:
    token = secrets.token_urlsafe(32)
    with _LOCK:
        now = _now()
        for t in [t for t, held in _GRANTS.items() if held[2] <= now]:
            del _GRANTS[t]
        mine = sorted((held[2], t) for t, held in _GRANTS.items() if held[0] == device_id)
        while len(mine) >= MAX_GRANTS:
            del _GRANTS[mine.pop(0)[1]]
        _GRANTS[token] = (device_id, ws, now + OPEN_TTL_S)
    return token


def _approver() -> dict:
    """The requesting owner device, when it may approve (the read door, the approving right, an active key). g.device is
    already the stored record, re-read on every request (device_pairing.check_session)."""
    dev = getattr(g, "device", None)
    if not pc_read.allowed(dev):
        raise Rejected(Refusal.NOT_FOR_DEVICE)
    if not device_pairing.can_approve(dev):
        raise Rejected(Refusal.NEEDS_RIGHT)
    return dev


def _key_refusal(dev: dict) -> Optional[Response]:
    if device_unlock_key(dev):
        return None
    return pc_read._refuse(403, "this device's approval key is fingerprint-only or does not ask for its unlock every "
                                "time; a private workspace opens only with a key that asks for the device's own unlock "
                                "(your PIN, or your fingerprint or face)", code="needs_device_unlock_key")


def _refusal(rejected: Rejected) -> Response:
    return pc_read._refuse(av.HTTP_STATUS[rejected.refusal], rejected.refusal.value.replace("_", " "),
                           code=rejected.refusal.value)


def _unknown() -> Response:
    return pc_read._refuse(404, "this PC has no private workspace by that name", code="unknown")


def _verify(dev: dict, ws: str, body) -> None:
    """The signed opening, or Rejected: the nonce is spent before the signature is looked at."""
    if not isinstance(body, dict):
        raise Rejected(Refusal.BAD_REQUEST, "send {nonce, time, sig}")
    nonce, when, sig = body.get("nonce"), body.get("time"), body.get("sig")
    if not (isinstance(nonce, str) and isinstance(sig, str) and isinstance(when, int) and not isinstance(when, bool)
            and 0 < when < 2 ** 41):
        raise Rejected(Refusal.BAD_REQUEST, "send {nonce, time, sig}")
    now = _now()
    challenge = av.consume(dev["id"], SIGN_PREFIX + ws, nonce, now)
    if abs(now - when) > av.TIME_WINDOW_S:
        raise Rejected(Refusal.BAD_TIME)
    key = device_pairing.approval_key(dev)
    message = av.signing_message(SIGN_PREFIX + ws, open_fp(ws), challenge.nonce, dev["id"], when)
    if (challenge.action_fp != open_fp(ws) or key is None or not device_unlock_key(dev)
            or not av.signature_holds(key.spki, message, sig)):
        device_pairing.note_bad_signature(dev["id"])
        raise Rejected(Refusal.BAD_SIGNATURE)


def register(app: Flask) -> None:
    @app.post("/tv/v1/workspaces/<ws>/unlock/challenge")
    def ws_unlock_challenge(ws):
        try:
            dev = _approver()
            if not is_private(ws):
                return _unknown()
            refused = _key_refusal(dev)
            if refused is not None:
                return refused
            challenge = av.mint(dev["id"], SIGN_PREFIX + ws, open_fp(ws))
        except Rejected as rejected:
            return _refusal(rejected)
        return jsonify({"ok": True, "nonce": challenge.nonce, "action_fp": challenge.action_fp,
                        "ttl_s": av.NONCE_TTL_S})

    @app.post("/tv/v1/workspaces/<ws>/unlock")
    def ws_unlock(ws):
        try:
            dev = _approver()
            if not is_private(ws):
                return _unknown()
            refused = _key_refusal(dev)
            if refused is not None:
                return refused
            _verify(dev, ws, request.get_json(silent=True))
        except Rejected as rejected:
            return _refusal(rejected)
        device_pairing._receipt("workspace_unlocked", dev, workspace=ws)
        return jsonify({"ok": True, "grant": _grant(dev["id"], ws), "ttl_s": OPEN_TTL_S})

    @app.delete("/tv/v1/workspaces/<ws>/unlock")
    def ws_unlock_end(ws):
        dev = getattr(g, "device", None)
        if not pc_read.allowed(dev):
            return _refusal(Rejected(Refusal.NOT_FOR_DEVICE))
        token = request.headers.get(HEADER) or ""
        with _LOCK:
            held = _GRANTS.get(token)
            if held is not None and held[0] == dev.get("id") and held[1] == ws:
                del _GRANTS[token]
        return jsonify({"ok": True})
