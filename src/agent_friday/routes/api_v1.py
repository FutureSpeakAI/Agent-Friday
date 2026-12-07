"""/api/v1: a typed, versioned API alongside the existing /api routes (NS-31.1-3).

Dispatch's ruling (2026-12-02 16:55): add a typed, versioned /api/v1 alongside the existing routes, with no
breaking changes. So:

* Every v1 route is declared here with its query parameters and its response type (services/api_types). GET
  /api/v1 serves that contract; docs/api/v1.json is the checked-in copy (scripts/api_v1_contract.py --write) and a
  test fails when they differ. A Flask route under /api/v1 with no declaration fails a test too.
* Every answer carries ``Friday-API-Version: 1``. Errors are typed: ``{"error": {"code", "message"}}`` with
  ``bad_request`` (400), ``not_found`` (404) or ``unavailable`` (503).
* Every write (POST, PATCH) takes an optional ``Idempotency-Key``: core's layer (services/idempotency) runs the
  same key and request once and replays the kept answer marked ``Idempotent-Replayed: true``. On v1 its refusals
  are typed like any v1 error, and the contract names them on each write route.
* v1 answers are projections: closed objects that name each field, so nothing (a local file path, a settings
  snapshot) reaches a v1 caller unless the contract shows it. A forgotten turn's text is withheld.
* The existing /api routes do not change. v1 sits under /api/, so core's sign-in and request guards apply to it
  exactly as to them.

The first routes are reads over existing services: health, conversations and their messages, Library cards, and
the settings change record. More come route by route, each with its type.
Tests: tests/api/test_api_v1.py, tests/unit/test_api_types.py.
"""
from __future__ import annotations

import time
from typing import Any, Callable, Dict, List, Optional, Tuple

from flask import Blueprint, jsonify, request

from agent_friday.services import idempotency as _idem
from agent_friday.services.api_types import Bool, Int, Json, ListOf, Nullable, Num, Obj, Str, T

VERSION = 1
BASE = "/api/v1"
HEADER = "Friday-API-Version"

api_v1_bp = Blueprint("api_v1", __name__)


class _Bad(Exception):
    """A query parameter that does not parse: a typed 400."""


# ── query parameters ────────────────────────────────────────────────────────

class Param:
    def __init__(self, kind: str, *, default: Any = None, low: Optional[int] = None, high: Optional[int] = None,
                 choices: Optional[Tuple[str, ...]] = None, about: str = ""):
        self.kind, self.default, self.low, self.high, self.choices, self.about = kind, default, low, high, choices, about

    def parse(self, name: str, raw: Optional[str]) -> Any:
        if raw is None or raw == "":
            return self.default
        if self.kind == "int":
            try:
                v = int(raw)
            except (TypeError, ValueError):
                raise _Bad("%s must be a whole number" % name)
            if (self.low is not None and v < self.low) or (self.high is not None and v > self.high):
                raise _Bad("%s must be between %s and %s" % (name, self.low, self.high))
            return v
        if self.kind == "bool":
            low = str(raw).lower()
            if low in ("1", "true", "yes"):
                return True
            if low in ("0", "false", "no"):
                return False
            raise _Bad("%s must be true or false" % name)
        v = str(raw)[:500]
        if self.choices and v not in self.choices:
            raise _Bad("%s must be one of %s" % (name, ", ".join(self.choices)))
        return v

    def describe(self) -> Dict[str, Any]:
        d: Dict[str, Any] = {"type": {"int": "integer", "bool": "boolean"}.get(self.kind, "string")}
        if self.default is not None:
            d["default"] = self.default
        if self.low is not None:
            d["min"] = self.low
        if self.high is not None:
            d["max"] = self.high
        if self.choices:
            d["choices"] = list(self.choices)
        if self.about:
            d["about"] = self.about
        return d


# ── the registry ────────────────────────────────────────────────────────────

_ROUTES: List[Dict[str, Any]] = []
ERROR = Obj({"error": Obj({"code": Str(), "message": Str()})})


def _route(path: str, *, summary: str, response: T, query: Optional[Dict[str, Param]] = None,
           errors: Tuple[str, ...] = ("not_found",), method: str = "GET", body: Optional[Obj] = None,
           status: int = 200) -> Callable:
    """Declare a v1 route with its types, and register it on the blueprint. A route with a `body` takes a JSON object
    of that (closed) type; anything else is a typed 400 before the handler runs. `status` is its success code."""
    query = dict(query or {})

    def wrap(fn: Callable) -> Callable:
        def view(**kwargs):
            try:
                args = {k: p.parse(k, request.args.get(k)) for k, p in query.items()}
            except _Bad as e:
                return _error(400, "bad_request", str(e))
            if body is not None:
                data = request.get_json(silent=True)
                wrong = body.check(data if data is not None else {}, "body")
                if wrong:
                    return _error(400, "bad_request", "; ".join(wrong[:5]))
                args["body"] = data if isinstance(data, dict) else {}
            return fn(args, **kwargs)
        view.__name__ = "v1_" + fn.__name__
        api_v1_bp.add_url_rule(path, view.__name__, view, methods=[method])
        bad = {"bad_request"} if (query or body is not None) else set()
        idem = _idem.applies(method, path)          # the writes core's Idempotency-Key layer covers
        if idem:
            bad |= set(_idem.REFUSALS)
        _ROUTES.append({"method": method, "path": path, "summary": summary, "query": query, "response": response,
                        "body": body, "status": status, "idempotent": idem,
                        "errors": tuple(sorted(set(errors) | bad))})
        return fn
    return wrap


def _error(status: int, code: str, message: str):
    return jsonify({"error": {"code": code, "message": message}}), status


@api_v1_bp.after_request
def _version_header(resp):
    if request.path == BASE or request.path.startswith(BASE + "/"):
        resp.headers[HEADER] = str(VERSION)
    return resp


def contract() -> Dict[str, Any]:
    """The whole v1 contract as plain JSON: what GET /api/v1 serves and docs/api/v1.json keeps."""
    return {
        "version": VERSION, "base": BASE, "header": HEADER,
        "error": ERROR.describe(),
        "idempotency": {"header": _idem.HEADER, "replayed_header": _idem.REPLAYED, "kept_s": _idem.TTL_S,
                        "errors": dict(sorted(_idem.REFUSALS.items()))},
        "routes": [{"method": r["method"], "path": r["path"], "summary": r["summary"],
                    "query": {k: p.describe() for k, p in sorted(r["query"].items())},
                    "body": r["body"].describe() if r.get("body") is not None else None,
                    "status": r.get("status", 200), "idempotent": bool(r.get("idempotent")),
                    "response": r["response"].describe(), "errors": list(r["errors"])}
                   for r in sorted(_ROUTES, key=lambda r: (r["path"], r["method"]))],
    }


def check_response(method: str, path: str, body: Any) -> List[str]:
    """What is wrong with a v1 answer against its declared type (for tests and for callers that check)."""
    for r in _ROUTES:
        if r["method"] == method and r["path"] == path:
            return r["response"].check(body)
    return ["%s %s is not a v1 route" % (method, path)]


@api_v1_bp.route(BASE, methods=["GET"])
def v1_index():
    return jsonify(contract())


# ── types and projections ───────────────────────────────────────────────────

def _num(v: Any) -> Optional[float]:
    return v if isinstance(v, (int, float)) and not isinstance(v, bool) else None


def _str(v: Any) -> Optional[str]:
    return v if isinstance(v, str) and v else None


HEALTH = Obj({"version": Int(), "status": Str(), "uptime_s": Int()})

CONVERSATION = Obj({
    "id": Str(), "title": Str(), "status": Str(), "project": Nullable(Str()), "pinned": Bool(),
    "created_at": Nullable(Num()), "last_active_at": Nullable(Num()), "turns": Int()})


def _conversation(c: dict) -> dict:
    totals = c.get("totals") if isinstance(c.get("totals"), dict) else {}
    turns = totals.get("turns")
    return {"id": str(c.get("id")), "title": str(c.get("title") or "New chat"),
            "status": str(c.get("status") or "active"), "project": _str(c.get("project")),
            "pinned": bool(c.get("pinned_at")), "created_at": _num(c.get("created_at")),
            "last_active_at": _num(c.get("last_active_at")),
            "turns": turns if isinstance(turns, int) and not isinstance(turns, bool) else 0}


MESSAGE = Obj({"id": Str(), "role": Str(), "text": Str(), "ts": Nullable(Num()), "off_record": Bool(),
               "forgotten": Bool()})

CARD = Obj({
    "id": Str(), "kind": Str(), "title": Str(), "status": Str(), "source_kind": Str(), "origin": Nullable(Str()),
    "created": Nullable(Str()), "modified": Nullable(Str()), "when": Nullable(Str()), "maker": Nullable(Str()),
    "signed": Bool(), "privacy": Nullable(Str()), "project": Nullable(Str()), "favorite": Bool(),
    "tags": ListOf(Str()), "badges": ListOf(Str()), "file_url": Nullable(Str())})
RELATION = Obj({"id": Str(), "how": Str(), "title": Str()})
CARD_DETAIL = Obj(dict(CARD.fields, body=Nullable(Str()), relations=ListOf(RELATION)))


def _strs(v: Any) -> List[str]:
    return [str(x) for x in v] if isinstance(v, list) else []


def _card(c: dict) -> dict:
    return {"id": str(c.get("id")), "kind": str(c.get("kind") or "file"), "title": str(c.get("title") or ""),
            "status": str(c.get("status") or ""), "source_kind": str(c.get("source_kind") or ""),
            "origin": _str(c.get("origin")), "created": _str(c.get("created")), "modified": _str(c.get("modified")),
            "when": _str(c.get("when")), "maker": _str(c.get("maker")), "signed": bool(c.get("signed")),
            "privacy": _str(c.get("privacy")), "project": _str(c.get("project")),
            "favorite": bool(c.get("favorite")), "tags": _strs(c.get("tags")), "badges": _strs(c.get("badges")),
            "file_url": _str(c.get("file_url"))}


SETTING_CHANGE = Obj({"id": Str(), "path": Str(), "label": Str(), "old": Str(), "new": Str(), "by": Str(),
                      "at": Num(), "undone": Bool(), "undoable": Bool()})


# ── routes ──────────────────────────────────────────────────────────────────

@_route(BASE + "/health", summary="Friday is up, and the API version.", response=HEALTH, errors=())
def health(args):
    try:
        from agent_friday.core import SERVER_START_TS
        up = int(time.time() - float(SERVER_START_TS))
    except Exception:
        up = 0
    return jsonify({"version": VERSION, "status": "ok", "uptime_s": max(0, up)})


@_route(BASE + "/conversations", summary="Every conversation, newest first.",
        response=Obj({"conversations": ListOf(CONVERSATION), "main_id": Str()}),
        query={"archived": Param("bool", default=False, about="include archived conversations")}, errors=())
def conversations(args):
    from agent_friday.services import conversations as conv
    conv.ensure_main()
    return jsonify({"conversations": [_conversation(c) for c in conv.list_all(include_archived=args["archived"])],
                    "main_id": conv.MAIN_ID})


@_route(BASE + "/conversations/<cid>", summary="One conversation, without its transcript.",
        response=Obj({"conversation": CONVERSATION}))
def conversation(args, cid):
    from agent_friday.services import conversations as conv
    c = conv.load(cid)
    if c is None:
        return _error(404, "not_found", "No such conversation.")
    return jsonify({"conversation": _conversation(c)})


@_route(BASE + "/conversations/<cid>/messages",
        summary="A conversation's messages. A forgotten turn is listed with its text withheld.",
        response=Obj({"messages": ListOf(MESSAGE)}),
        query={"limit": Param("int", low=1, high=5000, about="the newest N")})
def messages(args, cid):
    from agent_friday.services import conversations as conv
    from agent_friday.services import conversation_fts
    if conv.load(cid) is None:
        return _error(404, "not_found", "No such conversation.")
    rows = conv.messages(cid, args["limit"])
    try:
        gone = conversation_fts.forgotten_ids_strict([str(m.get("id")) for m in rows if m.get("id")])
        gone = set(gone) | set(conversation_fts.forgotten_messages(rows))
    except Exception:
        # the forgotten list cannot be read: withhold every text rather than show one that was forgotten
        return _error(503, "unavailable", "The list of forgotten turns could not be read; try again.")
    out = []
    for m in rows:
        mid = str(m.get("id") or "")
        forgotten = mid in gone
        out.append({"id": mid, "role": str(m.get("role") or ""),
                    "text": "" if forgotten else str(m.get("text") or ""), "ts": _num(m.get("ts")),
                    "off_record": bool(conv._is_off_record(m)), "forgotten": forgotten})
    return jsonify({"messages": out})


@_route(BASE + "/library/cards", summary="Library cards in a view, with the total.",
        response=Obj({"cards": ListOf(CARD), "total": Int()}),
        query={"view": Param("str", default="all", about="a Library view (all, today, progress, review, "
                                                         "published, kept)"),
               "q": Param("str", default="", about="search words"),
               "limit": Param("int", default=100, low=1, high=1000),
               "offset": Param("int", default=0, low=0, high=1000000)}, errors=())
def library_cards(args):
    from agent_friday.services import media_index as mi
    res = mi.query(view=args["view"], q=args["q"], limit=args["limit"], offset=args["offset"])
    total = res.get("total")
    return jsonify({"cards": [_card(c) for c in res.get("cards") or []],
                    "total": total if isinstance(total, int) else len(res.get("cards") or [])})


@_route(BASE + "/library/cards/<card_id>", summary="One Library card, its body and what it relates to.",
        response=Obj({"card": CARD_DETAIL}))
def library_card(args, card_id):
    from agent_friday.services import media_index as mi
    c = mi.get(card_id)
    if not c:
        return _error(404, "not_found", "No such card.")
    body = c.get("body")
    d = dict(_card(c), body=body if isinstance(body, str) else None,
             relations=[{"id": str(r.get("id")), "how": str(r.get("how")), "title": str(r.get("title") or "")}
                        for r in (c.get("relations") or []) if isinstance(r, dict)])
    return jsonify({"card": d})


@_route(BASE + "/settings/changes", summary="Recent setting changes Friday made, newest first, with their Undo.",
        response=Obj({"changes": ListOf(SETTING_CHANGE)}),
        query={"path": Param("str", default="", about="one Settings row's path"),
               "limit": Param("int", default=20, low=1, high=50)}, errors=())
def setting_changes(args):
    from agent_friday.services import setting_proposals as sp
    out = []
    for r in sp.changes(args["path"], args["limit"]):
        out.append({"id": str(r.get("id") or ""), "path": str(r.get("path") or ""), "label": str(r.get("label") or ""),
                    "old": str(r.get("old") or ""), "new": str(r.get("new") or ""), "by": str(r.get("by") or ""),
                    "at": _num(r.get("at")) or 0.0, "undone": bool(r.get("undone")),
                    "undoable": bool(r.get("undoable"))})
    return jsonify({"changes": out})


# ── slice 2: conversation writes, projects and goals (NS-31.1-3) ──────────────

TITLE_MAX = 120
NEW_CONVERSATION = Obj({"title": Str(), "project": Nullable(Str())}, optional={"title", "project"})
CONVERSATION_CHANGE = Obj({"title": Str(), "pinned": Bool(), "archived": Bool(), "project": Nullable(Str())},
                          optional={"title", "pinned", "archived", "project"})
BRANCH_AT = Obj({"message_id": Str()})
PROJECT = Obj({"id": Str(), "name": Str(), "archived": Bool(), "conversations": Int(),
               "created_at": Nullable(Num()), "updated_at": Nullable(Num())})
GOAL = Obj({"id": Str(), "title": Str(), "status": Str(), "deadline": Nullable(Str()), "milestones": Int(),
            "milestones_done": Int(), "created_at": Nullable(Str())})


def _title(body: dict):
    """(title or None, error or None) for a body that may carry one."""
    if "title" not in body:
        return None, None
    t = body["title"].strip()
    if not t or len(t) > TITLE_MAX:
        return None, "title must be 1 to %d characters" % TITLE_MAX
    return t, None


def _project_known(pid) -> bool:
    from agent_friday.services import projects
    return bool(pid) and projects.load(str(pid)) is not None


@_route(BASE + "/conversations", method="POST", status=201, summary="Start a conversation, optionally in a project.",
        body=NEW_CONVERSATION, response=Obj({"conversation": CONVERSATION}))
def conversation_create(args):
    from agent_friday.services import conversations as conv
    body = args["body"]
    title, bad = _title(body)
    if bad:
        return _error(400, "bad_request", bad)
    pid = body.get("project")
    if pid and not _project_known(pid):
        return _error(404, "not_found", "No such project.")
    c = conv.create(title=title or "New chat")
    if pid:
        c = conv.patch(c["id"], project=str(pid)) or c
    return jsonify({"conversation": _conversation(c)}), 201


@_route(BASE + "/conversations/<cid>", method="PATCH",
        summary="Rename, pin, archive or file a conversation. Fields left out are left as they are.",
        body=CONVERSATION_CHANGE, response=Obj({"conversation": CONVERSATION}))
def conversation_change(args, cid):
    from agent_friday.services import conversations as conv
    body = args["body"]
    if conv.load(cid) is None:
        return _error(404, "not_found", "No such conversation.")
    fields = {}
    title, bad = _title(body)
    if bad:
        return _error(400, "bad_request", bad)
    if title is not None:
        fields["title"] = title
    if "pinned" in body:
        fields["pinned_at"] = time.time() if body["pinned"] else None
    if "archived" in body:
        fields["status"] = "archived" if body["archived"] else "active"
    if "project" in body:
        pid = body["project"]
        if pid and not _project_known(pid):
            return _error(404, "not_found", "No such project.")
        fields["project"] = str(pid) if pid else None
    c = conv.patch(cid, **fields) if fields else conv.load(cid)
    if c is None:
        return _error(404, "not_found", "No such conversation.")
    return jsonify({"conversation": _conversation(c)})


@_route(BASE + "/conversations/<cid>/branch", method="POST", status=201,
        summary="A new conversation holding this one's lines up to and including a message (no memory is copied).",
        body=BRANCH_AT, response=Obj({"conversation": CONVERSATION}), errors=("not_found", "unavailable"))
def conversation_branch(args, cid):
    from agent_friday.services import conversations as conv
    try:
        c = conv.branch(cid, args["body"]["message_id"])
    except conv.BranchError:
        return _error(503, "unavailable", "The conversation could not be branched right now; try again.")
    except ValueError:
        c = None
    if c is None:
        return _error(404, "not_found", "No such message in this conversation.")
    return jsonify({"conversation": _conversation(c)}), 201


@_route(BASE + "/projects", summary="Every project, with how many conversations each holds.",
        response=Obj({"projects": ListOf(PROJECT)}),
        query={"archived": Param("bool", default=False, about="include archived projects")}, errors=())
def projects_list(args):
    from agent_friday.services import conversations as conv
    from agent_friday.services import projects
    counts: Dict[str, int] = {}
    for c in conv.list_all(include_archived=True):
        if c.get("project"):
            counts[str(c["project"])] = counts.get(str(c["project"]), 0) + 1
    out = [{"id": str(p.get("id")), "name": str(p.get("name") or "Untitled project"),
            "archived": bool(p.get("archived")), "conversations": counts.get(str(p.get("id")), 0),
            "created_at": _num(p.get("created_at")), "updated_at": _num(p.get("updated_at"))}
           for p in projects.list_all(include_archived=args["archived"])]
    return jsonify({"projects": out})


def _goal_statuses() -> Tuple[str, ...]:
    from agent_friday.services import goals
    return tuple(goals.STATUSES) + ("live",)


@_route(BASE + "/goals", summary="Your goals, each with its state and how far its milestones are.",
        response=Obj({"goals": ListOf(GOAL)}),
        query={"status": Param("str", default="", about="one state, or live for the four live states")}, errors=())
def goals_list(args):
    from agent_friday.services import goals
    status = args["status"] or None
    if status and status not in _goal_statuses():
        return _error(400, "bad_request", "status must be one of %s" % ", ".join(_goal_statuses()))
    out = []
    for g in goals.list_goals(status=status):
        ms = [m for m in (g.get("milestones") or []) if isinstance(m, dict)]
        out.append({"id": str(g.get("goal_id") or g.get("id") or ""), "title": str(g.get("title") or ""),
                    "status": str(g.get("status") or ""), "deadline": _str(g.get("deadline")),
                    "milestones": len(ms), "milestones_done": sum(1 for m in ms if m.get("status") == "done"),
                    "created_at": _str(g.get("created_at"))})
    return jsonify({"goals": out})


# ── slice 3: tasks and approvals, read-only (NS-31.1-3) ───────────────────────

TASK = Obj({"id": Str(), "name": Str(), "status": Str(), "created": Nullable(Num()), "started": Nullable(Num()),
            "ended": Nullable(Num()), "elapsed_s": Nullable(Int())})
APPROVAL = Obj({"id": Str(), "kind": Str(), "title": Str(), "detail_hidden": Bool(), "status": Str(),
                "lifecycle": Nullable(Str()), "created_at": Nullable(Num()), "decided_at": Nullable(Num()),
                "expires_at": Nullable(Num())})
#: The title of a card whose own title repeats what the action would carry (approvals.PRIVATE_DETAIL_KINDS).
HIDDEN_TITLE = "Open Friday to see what this card would do."


def _int(v: Any) -> Optional[int]:
    return int(v) if isinstance(v, (int, float)) and not isinstance(v, bool) else None


@_route(BASE + "/tasks", summary="Background tasks: what each is called, its state and timings. Never its prompt, "
                                 "result or log.",
        response=Obj({"tasks": ListOf(TASK)}),
        query={"status": Param("str", default="", about="only tasks in this state")}, errors=())
def tasks_list(args):
    from agent_friday.services import agent
    want = args["status"]
    out = []
    for t in agent._task_snapshot() or []:
        if not isinstance(t, dict) or (want and t.get("status") != want):
            continue
        out.append({"id": str(t.get("task_id") or ""), "name": str(t.get("name") or "Task"),
                    "status": str(t.get("status") or ""), "created": _num(t.get("created")),
                    "started": _num(t.get("started")), "ended": _num(t.get("ended")),
                    "elapsed_s": _int(t.get("elapsed"))})
    return jsonify({"tasks": out})


@_route(BASE + "/approvals", summary="Approval cards: kind, title, state and when. Never a card's payload; a card "
                                     "whose title repeats private detail shows a plain title instead.",
        response=Obj({"approvals": ListOf(APPROVAL)}),
        query={"status": Param("str", default="", about="pending, approved, denied, expired...")}, errors=())
def approvals_list(args):
    from agent_friday.services import approvals
    status = args["status"] or None
    if status and status not in approvals.STATUSES:
        return _error(400, "bad_request", "status must be one of %s" % ", ".join(sorted(approvals.STATUSES)))
    out = []
    for a in approvals.list_approvals(status=status):
        hidden = a.get("kind") in approvals.PRIVATE_DETAIL_KINDS
        lc = a.get("lifecycle")
        out.append({"id": str(a.get("approval_id") or ""), "kind": str(a.get("kind") or ""),
                    "title": HIDDEN_TITLE if hidden else str(a.get("title") or ""), "detail_hidden": hidden,
                    "status": str(a.get("status") or ""),
                    "lifecycle": lc if isinstance(lc, str) else (str(lc.get("state")) if isinstance(lc, dict)
                                                                 and lc.get("state") else None),
                    "created_at": _num(a.get("created_at")), "decided_at": _num(a.get("decided_at")),
                    "expires_at": _num(a.get("expires_at"))})
    return jsonify({"approvals": out})
