"""Workspace sections served from an allow-listed desktop route, mapped in code (MP-3b, decision D1a).

Spec: ftv/program/specs/MOBILE_FULL_PARITY_STORM_2026-11-28.md, sections 3.4 (O1a) and 3.5. One reviewed table:

* ROUTES: each desktop GET route a device may be served from, the fixed params it is asked with, where its rows are,
  and exactly which of a row's fields may leave the PC and how each is read (TEXT, a time as EPOCH or ISO, or a KEY
  that is only ever hashed into the row's ref). A field not listed never leaves, whatever the desktop answers;
* DECLARED: a workspace section and the route fields that fill its four roles (title, line, when, state).

A manifest declares only its sections; it cannot name a route or a field. Each mapping is an adapter with the same
interface as the hand-written ones (tv_gateway/ws_adapter.py), registered in ws_content.ADAPTERS, so the device list
routes, the broker's ws.rows and the generated A2UI views serve it unchanged. A mapping with problems() is not served.
tests/unit/test_ws_declared.py holds each rule.
"""
from __future__ import annotations

import hashlib
import logging
import re
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Optional

from agent_friday.services.a2ui_profile import has_url
from agent_friday.tv_gateway import ws_blocks
from agent_friday.tv_gateway.ws_adapter import Missing, Unavailable, desk_json, digest

__all__ = ["Missing", "Unavailable", "ROUTES", "DECLARED", "ADAPTERS", "Mapping", "Route", "problems"]

_log = logging.getLogger(__name__)

TEXT, EPOCH, ISO, KEY = "text", "epoch", "iso", "key"
TIMES = (EPOCH, ISO)
ROWS_MAX = 500
TITLE_MAX, LINE_MAX, STATE_MAX = 120, 160, 30
_ISO = re.compile(r"^\d{4}-\d{2}-\d{2}(T\d{2}:\d{2}(:\d{2}(\.\d+)?)?(Z|[+-]\d{2}:?\d{2})?)?$")
_REF_HEX = 16


@dataclass(frozen=True)
class Route:
    """A desktop GET route a device may be served from: its fixed params, where its rows are, and its allowed fields.
    `only`: (field, value) pairs every row must match before any of its fields is read; no mapping can widen it."""
    params: dict
    rows_at: str
    fields: dict
    only: tuple = ()


@dataclass(frozen=True)
class Mapping:
    """A workspace section's rows: which allowed route fields fill each role. `where` selects rows by exact values."""
    route: str
    kind: str
    key: tuple
    title: tuple
    detail: tuple = ()
    when: Optional[str] = None
    state: Optional[str] = None
    where: tuple = ()
    newest_first: bool = False


#: Reviewed one route at a time. Every field listed here may reach an owner's phone or tablet.
ROUTES: dict = {
    "/api/contacts": Route({}, "contacts", {"name": TEXT, "company": TEXT, "last_interaction": ISO}),
    "/api/career-ops/tracker": Route({}, "entries", {"num": KEY, "company": TEXT, "role": TEXT, "score": TEXT,
                                                     "date": ISO, "status": TEXT}),
    "/api/workflows/overview": Route({}, "workflows", {"id": KEY, "name": TEXT, "when_text": TEXT,
                                                       "last_run.at": EPOCH, "last_run.status": TEXT}),
    # documents on the open shelf only, whether or not the vault is unlocked (D5a: the vault never); the tree's deepest
    # read is 4 levels, so a document filed deeper than that is not listed
    "/api/library/tree": Route({"depth": "4"}, "nodes", {"id": KEY, "kind": TEXT, "title": TEXT, "ext": TEXT,
                                                         "indexed_at": EPOCH}, only=(("shelf", "open"),)),
}

DECLARED: dict = {
    "contacts": {"people": Mapping("/api/contacts", "person", key=("name",), title=("name",), detail=("company",),
                                   when="last_interaction")},
    "career": {"entries": Mapping("/api/career-ops/tracker", "job", key=("num", "company", "role"),
                                  title=("company", "role"), detail=("score",), when="date", state="status",
                                  newest_first=True)},
    "workflows": {"workflows": Mapping("/api/workflows/overview", "workflow", key=("id",), title=("name",),
                                       detail=("when_text",), when="last_run.at", state="last_run.status")},
    "library": {"documents": Mapping("/api/library/tree", "document", key=("id",), title=("title",),
                                     when="indexed_at", state="ext", where=(("kind", "document"),))},
}


def problems(m: Mapping) -> list:
    """Every reason a mapping cannot be served, in plain words; empty when it can."""
    route = ROUTES.get(m.route)
    if route is None:
        return ["route %s is not on the allow-list" % m.route]
    allowed = route.fields
    found = ["field %s is not one %s may give" % (f, m.route)
             for f in (*m.key, *m.title, *m.detail, *([m.when] if m.when else []), *([m.state] if m.state else []),
                       *(w[0] for w in m.where)) if f not in allowed]
    if found:
        return found
    if not m.title or not m.key:
        found.append("a mapping needs a title and a key")
    if m.when and allowed[m.when] not in TIMES:
        found.append("when must be a time field, not %s" % m.when)
    found += ["%s is a %s, not text" % (f, allowed[f]) for f in (*m.title, *m.detail, *([m.state] if m.state else []))
              if allowed[f] != TEXT]
    return found


def _get(row: dict, path: str):
    value = row
    for part in path.split("."):
        value = value.get(part) if isinstance(value, dict) else None
    return value


def _text(value, cap: int) -> str:
    """Plain words on one line: no control or format characters, no markup, no URL, capped."""
    if isinstance(value, bool) or not isinstance(value, (str, int, float)):
        return ""
    words = " ".join("".join(c for c in w if c.isprintable()) for w in str(value).split())
    return ws_blocks.line(words, cap)


def _time(value, how: str) -> Optional[str]:
    if how == ISO:
        return value if isinstance(value, str) and _ISO.fullmatch(value) else None
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not 0 < value < 10 ** 11:
        return None
    return datetime.fromtimestamp(value, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


class Declared:
    """One declared section as an adapter (tv_gateway/ws_adapter.py's interface)."""

    def __init__(self, ws: str, section: str, mapping: Mapping):
        self.__name__ = "ws_declared.%s.%s" % (ws, section)
        self.mapping, self.route = mapping, ROUTES[mapping.route]
        self.PREFIX = "%s.%s:" % (ws, section)
        self.KIND = mapping.kind
        self.FACETS = {"state": lambda row: row["state"] or ""} if mapping.state else {}
        self._ref = re.compile(r"^%s[0-9a-f]{%d}$" % (re.escape(self.PREFIX), _REF_HEX))

    def _row(self, raw: dict, sensitivity: str) -> Optional[dict]:
        m = self.mapping
        if any(_get(raw, field) != value for field, value in self.route.only):
            return None
        if any(_get(raw, field) != value for field, value in m.where):
            return None
        said = [_get(raw, f) for f in m.title]
        if any(isinstance(v, str) and has_url(v) for v in said):
            return None
        title = " · ".join(t for t in (_text(v, TITLE_MAX) for v in said) if t)
        if not title:
            return None
        keys = [_get(raw, f) for f in m.key]
        if any(k is None or k == "" for k in keys):       # a row with no key is left out, never merged into another's ref
            return None
        key = "|".join(str(k) for k in keys)
        return {"ref": self.PREFIX + hashlib.sha256(key.encode("utf-8")).hexdigest()[:_REF_HEX], "kind": m.kind,
                "title": title[:TITLE_MAX],
                "line": " · ".join(t for t in (_text(_get(raw, f), LINE_MAX) for f in m.detail) if t)[:LINE_MAX],
                "when": _time(_get(raw, m.when), self.route.fields[m.when]) if m.when else None,
                "state": (_text(_get(raw, m.state), STATE_MAX) or None) if m.state else None,
                "thumb": None, "lives_on": "pc", "sensitivity": sensitivity, "taint": None}

    def pages(self, sensitivity: str) -> list:
        raw = desk_json(self.mapping.route, dict(self.route.params)).get(self.route.rows_at)
        if not isinstance(raw, list):
            raise Unavailable(self.mapping.route)
        rows, seen = [], set()
        for item in raw:
            row = self._row(item, sensitivity) if isinstance(item, dict) else None
            if row is not None and row["ref"] not in seen:
                seen.add(row["ref"])
                rows.append(row)
        if self.mapping.newest_first:
            rows.sort(key=lambda r: (r["when"] or "", r["title"].lower()), reverse=True)
        else:
            rows.sort(key=lambda r: (r["title"].lower(), r["ref"]))
        return rows[:ROWS_MAX]

    def facets(self, rows: list) -> list:
        if not self.FACETS:
            return []
        counts: dict = {}
        for r in rows:
            counts[r["state"] or ""] = counts.get(r["state"] or "", 0) + 1
        return [{"name": "state", "values": [{"v": k, "n": n} for k, n in sorted(counts.items())]}]

    def rev(self, rows: list) -> str:
        return "d_%d_%s" % (len(rows), digest(*[(r["ref"], r["when"], r["title"], r["state"]) for r in rows]))

    def search(self, q: str, sensitivity: str) -> list:
        needle = q.strip().lower()
        return [dict(r, snippet=None) for r in self.pages(sensitivity)
                if needle in r["title"].lower() or needle in r["line"].lower()]

    def item(self, ref: str, sensitivity: str, offset: int, limit: int) -> dict:
        if not self._ref.fullmatch(ref or ""):
            raise Missing(ref)
        row = next((r for r in self.pages(sensitivity) if r["ref"] == ref), None)
        if row is None:
            raise Missing(ref)
        meta = [{"k": k, "v": v} for k, v in (("About", row["line"]), ("When", row["when"]), ("Status", row["state"]))
                if v]
        return {"rev": "a_" + digest(ref, row["when"], row["title"], row["state"]), "ref": ref, "kind": row["kind"],
                "title": row["title"], "lives_on": "pc", "sensitivity": sensitivity, "taint": None, "meta": meta,
                "blocks": [], "relations": [], "sources": [], "next": None, "truncated": False}


def _adapters() -> dict:
    out: dict = {}
    for ws, sections in DECLARED.items():
        for section, mapping in sections.items():
            if problems(mapping):
                _log.warning("declared section %s.%s is not served: %s", ws, section, problems(mapping))
                continue
            out.setdefault(ws, {})[section] = Declared(ws, section, mapping)
    return out


#: {workspace: {section: adapter}} for ws_content.ADAPTERS.
ADAPTERS: dict = _adapters()
