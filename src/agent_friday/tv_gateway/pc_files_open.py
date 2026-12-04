"""Opening a PC file on an owner's phone or tablet, read-only, by handle (MP-5b, decision D5 = c).

Spec: ftv/program/specs/MOBILE_FULL_PARITY_STORM_2026-11-28.md, section 5.3. pc_files (MP-5a) lists and searches; this
opens what it listed:

    POST   /tv/v1/files/unlock/challenge   {root}: a nonce for opening one "unlock" root; an approving device only
    POST   /tv/v1/files/unlock             {root, nonce, time, sig}: nonce spent first, then the time window, then the
                                           approval key's signature over SIGN_PREFIX + root -> a grant
    DELETE /tv/v1/files/unlock             the device leaves; the grant in HEADER ends now
    GET    /tv/v1/files/raw?h=<handle>     the file's bytes, in ranges of at most MAX_CHUNK (the media route's cap)
    GET    /tv/v1/files/preview?h=<handle> a small JPEG of an image file

* A file is reached only by a handle pc_files minted for that device and that day; a value that is not a handle is
  refused before the disk is read, and a folder's handle opens nothing.
* Creations (tier "open") opens with the pc_files right. Documents, Desktop, Downloads and Projects (tier "unlock")
  open only with a live grant from a fresh device unlock: the phone's system prompt (never fingerprint-only) lets the
  approval key sign once. Only a key the device's own unlock opens on every use (its PIN, or a fingerprint or face;
  unlock "device", not biometric) may open them, as for the vault (vault_lock.unlock_refusal): a fingerprint-only key or a
  key that asks for nothing gets no challenge, no grant, and loses a grant it holds (MOBILE-PARITY 12-03 19:10). It is the same nonce and signature checks as an approval (approval_verify) and a private workspace
  (ws_private). A grant opens one root, for the device that unlocked, for at most OPEN_TTL_S, only while that device may
  still approve, and only in this process (a restart ends every grant). Grants are kept apart from workspace grants.
* Every open re-runs studio_files.resolve, so a file hidden, marked private or swapped since it was listed is not served.
* Only images (not SVG), audio, video and PDF are shown inline; everything else is an attachment. Every answer carries
  nosniff, no-store and a sandbox CSP. No header names the file or a path.
* A preview is a JPEG of at most PREVIEW_EDGE pixels a side, made only from an image of at most PREVIEW_SOURCE_MAX bytes
  and PREVIEW_PIXELS_MAX pixels (checked before decoding).
* One receipt per open that starts at byte 0 (file_opened: handle, size, file_kind, tier, never the name or a path), and one
  per unlock (files_unlocked: the root's label).
tests/unit/test_pc_files_open.py holds each rule.
"""
from __future__ import annotations

import hashlib
import io
import mimetypes
import re
import secrets
import threading
import time
from typing import Optional

from flask import Flask, Response, g, has_request_context, jsonify, request

from agent_friday.services import device_pairing, studio_files
from agent_friday.tv_gateway import approval_verify as av
from agent_friday.tv_gateway import pc_files, pc_read
from agent_friday.tv_gateway.approval_verify import Refusal, Rejected

SIGN_PREFIX = "filesopen:"
HEADER = "X-Friday-Files-Open"
OPEN_TTL_S = 600
MAX_GRANTS = 4
MAX_CHUNK = pc_read.MAX_FILE_CHUNK
PREVIEW_EDGE = 512
PREVIEW_SOURCE_MAX = 25 * 1024 * 1024
PREVIEW_PIXELS_MAX = 40_000_000
_INLINE = ("image/", "audio/", "video/")
_NEVER_INLINE = {"image/svg+xml"}
_PREVIEWABLE = {"image/png", "image/jpeg", "image/gif", "image/webp", "image/bmp"}
_GRANT = re.compile(r"^[A-Za-z0-9_-]{24,64}$")
_CSP = "sandbox; default-src 'none'"

#: Python's own table, never the Windows registry, so the same name gets the same type on every PC.
_TYPES = mimetypes.MimeTypes()

_LOCK = threading.Lock()
#: grant -> (device id, root id, expires at)
_GRANTS: dict = {}


def device_unlock_key(dev: Optional[dict]) -> bool:
    """The device's approval key asks for its own unlock on every use (PIN, or a fingerprint or face): never a
    fingerprint-only key, never a key that asks for nothing. The rule vault_lock.unlock_refusal holds for the vault."""
    key = device_pairing.approval_key(dev)
    return key is not None and not key.biometric and key.unlock == device_pairing.DEVICE_UNLOCK


def _key_refusal(dev: dict) -> Optional[Response]:
    if device_unlock_key(dev):
        return None
    return _refuse(403, "this device's approval key is fingerprint-only or does not ask for its unlock every time; "
                        "these folders open only with a key that asks for the device's own unlock (your PIN, or your "
                        "fingerprint or face)", "needs_device_unlock_key")


def _now() -> float:
    return time.time()


def reset_for_tests() -> None:
    with _LOCK:
        _GRANTS.clear()


def open_fp(root: str) -> str:
    """What the approval key signs for opening root: the root, so a signature for one opens no other."""
    return hashlib.sha256(("files-open|" + root).encode("utf-8")).hexdigest()


def _refuse(status: int, words: str, code: str, **extra) -> Response:
    resp = pc_read._refuse(status, words, code=code, **extra)
    resp.headers["Cache-Control"] = "no-store"
    return resp


def _unlocked(root: str) -> bool:
    """A live grant for root, from the device making this request, while that device may still approve."""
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
        return held[0] == dev.get("id") and held[1] == root


def _grant(device_id: str, root: str) -> str:
    token = secrets.token_urlsafe(32)
    with _LOCK:
        now = _now()
        for t in [t for t, held in _GRANTS.items() if held[2] <= now]:
            del _GRANTS[t]
        mine = sorted((held[2], t) for t, held in _GRANTS.items() if held[0] == device_id)
        while len(mine) >= MAX_GRANTS:
            del _GRANTS[mine.pop(0)[1]]
        _GRANTS[token] = (device_id, root, now + OPEN_TTL_S)
    return token


# ── unlock ─────────────────────────────────────────────────────────────────

def _approver() -> dict:
    dev = getattr(g, "device", None)
    if not pc_read.allowed(dev):
        raise Rejected(Refusal.NOT_FOR_DEVICE)
    if not device_pairing.has_right(dev, pc_files.RIGHT) or not device_pairing.can_approve(dev):
        raise Rejected(Refusal.NEEDS_RIGHT)
    return dev


def _rejected(rejected: Rejected) -> Response:
    return _refuse(av.HTTP_STATUS[rejected.refusal], rejected.refusal.value.replace("_", " "), rejected.refusal.value)


def _unlock_root(dev: dict, body) -> tuple:
    """(root id, None) for a root handle of an "unlock" root this device was shown today, else (None, a refusal)."""
    handle = body.get("root") if isinstance(body, dict) else None
    if not isinstance(handle, str) or not pc_files.HANDLE.fullmatch(handle):
        return None, _refuse(400, "say which folder by its handle", "bad_request")
    held = pc_files._lookup(dev["id"], handle)
    if held is None or held[1] != "" or not held[2] or pc_files.TIERS.get(held[0]) != "unlock":
        return None, _refuse(404, "that folder has no unlock", "unknown")
    return held[0], None


def _verify(dev: dict, root: str, body: dict) -> None:
    """The signed opening, or Rejected: the nonce is spent before the signature is looked at."""
    nonce, when, sig = body.get("nonce"), body.get("time"), body.get("sig")
    if not (isinstance(nonce, str) and isinstance(sig, str) and isinstance(when, int) and not isinstance(when, bool)
            and 0 < when < 2 ** 41):
        raise Rejected(Refusal.BAD_REQUEST, "send {root, nonce, time, sig}")
    now = _now()
    challenge = av.consume(dev["id"], SIGN_PREFIX + root, nonce, now)
    if abs(now - when) > av.TIME_WINDOW_S:
        raise Rejected(Refusal.BAD_TIME)
    key = device_pairing.approval_key(dev)
    message = av.signing_message(SIGN_PREFIX + root, open_fp(root), challenge.nonce, dev["id"], when)
    if (challenge.action_fp != open_fp(root) or key is None or not device_unlock_key(dev)
            or not av.signature_holds(key.spki, message, sig)):
        device_pairing.note_bad_signature(dev["id"])
        raise Rejected(Refusal.BAD_SIGNATURE)


# ── opening ────────────────────────────────────────────────────────────────

def _file():
    """(device, root, rel, path, size) for the file the request's handle names, when this device may open it now;
    else a refusal. Order: the right, the handle's shape, the handle, the tier's unlock, then the folder rules."""
    denied = pc_files._guard()
    if denied is not None:
        return denied
    handle = request.args.get("h") or ""
    if not pc_files.HANDLE.fullmatch(handle):
        return _refuse(400, "say which file by its handle", "bad_request")
    dev = g.device
    held = pc_files._lookup(dev["id"], handle)
    if held is None or held[2] or held[0] not in pc_files.TIERS:
        return _refuse(404, "that file is not here", "unknown")
    root, rel, _ = held
    if pc_files.TIERS[root] == "unlock" and not _unlocked(root):
        return _refuse(403, "unlock this phone to open files in %s" % studio_files.ROOT_LABELS.get(root, root),
                       "needs_unlock", unlock=pc_files._mint(dev["id"], root, "", True))
    try:
        path = studio_files.resolve(root, rel)
        if not path.is_file():
            raise studio_files.Denied("not a file")
        size = path.stat().st_size
    except (studio_files.Denied, OSError):
        return _refuse(404, "that file is not here", "unknown")
    return dev, handle, root, rel, path, size


def _mime(name: str) -> str:
    guessed = (_TYPES.guess_type(name, strict=False)[0] or "").lower()
    return guessed or "application/octet-stream"


def _inline(mime: str) -> bool:
    return mime not in _NEVER_INLINE and (mime.startswith(_INLINE) or mime == "application/pdf")


def _span(header: str, size: int) -> Optional[tuple]:
    """(first, last) inclusive for the capped range of a file of size bytes; None when it starts past the end."""
    capped = pc_read._capped_range(header)           # "bytes=a-b" or "bytes=-n", never longer than the media cap
    first, last = capped[len("bytes="):].split("-")
    if not first:
        n = min(int(last), MAX_CHUNK, size)
        return (size - n, size - 1) if n > 0 else None
    start, end = int(first), min(int(last), int(first) + MAX_CHUNK - 1, size - 1)
    return (start, end) if start < size else None


def _read_range(path, start: int, length: int) -> bytes:
    with open(path, "rb") as f:
        f.seek(start)
        return f.read(length)


def _headers(resp: Response) -> Response:
    resp.headers.update({"Cache-Control": "no-store", "X-Content-Type-Options": "nosniff",
                         "Content-Security-Policy": _CSP})
    return resp


def _receipt_open(dev: dict, handle: str, root: str, rel: str, size: int) -> None:
    device_pairing._receipt("file_opened", dev, handle=handle, size=size,
                            file_kind=pc_files._kind(rel.rsplit("/", 1)[-1], False), tier=pc_files.TIERS[root])


def register(app: Flask) -> None:
    @app.post("/tv/v1/files/unlock/challenge")
    def pc_files_unlock_challenge():
        try:
            dev = _approver()
        except Rejected as rejected:
            return _rejected(rejected)
        refused = _key_refusal(dev)
        if refused is not None:
            return refused
        root, refused = _unlock_root(dev, request.get_json(silent=True))
        if refused is not None:
            return refused
        try:
            challenge = av.mint(dev["id"], SIGN_PREFIX + root, open_fp(root))
        except Rejected as rejected:
            return _rejected(rejected)
        return jsonify({"ok": True, "nonce": challenge.nonce, "action": SIGN_PREFIX + root,
                        "action_fp": challenge.action_fp, "ttl_s": av.NONCE_TTL_S})

    @app.post("/tv/v1/files/unlock")
    def pc_files_unlock():
        try:
            dev = _approver()
        except Rejected as rejected:
            return _rejected(rejected)
        refused = _key_refusal(dev)
        if refused is not None:
            return refused
        body = request.get_json(silent=True)
        root, refused = _unlock_root(dev, body)
        if refused is not None:
            return refused
        try:
            _verify(dev, root, body)
        except Rejected as rejected:
            return _rejected(rejected)
        device_pairing._receipt("files_unlocked", dev, root=studio_files.ROOT_LABELS.get(root, root))
        return jsonify({"ok": True, "grant": _grant(dev["id"], root), "ttl_s": OPEN_TTL_S})

    @app.delete("/tv/v1/files/unlock")
    def pc_files_unlock_end():
        dev = getattr(g, "device", None)
        if not pc_read.allowed(dev):
            return _rejected(Rejected(Refusal.NOT_FOR_DEVICE))
        token = request.headers.get(HEADER) or ""
        with _LOCK:
            held = _GRANTS.get(token)
            if held is not None and held[0] == dev.get("id"):
                del _GRANTS[token]
        return jsonify({"ok": True})

    @app.get("/tv/v1/files/raw")
    def pc_files_raw():
        got = _file()
        if isinstance(got, Response):
            return got
        dev, handle, root, rel, path, size = got
        mime = _mime(rel.rsplit("/", 1)[-1])
        wanted = request.headers.get("Range", "")
        if not wanted and size <= MAX_CHUNK:
            status, start, end = 200, 0, size - 1
        else:
            span = _span(wanted, size)
            if span is None:
                out = _headers(_refuse(416, "that range is outside the file", "range_not_satisfiable"))
                out.headers["Content-Range"] = "bytes */%d" % size
                return out
            status, (start, end) = 206, span
        try:
            body = _read_range(path, start, end - start + 1) if size else b""
        except OSError:
            return _refuse(503, "the PC could not read that file right now", "pc_unavailable")
        resp = _headers(Response(body, status=status, mimetype=mime if _inline(mime) else "application/octet-stream"))
        resp.headers.update({"Accept-Ranges": "bytes", "X-Friday-Chunk-Cap": str(MAX_CHUNK)})
        if status == 206:
            resp.headers["Content-Range"] = "bytes %d-%d/%d" % (start, end, size)
        if not _inline(mime):
            resp.headers["Content-Disposition"] = "attachment"
        if start == 0:
            _receipt_open(dev, handle, root, rel, size)
        return resp

    @app.get("/tv/v1/files/preview")
    def pc_files_preview():
        got = _file()
        if isinstance(got, Response):
            return got
        dev, handle, root, rel, path, size = got
        if _mime(rel.rsplit("/", 1)[-1]) not in _PREVIEWABLE:
            return _refuse(404, "no preview for that file", "no_preview")
        if size > PREVIEW_SOURCE_MAX:
            return _refuse(413, "that image is too big to preview", "too_big")
        try:
            from PIL import Image
        except ImportError:
            return _refuse(404, "no preview for that file", "no_preview")
        try:
            with Image.open(io.BytesIO(_read_range(path, 0, size))) as img:
                w, h = img.size                             # read from the header, before any pixel is decoded
                if w * h > PREVIEW_PIXELS_MAX:
                    return _refuse(413, "that image is too big to preview", "too_big")
                img.draft("RGB", (PREVIEW_EDGE, PREVIEW_EDGE))
                img.thumbnail((PREVIEW_EDGE, PREVIEW_EDGE))
                out = io.BytesIO()
                img.convert("RGB").save(out, "JPEG", quality=80)
        except Exception:
            return _refuse(404, "no preview for that file", "no_preview")
        return _headers(Response(out.getvalue(), mimetype="image/jpeg"))
