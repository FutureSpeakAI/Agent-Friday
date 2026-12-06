"""Files from the owner's phone or tablet to a dedicated Inbox folder on the PC (MP-5c; Stephen 2026-12-02: D6 "Yes,
absolutely").

    POST /tv/v1/files/inbox?name=<file name>      the file's bytes as the body (application/octet-stream)

Stephen's terms, in the order a file meets them:
* Only the owner's paired devices may send: an owner-bound device (pc_read.allowed) with the pc_send right, its own
  right with its own card on the PC's screen (the read-only pc_files right does not let a device send).
* One file at a time per device, at most PER_HOUR an hour.
* Type checks: the name's extension is on KINDS (documents, images, audio, video, plain text), and the file's first
  bytes must match it (a PDF named .png, an executable named .pdf, a text file holding NUL bytes, an Office file with
  macros: refused). Executables, scripts, shortcuts, installers, archives and web pages are never on the list.
* Size cap: MAX_BYTES, refused before the body is kept.
* The file waits in a staging folder in Friday's own data (never the Inbox) while Windows Defender scans it. A threat
  is deleted. A scan that cannot run keeps the file held in staging and tells the device (fail closed).
* Only then is it moved into the dedicated Inbox folder (Documents\\Friday Inbox) under a sanitised name: base name
  only, no path parts, no control, format or reserved characters, no Windows device names, no trailing dots, capped,
  with a date prefix, made unique. It is marked as from the internet (Zone.Identifier ZoneId=3). Nothing opens or
  runs it.
* Every file, whatever became of it, is one activity-ledger row (file_received: the kind of device it came from, its
  type, size and outcome, never its name or contents), the record Governance reads.
tests/unit/test_pc_inbox.py holds each rule.
"""
from __future__ import annotations

import io
import logging
import os
import re
import secrets
import shutil
import subprocess
import threading
import time
import unicodedata
import zipfile
from collections import deque
from datetime import datetime
from pathlib import Path
from typing import Optional

from flask import Flask, Response, g, jsonify, request

from agent_friday.services import device_pairing
from agent_friday.tv_gateway import pc_read

_log = logging.getLogger(__name__)

PATH = "/tv/v1/files/inbox"
RIGHT = "pc_send"
MAX_BYTES = 25 * 1024 * 1024
PER_HOUR = 30
NAME_MAX = 120
SCAN_TIMEOUT_S = 120
INBOX_NAME = "Friday Inbox"
_RESERVED = {"CON", "PRN", "AUX", "NUL", *("COM%d" % i for i in range(1, 10)), *("LPT%d" % i for i in range(1, 10))}
_BAD_CHARS = set('<>:"/\\|?*')
_OFFICE_DIR = {"docx": "word/", "xlsx": "xl/", "pptx": "ppt/"}

_LOCK = threading.Lock()
_BUSY: set = set()
_SENT: dict = {}


def reset_for_tests() -> None:
    with _LOCK:
        _BUSY.clear()
        _SENT.clear()


# ── where ──────────────────────────────────────────────────────────────────

def _inbox_dir() -> Path:
    from agent_friday.services import studio_files
    return Path(studio_files.roots()["documents"]) / INBOX_NAME


def _staging_dir() -> Path:
    from agent_friday.core import FRIDAY_DIR
    return Path(FRIDAY_DIR) / "inbox-staging"


# ── kinds: an extension on the list, and first bytes that match it ─────────

def _text(b: bytes) -> bool:
    if b"\x00" in b:
        return False
    try:
        b.decode("utf-8")
    except UnicodeDecodeError:
        return False
    return True


def _office(ext: str):
    def check(b: bytes) -> bool:
        if not b.startswith(b"PK\x03\x04"):
            return False
        try:
            names = zipfile.ZipFile(io.BytesIO(b)).namelist()
        except (zipfile.BadZipFile, ValueError):
            return False
        return ("[Content_Types].xml" in names and any(n.startswith(_OFFICE_DIR[ext]) for n in names)
                and not any(n.lower().endswith("vbaproject.bin") for n in names))
    return check


def _ftyp(brands=None):
    def check(b: bytes) -> bool:
        return b[4:8] == b"ftyp" and (brands is None or b[8:12] in brands)
    return check


#: extension -> its first-bytes check. Executables, scripts, shortcuts, installers, archives and web pages are never here.
KINDS = {
    "pdf": lambda b: b.startswith(b"%PDF-"),
    "png": lambda b: b.startswith(b"\x89PNG\r\n\x1a\n"),
    "jpg": lambda b: b.startswith(b"\xff\xd8\xff"),
    "jpeg": lambda b: b.startswith(b"\xff\xd8\xff"),
    "gif": lambda b: b[:6] in (b"GIF87a", b"GIF89a"),
    "webp": lambda b: b.startswith(b"RIFF") and b[8:12] == b"WEBP",
    "heic": _ftyp({b"heic", b"heix", b"hevc", b"mif1", b"msf1", b"heif"}),
    "mp4": _ftyp(),
    "m4a": _ftyp(),
    "mov": lambda b: b[4:8] in (b"ftyp", b"moov", b"wide", b"mdat"),
    "mp3": lambda b: b.startswith(b"ID3") or (len(b) > 1 and b[0] == 0xFF and b[1] & 0xE0 == 0xE0),
    "wav": lambda b: b.startswith(b"RIFF") and b[8:12] == b"WAVE",
    "txt": _text,
    "md": _text,
    "csv": _text,
    "json": _text,
    "docx": _office("docx"),
    "xlsx": _office("xlsx"),
    "pptx": _office("pptx"),
}


def clean_name(raw: str) -> Optional[tuple]:
    """(stem, extension) from a sent name: its base name only, without control, format or reserved characters, collapsed
    spaces, no trailing dots or spaces, and a Windows device name prefixed; None when there is no extension."""
    base = re.split(r"[\\/]", raw or "")[-1]
    base = "".join(c for c in base if c.isprintable() and unicodedata.category(c) not in ("Cc", "Cf")
                   and c not in _BAD_CHARS)
    base = " ".join(base.split())
    if "." not in base:
        return None
    stem, ext = base.rsplit(".", 1)
    stem = stem.strip().rstrip(". ")
    if stem.split(".")[0].strip().upper() in _RESERVED:
        stem = "_" + stem
    return (stem or "file"), ext.lower()


def _final_path(stem: str, ext: str) -> Path:
    stamp = datetime.now().strftime("%Y-%m-%d %H%M")
    room = NAME_MAX - len(stamp) - 1 - len(ext) - 1 - len(" (99)")
    stem = stem[:max(1, room)].rstrip(". ") or "file"
    inbox = _inbox_dir()
    for n in range(1, 100):
        name = "%s %s%s.%s" % (stamp, stem, "" if n == 1 else " (%d)" % n, ext)
        if not (inbox / name).exists():
            return inbox / name
    return inbox / ("%s %s %s.%s" % (stamp, stem[:20], secrets.token_hex(4), ext))


# ── the scan ───────────────────────────────────────────────────────────────

def _scanner() -> Optional[str]:
    candidates = [Path(os.environ.get("ProgramFiles", r"C:\Program Files")) / "Windows Defender" / "MpCmdRun.exe"]
    platform = Path(os.environ.get("ProgramData", r"C:\ProgramData")) / "Microsoft" / "Windows Defender" / "Platform"
    try:
        candidates += sorted((p / "MpCmdRun.exe" for p in platform.iterdir() if p.is_dir()), reverse=True)
    except OSError:
        pass
    return next((str(p) for p in candidates if p.is_file()), None)


def _scan(path: Path) -> str:
    """'clean', 'threat' or 'unavailable': Windows Defender's custom scan of one file, with no remediation (this module
    deletes a threat itself). Anything but a clear answer is 'unavailable', and the file stays held."""
    exe = _scanner()
    if exe is None:
        return "unavailable"
    try:
        done = subprocess.run([exe, "-Scan", "-ScanType", "3", "-File", str(path), "-DisableRemediation"],
                              capture_output=True, timeout=SCAN_TIMEOUT_S)
    except (OSError, subprocess.SubprocessError) as e:
        _log.warning("inbox scan could not run: %s", type(e).__name__)
        return "unavailable"
    return {0: "clean", 2: "threat"}.get(done.returncode, "unavailable")


def _mark_from_internet(path: Path) -> None:
    if os.name != "nt":
        return
    try:
        with open(str(path) + ":Zone.Identifier", "w", encoding="utf-8") as f:
            f.write("[ZoneTransfer]\r\nZoneId=3\r\n")
    except OSError as e:
        _log.warning("inbox: could not mark a received file as from the internet: %s", type(e).__name__)


# ── the route ──────────────────────────────────────────────────────────────

def _refuse(status: int, words: str, code: str, **extra) -> Response:
    return pc_read._refuse(status, words, code=code, **extra)


def _record(dev: dict, ext: str, size: int, outcome: str) -> None:
    kind = dev.get("kind") if dev.get("kind") in ("phone", "tablet") else "device"
    try:
        from agent_friday.services import activity_ledger
        activity_ledger.record("file_received", device=kind, type=ext or "unknown", size=int(size), outcome=outcome)
    except Exception as e:
        _log.warning("inbox: could not record a received file: %s", type(e).__name__)


def _guard() -> Optional[Response]:
    dev = getattr(g, "device", None)
    if not pc_read.allowed(dev):
        return _refuse(403, "this device cannot send files to the PC", "pc_read_not_for_this_device")
    if not device_pairing.has_right(dev, RIGHT):
        from agent_friday.tv_gateway import pairing
        pairing.offer_right(dev["id"], RIGHT)
        return _refuse(403, "this device has not been allowed to send files to the PC; the PC is asking on its screen",
                       "needs_right", needs_right=RIGHT)
    return None


def _take_slot(device_id: str) -> Optional[Response]:
    now = time.time()
    with _LOCK:
        if device_id in _BUSY:
            return _refuse(409, "this device is already sending a file; wait for it to finish", "busy")
        sent = _SENT.setdefault(device_id, deque())
        while sent and now - sent[0] > 3600:
            sent.popleft()
        if len(sent) >= PER_HOUR:
            return _refuse(429, "that is a lot of files in an hour; try again later", "slow_down")
        _BUSY.add(device_id)
        sent.append(now)
    return None


def _body() -> Optional[bytes]:
    if request.content_length is not None and request.content_length > MAX_BYTES:
        return None
    data = request.stream.read(MAX_BYTES + 1)
    return None if len(data) > MAX_BYTES else data


def _receive(dev: dict) -> Response:
    named = clean_name(request.args.get("name") or "")
    if not (request.args.get("name") or "").strip():
        return _refuse(400, "say the file's name", "bad_request")
    ext = named[1] if named else ""
    if named is None or ext not in KINDS:
        _record(dev, ext, request.content_length or 0, "refused")
        return _refuse(415, "your PC does not take that kind of file", "kind_not_allowed")
    data = _body()
    if data is None:
        _record(dev, ext, request.content_length or 0, "refused")
        return _refuse(413, "that file is over %d MB" % (MAX_BYTES // (1024 * 1024)), "too_large")
    if not KINDS[ext](data):
        _record(dev, ext, len(data), "refused")
        return _refuse(415, "that file is not the kind its name says", "kind_mismatch")
    staging = _staging_dir()
    staging.mkdir(parents=True, exist_ok=True)
    staged = staging / ("%s.%s" % (secrets.token_hex(12), ext))
    staged.write_bytes(data)
    verdict = _scan(staged)
    if verdict == "threat":
        staged.unlink(missing_ok=True)
        _record(dev, ext, len(data), "refused")
        return _refuse(422, "your PC's virus scan flagged that file, so it was deleted", "threat")
    if verdict != "clean":
        _record(dev, ext, len(data), "held")
        return _refuse(503, "your PC could not scan the file, so it is held and not in the Inbox", "scan_unavailable")
    _inbox_dir().mkdir(parents=True, exist_ok=True)
    final = _final_path(named[0], ext)
    shutil.move(str(staged), str(final))
    _mark_from_internet(final)
    _record(dev, ext, len(data), "kept")
    return jsonify({"ok": True, "name": final.name, "size": len(data), "kind": ext})


def register(app: Flask) -> None:
    @app.post(PATH)
    def pc_inbox_receive():
        denied = _guard()
        if denied is not None:
            return denied
        dev = g.device
        busy = _take_slot(dev["id"])
        if busy is not None:
            return busy
        try:
            return _receive(dev)
        finally:
            with _LOCK:
                _BUSY.discard(dev["id"])
