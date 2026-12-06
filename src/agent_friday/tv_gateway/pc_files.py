"""PC files on an owner's phone or tablet, read-only: browse and search by name (MP-5a, decision D5 = c).

Spec: ftv/program/specs/MOBILE_FULL_PARITY_STORM_2026-11-28.md, section 5.3.

    GET /tv/v1/files                              the roots: a handle, a label and a tier each
    GET /tv/v1/files/list?in=<handle>&cursor=     one folder's entries, folders first
    GET /tv/v1/files/search?q=&cursor=            entries whose names hold q, across the roots

* Only an owner device with the pc_files right reads files; without it the PC raises its card and answers needs_right.
* A device never names a path. The PC mints a handle for each root and entry it shows: an HMAC of (root, relative
  path) under a key made for that device and that day, kept in memory. A handle another device, another day or an
  earlier run made is unknown (404), and a value that is not a handle is refused (400) before the disk is read.
* Every listing goes through services/studio_files (scan and resolve), so the rules there hold: inside a known root
  only, no hidden or secret names, never Friday's own data or the vault, never a symlink, never anything the owner
  marked private, re-checked on every request.
* An answer carries a name, kind, size, modified time, tier and root label, never a host path.
* Tiers: Creations (Friday's outputs) is "open"; Documents, Desktop, Downloads and Projects are "unlock": browsing and
  searching names is covered by pc_files, and opening a file there will need a fresh device unlock (MP-5b).
tests/unit/test_pc_files.py holds each rule.
"""
from __future__ import annotations

import hashlib
import hmac
import re
import secrets
import threading
import time
from datetime import date, datetime, timezone
from typing import Optional

from flask import Flask, Response, g, jsonify, request

from agent_friday.services import device_pairing, studio_files
from agent_friday.tv_gateway import pc_read

RIGHT = "pc_files"
#: The roots a device may see, in the order shown, with their tier.
TIERS = {"creations": "open", "documents": "unlock", "desktop": "unlock", "downloads": "unlock", "projects": "unlock"}
HANDLE = re.compile(r"^f[0-9a-f]{24}$")
PAGE_DEFAULT, PAGE_MAX = 100, 200
LIST_SCAN_LIMIT = 5000
QUERY_MAX = 200
SEARCH_MAX = 50
SEARCH_SCAN_LIMIT = 4000
SEARCH_DEPTH = 8
SEARCH_BUDGET_S = 1.5
HANDLES_MAX = 20000
AUDIT_EVERY_S = 3600

_LOCK = threading.Lock()
_SECRET = secrets.token_bytes(32)
#: (device id, day) -> {handle: (root id, relative path, is a folder)}
_HANDLES: dict = {}
_AUDITED: dict = {}


def reset_for_tests() -> None:
    global _SECRET
    with _LOCK:
        _HANDLES.clear()
        _AUDITED.clear()
        _SECRET = secrets.token_bytes(32)


def _day() -> str:
    return date.today().isoformat()


def _mint(device_id: str, root: str, rel: str, is_dir: bool) -> str:
    day = _day()
    key = hmac.new(_SECRET, ("%s|%s" % (device_id, day)).encode("utf-8"), hashlib.sha256).digest()
    handle = "f" + hmac.new(key, ("%s\0%s" % (root, rel)).encode("utf-8"), hashlib.sha256).hexdigest()[:24]
    with _LOCK:
        for k in [k for k in _HANDLES if k[0] == device_id and k[1] != day]:
            del _HANDLES[k]
        mine = _HANDLES.setdefault((device_id, day), {})
        if len(mine) >= HANDLES_MAX and handle not in mine:
            mine.clear()
        mine[handle] = (root, rel, is_dir)
    return handle


def _lookup(device_id: str, handle: str):
    with _LOCK:
        return _HANDLES.get((device_id, _day()), {}).get(handle)


def _refuse(status: int, words: str, code: str, **extra) -> Response:
    return pc_read._refuse(status, words, code=code, **extra)


def _guard() -> Optional[Response]:
    dev = getattr(g, "device", None)
    if not pc_read.allowed(dev):
        return _refuse(403, "this device cannot read the PC", "pc_read_not_for_this_device")
    if not device_pairing.has_right(dev, RIGHT):
        from agent_friday.tv_gateway import pairing
        pairing.offer_right(dev["id"], RIGHT)
        return _refuse(403, "this device has not been allowed to see files on the PC; the PC is asking on its screen",
                       "needs_right", needs_right=RIGHT)
    key, now = dev.get("id"), time.time()
    with _LOCK:
        due = now - _AUDITED.get(key, 0.0) >= AUDIT_EVERY_S
        if due:
            _AUDITED[key] = now
    if due:
        from agent_friday.tv_gateway import tailnet
        device_pairing._receipt("device_read", dev, area="files", right=RIGHT, via=tailnet.via())
    return None


def _kind(name: str, is_dir: bool) -> str:
    if is_dir:
        return "folder"
    ext = name.rsplit(".", 1)[-1].lower() if "." in name.strip(".") else ""
    return ext if ext.isalnum() and len(ext) <= 8 else "file"


def _iso(mtime) -> Optional[str]:
    try:
        return datetime.fromtimestamp(int(mtime), timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    except (TypeError, ValueError, OverflowError, OSError):
        return None


def _entry(device_id: str, root: str, rel: str, is_dir: bool, size, mtime) -> dict:
    name = rel.rsplit("/", 1)[-1]
    return {"handle": _mint(device_id, root, rel, is_dir), "name": name, "kind": _kind(name, is_dir),
            "size": None if is_dir else size, "modified": _iso(mtime), "tier": TIERS[root],
            "root": studio_files.ROOT_LABELS.get(root, root)}


def _order(entries: list) -> list:
    return sorted(entries, key=lambda e: (e["kind"] != "folder", e["name"].lower(), e["name"]))


def _page(entries: list) -> tuple:
    start = pc_read._int("cursor", 0, 1_000_000)
    limit = max(1, pc_read._int("limit", PAGE_DEFAULT, PAGE_MAX))
    return entries[start:start + limit], (str(start + limit) if start + limit < len(entries) else None)


def _available_roots() -> list:
    rmap = studio_files.roots()
    out = []
    for rid in TIERS:
        p = rmap.get(rid)
        try:
            if p is not None and p.is_dir():
                out.append(rid)
        except OSError:
            continue
    return out


def register(app: Flask) -> None:
    @app.get("/tv/v1/files")
    def pc_files_roots():
        denied = _guard()
        if denied is not None:
            return denied
        dev_id = g.device["id"]
        return jsonify({"ok": True, "roots": [
            {"handle": _mint(dev_id, rid, "", True), "label": studio_files.ROOT_LABELS.get(rid, rid),
             "tier": TIERS[rid]} for rid in _available_roots()]})

    @app.get("/tv/v1/files/list")
    def pc_files_list():
        denied = _guard()
        if denied is not None:
            return denied
        handle = request.args.get("in") or ""
        if not HANDLE.fullmatch(handle):
            return _refuse(400, "say which folder by its handle", "bad_request")
        dev_id = g.device["id"]
        held = _lookup(dev_id, handle)
        if held is None or not held[2] or held[0] not in TIERS:
            return _refuse(404, "that folder is not here", "unknown")
        root, rel, _ = held
        try:
            got = studio_files.scan(root, rel, max_depth=1, limit=LIST_SCAN_LIMIT)
        except studio_files.Denied:
            return _refuse(404, "that folder is not here", "unknown")
        entries = _order([_entry(dev_id, root, erel, bool(is_dir), size, mtime)
                          for erel, is_dir, size, mtime in got.get("entries") or []])
        page, nxt = _page(entries)
        label = studio_files.ROOT_LABELS.get(root, root)
        return jsonify({"ok": True, "root": label, "folder": rel.rsplit("/", 1)[-1] if rel else label,
                        "tier": TIERS[root], "entries": page, "next": nxt, "total": len(entries),
                        "truncated": bool(got.get("truncated"))})

    @app.get("/tv/v1/files/search")
    def pc_files_search():
        denied = _guard()
        if denied is not None:
            return denied
        q = (request.args.get("q") or "").strip()
        if not q:
            return _refuse(400, "say what to look for", "bad_query")
        if len(q) > QUERY_MAX:
            return _refuse(413, "that search is too long", "too_large")
        needle, dev_id, found, truncated = q.casefold(), g.device["id"], [], False
        for root in _available_roots():
            try:
                got = studio_files.scan(root, "", max_depth=SEARCH_DEPTH, limit=SEARCH_SCAN_LIMIT,
                                        budget_s=SEARCH_BUDGET_S)
            except studio_files.Denied:
                continue
            truncated = truncated or bool(got.get("truncated"))
            for erel, is_dir, size, mtime in got.get("entries") or []:
                if needle in erel.rsplit("/", 1)[-1].casefold():
                    found.append(_entry(dev_id, root, erel, bool(is_dir), size, mtime))
                    if len(found) >= SEARCH_MAX:
                        break
            if len(found) >= SEARCH_MAX:
                truncated = True
                break
        page, nxt = _page(_order(found))
        return jsonify({"ok": True, "entries": page, "next": nxt, "total": len(found), "truncated": truncated})
