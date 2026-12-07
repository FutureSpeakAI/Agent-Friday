"""The HTTP surface for conversations.

THE UI HAS BEEN CALLING THESE ENDPOINTS ALL ALONG. `index.html` has a
conversation switcher, a per-chat model picker and a transcript loader, and
every one of them fetches `/api/conversations...` — six call sites. None of
those routes existed. The service layer underneath
(`services/conversations.py`) is complete: per-conversation directories, an
atomic message log, cost totals and a per-conversation `seat`. Only the doorway
was missing, so the switcher silently did nothing and every turn fell back to
Main.

That is why "multiple chat windows" looked like a big frontend project. Most of
it is already built on both sides; this is the join.

CONTRACT, taken from what the UI actually sends rather than from a design doc:

    GET    /api/conversations              -> {status, conversations, projects, main_id}
    POST   /api/conversations              -> {status, conversation}
    GET    /api/conversations/<cid>        -> {status, conversation}
    PATCH  /api/conversations/<cid>        -> {status, conversation, note?}
    GET    /api/conversations/<cid>/messages -> {status, messages}
    GET    /api/conversations/search?q=    -> {status, results}   (full-text, every conversation)
    DELETE /api/conversations/<cid>/messages/<mid> -> {status, deleted}  (every index at once)
    POST   /api/conversations/<cid>/branch {message_id} -> 201 {status, conversation}  (a transcript copy, no memory)
    GET    /api/projects                   -> {status, projects}
    POST   /api/projects                   -> {status, project}
    GET    /api/projects/<pid>             -> {status, project, conversations}
    PATCH  /api/projects/<pid>             -> {status, project, note?}
    DELETE /api/projects/<pid>             -> {status, deleted, detached, note}

The chat list carries the projects with it. The sidebar draws folders and
threads in one frame, and making it wait on a second request is how the
folders arrive a beat after their contents.

The PATCH response always carries the conversation as it now IS, never as it
was asked to be. The UI compares the two and tells the user when a binding did
not stick — a refusal that reports success is the failure this whole codebase
keeps having to fix.
"""
from __future__ import annotations

import logging
import time

from flask import Blueprint, jsonify, request

from agent_friday.services import conversations as _conv
from agent_friday.services import projects as _proj
from agent_friday.routes._errors import api_error

conversations_bp = Blueprint("conversations", __name__)

_log = logging.getLogger("friday.conversations")

#: Fields a client may set. Mirrors what `conversations.patch` accepts; listed
#: again here so an HTTP caller cannot reach a field the UI has no business
#: writing just because the service happens to allow it.
#:
#: `pinned` is NOT here. At the conversation level it holds pinned message ids
#: and is managed by clear/prune, not by the sidebar; thread pinning is
#: `pinned_at`. See the note in conversations._blank.
_PATCHABLE = ("title", "status", "seat", "pinned_at", "project")

#: What a project may have set over HTTP.
_PROJECT_PATCHABLE = ("name", "seat", "instructions", "color", "archived", "type")


def _project_seats() -> dict:
    """`{project_id: seat}` for one request, so summarising N chats costs one
    pass over the projects rather than a disk read per chat."""
    try:
        return {p.get("id"): p.get("seat") for p in _proj.list_all(
            include_archived=True)}
    except Exception:
        return {}


def _summary(conv: dict, project_seats: dict | None = None) -> dict:
    """What the switcher and the sidebar need, without the transcript."""
    return {
        "id": conv.get("id"),
        "title": conv.get("title") or "New chat",
        "status": conv.get("status") or "active",
        # Thread pinning. Older records predate the field and read as unpinned,
        # which is the right answer for them.
        "pinned_at": conv.get("pinned_at"),
        "project": conv.get("project"),
        # The codebase this chat's panel is bound to (services/codebases), or
        # None. The panel shows Preview, Files and Changes when it is set.
        "codebase": conv.get("codebase"),
        "seat": conv.get("seat"),
        # What this chat will ACTUALLY run on once its project's default is
        # taken into account. The sidebar shows this, because a chat in a
        # Bonsai project with no binding of its own is going to answer on
        # Bonsai and a row that showed nothing there would be lying by
        # omission. `seat` stays alongside it so the UI can still tell a
        # binding from an inheritance.
        "effective_seat": _conv.effective_seat_of(conv, project_seats),
        "created_at": conv.get("created_at"),
        "last_active_at": conv.get("last_active_at"),
        "totals": conv.get("totals") or {},
    }


def _project_summary(proj: dict, counts: dict | None = None) -> dict:
    pid = proj.get("id")
    return {
        "id": pid,
        "name": proj.get("name") or "Untitled project",
        "seat": proj.get("seat"),
        "instructions": proj.get("instructions") or "",
        "color": proj.get("color"),
        "archived": bool(proj.get("archived")),
        "created_at": proj.get("created_at"),
        "updated_at": proj.get("updated_at"),
        "conversations": (counts or {}).get(pid, 0),
        # what every chat in the project inherits (Chat Hub M2)
        "type": proj.get("type") or "general",
        "files": len(proj.get("files") or []),
        "codebases": list(proj.get("codebases") or []),
    }


@conversations_bp.route("/api/conversations", methods=["GET"])
def list_conversations():
    _conv.ensure_main()
    include_archived = request.args.get("archived") in ("1", "true", "yes")
    seats = _project_seats()
    convs = [_summary(c, seats)
             for c in _conv.list_all(include_archived=include_archived)]
    # The projects ride along with the chat list. The sidebar needs both to
    # draw one frame, and two endpoints it has to wait on separately is how a
    # sidebar renders its folders a beat after its chats.
    counts = {}
    for c in convs:
        pid = c.get("project")
        if pid:
            counts[pid] = counts.get(pid, 0) + 1
    projects = [_project_summary(p, counts) for p in _proj.list_all()]
    return jsonify({"status": "ok", "conversations": convs,
                    "projects": projects,
                    "main_id": _conv.MAIN_ID})


@conversations_bp.route("/api/conversations", methods=["POST"])
def create_conversation():
    data = request.get_json(silent=True) or {}
    title = str(data.get("title") or "New chat").strip()[:120] or "New chat"
    seat = data.get("seat") if isinstance(data.get("seat"), dict) else None
    conv = _conv.create(title=title, seat=seat)
    # "+ New chat" inside a project opens IN that project. Filed on creation
    # rather than left loose for the user to drag in afterwards, because the
    # folder they were looking at when they clicked is the answer to where it
    # goes.
    pid = str(data.get("project") or "").strip()
    if pid and _proj.load(pid):
        conv = _conv.patch(conv["id"], project=pid) or conv
    _log.info("created conversation %s (%r) project=%s",
              conv.get("id"), title, conv.get("project"))
    return jsonify({"status": "ok",
                    "conversation": _summary(conv, _project_seats())}), 201


@conversations_bp.route("/api/conversations/<cid>", methods=["GET"])
def get_conversation(cid):
    conv = _conv.load(cid)
    if conv is None:
        return jsonify({"status": "error",
                        "error": "no such conversation: %s" % cid}), 404
    return jsonify({"status": "ok",
                    "conversation": _summary(conv, _project_seats())})


@conversations_bp.route("/api/conversations/<cid>", methods=["PATCH"])
def patch_conversation(cid):
    data = request.get_json(silent=True) or {}
    fields = {k: data[k] for k in _PATCHABLE if k in data}
    if not fields:
        conv = _conv.load(cid)
        if conv is None:
            return jsonify({"status": "error",
                            "error": "no such conversation: %s" % cid}), 404
        return jsonify({"status": "ok", "conversation": _summary(conv)})

    note = None
    # A polling retry keeps its original reservation. It must never gain
    # new authority over a selection made by another window in the meantime.
    seat_change = None
    if "seat" in fields:
        retry = data.get("seat_change_id")
        seat_change = (retry if isinstance(retry, str) and retry else
                       _conv.begin_seat_change(cid))
    if "seat" in fields:
        seat = fields["seat"]
        note = _why_this_seat_cannot_be_bound(seat)
        if note:
            # Refuse the binding and say so, rather than accepting it and
            # letting the next turn discover the seat is not there.
            fields.pop("seat")
            _log.info("refused seat binding on %s: %s", cid, note)

    if "project" in fields:
        pid = fields["project"]
        if pid in (None, "", False):
            fields["project"] = None            # dragging a chat back out
        elif not _proj.load(str(pid)):
            # Filing into a folder that is not there would leave the chat
            # pointing at a ghost and invisible in every project view.
            fields.pop("project")
            note = ("there is no project %s, so this chat was left where it "
                    "was" % pid)
            _log.info("refused refile of %s: %s", cid, note)

    if "pinned_at" in fields:
        # The client sends true/false; the store keeps when, so pins order
        # themselves without a second field.
        v = fields["pinned_at"]
        fields["pinned_at"] = (time.time() if v is True
                               else None if v in (False, None, "")
                               else v)

    superseded = False
    if seat_change:
        conv, superseded = _conv.finish_seat_change(
            cid, seat_change, pending=isinstance(note, _SeatSurveyPending), **fields)
    else:
        conv = _conv.patch(cid, **fields) if fields else _conv.load(cid)
    if conv is None:
        return jsonify({"status": "error",
                        "error": "no such conversation: %s" % cid}), 404
    out = {"status": "ok", "conversation": _summary(conv, _project_seats())}
    if superseded:
        out["superseded"] = True
    if isinstance(note, _SeatSurveyPending) and not superseded:
        out["seat_pending"] = True
        out["seat_change_id"] = seat_change
    if note:
        out["note"] = note
    return jsonify(out)


# ── Projects ────────────────────────────────────────────────────────────────
#
# Folders for chats, plus the defaults that come with them. The store's
# docstring carries the reasoning; these are the doors.
#
# The refusal pattern is the one already used for seats above: the response
# always carries the object as it now IS, with a `note` when what was asked
# for did not happen. A refusal that reports success is the bug this codebase
# keeps having to fix.

@conversations_bp.route("/api/projects", methods=["GET"])
def list_projects():
    include_archived = request.args.get("archived") in ("1", "true", "yes")
    projs = _proj.list_all(include_archived=include_archived)
    counts = {}
    for c in _conv.list_all(include_archived=False):
        pid = c.get("project")
        if pid:
            counts[pid] = counts.get(pid, 0) + 1
    return jsonify({"status": "ok",
                    "projects": [_project_summary(p, counts) for p in projs]})


@conversations_bp.route("/api/projects", methods=["POST"])
def create_project():
    data = request.get_json(silent=True) or {}
    proj = _proj.create(
        name=str(data.get("name") or "New project"),
        seat=data.get("seat") if isinstance(data.get("seat"), dict) else None,
        instructions=str(data.get("instructions") or ""),
        color=data.get("color"),
        type=str(data.get("type") or "general"),
    )
    _log.info("created project %s (%r)", proj.get("id"), proj.get("name"))
    return jsonify({"status": "ok", "project": _project_summary(proj)}), 201


@conversations_bp.route("/api/projects/<pid>", methods=["GET"])
def get_project(pid):
    proj = _proj.load(pid)
    if proj is None:
        return jsonify({"status": "error",
                        "error": "no such project: %s" % pid}), 404
    seats = _project_seats()
    members = [_summary(c, seats) for c in _conv.list_all(include_archived=False)
               if c.get("project") == pid]
    return jsonify({"status": "ok",
                    "project": _project_summary(proj, {pid: len(members)}),
                    "conversations": members})


@conversations_bp.route("/api/projects/<pid>", methods=["PATCH"])
def patch_project(pid):
    data = request.get_json(silent=True) or {}
    fields = {k: data[k] for k in _PROJECT_PATCHABLE if k in data}

    note = None
    if "seat" in fields and isinstance(fields["seat"], dict):
        # A project seat contends for the GPU exactly as a chat seat does, so
        # it answers to the same rule. Refusing here rather than at first use
        # means the user learns it while setting the default, not while
        # waiting on a turn that has already hung.
        note = _why_this_seat_cannot_be_bound(fields["seat"])
        if note:
            fields.pop("seat")
            _log.info("refused seat default on project %s: %s", pid, note)

    proj = _proj.patch(pid, **fields) if fields else _proj.load(pid)
    if proj is None:
        return jsonify({"status": "error",
                        "error": "no such project: %s" % pid}), 404
    out = {"status": "ok", "project": _project_summary(proj)}
    if note:
        out["note"] = note
    return jsonify(out)


@conversations_bp.route("/api/projects/<pid>", methods=["DELETE"])
def delete_project(pid):
    if _proj.load(pid) is None:
        return jsonify({"status": "error",
                        "error": "no such project: %s" % pid}), 404
    detached = _proj.delete(pid)
    _log.info("deleted project %s, detached %d conversation(s)", pid, detached)
    # Say how many chats came loose. Deleting a folder that held nine threads
    # should not look identical to deleting an empty one.
    return jsonify({"status": "ok", "deleted": pid, "detached": detached,
                    "note": ("%d conversation(s) were moved out of the project "
                             "and kept" % detached) if detached else None})


# ── A project's files and codebases (Chat Hub M2) ─────────────────────────────
# A project holds files its chats can read, and the codebases the Build panel
# works on. Both are kept by services/projects; every chat filed in the project
# is told about them each turn (projects.context_block).

@conversations_bp.route("/api/projects/<pid>/files", methods=["GET"])
def project_files(pid):
    if _proj.load(pid) is None:
        return jsonify({"status": "error", "error": "no such project: %s" % pid}), 404
    return jsonify({"status": "ok", "files": _proj.list_files(pid)})


@conversations_bp.route("/api/projects/<pid>/files", methods=["POST"])
def project_add_file(pid):
    if _proj.load(pid) is None:
        return jsonify({"status": "error", "error": "no such project: %s" % pid}), 404
    data = request.get_json(silent=True) or {}
    name = str(data.get("name") or "")
    if data.get("content_base64") is not None:
        import base64
        try:
            blob = base64.b64decode(str(data.get("content_base64")), validate=True)
        except Exception:
            return jsonify({"status": "error", "error": "content_base64 is not base64"}), 400
    else:
        blob = str(data.get("content") or "").encode("utf-8")
    try:
        entry = _proj.add_file(pid, name, blob)
    except RuntimeError as e:          # off the record: nothing is written
        return api_error(e, "Couldn't add that file", 409, key="error")
    except ValueError as e:
        code = 413 if "large" in str(e) or "cap" in str(e) else 400
        return api_error(e, "Couldn't add that file", code, key="error")
    return jsonify({"status": "ok", "file": entry}), 201


@conversations_bp.route("/api/projects/<pid>/files/<path:name>", methods=["GET"])
def project_file(pid, name):
    blob = _proj.read_file(pid, name) if _proj.load(pid) is not None else None
    if blob is None:
        return jsonify({"status": "error", "error": "no such file"}), 404
    import mimetypes
    mime = mimetypes.guess_type(name)[0] or "application/octet-stream"
    if mime.startswith("text/") or mime in ("application/json",):
        mime += "; charset=utf-8"
    from flask import Response
    return Response(blob, mimetype=mime)


@conversations_bp.route("/api/projects/<pid>/files/<path:name>", methods=["DELETE"])
def project_remove_file(pid, name):
    if _proj.load(pid) is None:
        return jsonify({"status": "error", "error": "no such project: %s" % pid}), 404
    try:
        removed = _proj.remove_file(pid, name)
    except RuntimeError as e:
        return api_error(e, "Couldn't remove that file", 409, key="error")
    if not removed:
        return jsonify({"status": "error", "error": "no such file"}), 404
    return jsonify({"status": "ok", "removed": name})


@conversations_bp.route("/api/projects/<pid>/codebases", methods=["POST"])
def project_connect_codebase(pid):
    data = request.get_json(silent=True) or {}
    cid = str(data.get("codebase") or "")
    try:
        proj = _proj.connect_codebase(pid, cid)
    except KeyError as e:
        return jsonify({"status": "error", "error": "no such %s" % e.args[0]}), 404
    return jsonify({"status": "ok", "project": _project_summary(proj)})


@conversations_bp.route("/api/projects/<pid>/codebases/<cid>", methods=["DELETE"])
def project_disconnect_codebase(pid, cid):
    try:
        proj = _proj.disconnect_codebase(pid, cid)
    except KeyError as e:
        return jsonify({"status": "error", "error": "no such %s" % e.args[0]}), 404
    return jsonify({"status": "ok", "project": _project_summary(proj)})


@conversations_bp.route("/api/conversations/<cid>/codebase", methods=["POST"])
def conversation_codebase(cid):
    """Bind this chat to a codebase (the Build switch, chat-hub.md M3a), or
    unbind it with {codebase: null}. Both sides are written together."""
    from agent_friday.services import codebases as _cb
    if _conv.load(cid) is None:
        return jsonify({"status": "error", "error": "no such conversation: %s" % cid}), 404
    data = request.get_json(silent=True) or {}
    target = data.get("codebase")
    if target:
        if _cb.load(str(target)) is None:
            return jsonify({"status": "error", "error": "no such codebase: %s" % target}), 404
        _cb.bind(str(target), cid)
    else:
        current = (_conv.load(cid) or {}).get("codebase")
        _conv.patch(cid, codebase=None)
        if current:
            rec = _cb.load(current)
            if rec is not None and rec.get("conversation_id") == cid:
                rec["conversation_id"] = None
                _cb._save(rec)
    return jsonify({"status": "ok", "conversation": _summary(_conv.load(cid), _project_seats())})


@conversations_bp.route("/api/conversations/<cid>/messages", methods=["GET"])
def conversation_messages(cid):
    if _conv.load(cid) is None:
        return jsonify({"status": "error",
                        "error": "no such conversation: %s" % cid}), 404
    try:
        limit = int(request.args.get("limit") or 0) or None
    except Exception:
        limit = None
    return jsonify({"status": "ok", "messages": _conv.messages(cid, limit)})


@conversations_bp.route("/api/conversations/search", methods=["GET"])
def conversation_search():
    """Full-text search over every conversation (services/conversation_fts)."""
    from agent_friday.services import conversation_fts
    q = (request.args.get("q") or "").strip()
    if not q:
        return jsonify({"status": "ok", "results": []})
    try:
        hits = conversation_fts.search(q, since=request.args.get("since"),
                                       until=request.args.get("until"), limit=30)
    except Exception:
        return jsonify({"status": "error", "error": "Search is not available right now.",
                        "results": []})
    return jsonify({"status": "ok", "results": hits})


@conversations_bp.route("/api/conversations/<cid>/messages/<mid>", methods=["DELETE"])
def conversation_delete_message(cid, mid):
    """Delete one message from the transcript and from every index at once:
    full-text search, vector memory, the chat mirror, the review buffer."""
    from agent_friday.services import conversation_fts
    if _conv.load(cid) is None:
        return jsonify({"status": "error", "error": "no such conversation: %s" % cid}), 404
    res = conversation_fts.delete_message(cid, mid)
    if not res.get("ok"):
        return jsonify({"status": "error", "error": res.get("error")}), 404
    return jsonify({"status": "ok", "deleted": mid})


@conversations_bp.route("/api/conversations/<cid>/branch", methods=["POST"])
def branch_conversation(cid):
    """A new chat holding this one's lines up to and including `message_id` (NS-21.4-5). The copies are a
    transcript only, never a second memory: services/conversations.branch says why."""
    data = request.get_json(silent=True) or {}
    mid = data.get("message_id")
    if not isinstance(mid, str) or not mid.strip():
        return jsonify({"status": "error", "error": "say which message to branch from"}), 404
    try:
        conv = _conv.branch(cid, mid)
    except _conv.BranchError as e:
        return jsonify({"status": "error", "error": "Could not branch: %s. Try again in a moment." % e}), 503
    except ValueError:
        conv = None
    if conv is None:
        return jsonify({"status": "error",
                        "error": "there is no such message in this conversation to branch from"}), 404
    _log.info("branched conversation %s at a message into %s", cid, conv.get("id"))
    return jsonify({"status": "ok", "conversation": _summary(conv, _project_seats())}), 201


class _SeatSurveyPending(str):
    """A local binding can be retried when its occupancy survey finishes."""


def _why_this_seat_cannot_be_bound(seat) -> str | None:
    """A reason this seat cannot be given to a conversation, or None.

    ONE LOCAL MODEL AT A TIME ON THIS HARDWARE. Two 27B seats do not fit in
    12 GB — measured: two bonsai2:27b servers held 11,605 MiB of
    12,282 between them and every turn sent into that state hung. Letting a
    second conversation quietly bind a different local model is offering the
    user something the machine cannot do, and they find out as a hang rather
    than as a sentence.

    CONSERVATIVE ON PURPOSE. Only a POSITIVE reading of a different local
    model actually serving is grounds for refusal; every failure to look
    returns None and the binding is allowed. "I could not check" is not "it is
    occupied", and a picker that refuses on a failed probe is worse than one
    that occasionally over-promises — the same rule applied to seat presence
    everywhere else in this codebase.
    """
    if not isinstance(seat, dict):
        return None
    model = (seat.get("model") or "").strip()
    if not model:
        return None                       # unbinding is always allowed
    try:
        from agent_friday.services import local_seats
        if not local_seats._is_local_name(model):
            return None                   # cloud seats do not contend
    except Exception:
        return None
    try:
        from agent_friday.services.residency_arbiter import survey_live_seats
        from agent_friday.services.machine_probe import snapshot

        def survey():
            try:
                return {"live": survey_live_seats() or {}, "failed": False}
            except Exception:
                return {"live": {}, "failed": True}

        result, _at, reading = snapshot(
            "conversations:live-seats", survey,
            fresh_for=5.0, budget=0.1, default=None, allow_blocking=False)
        # A check still running is not a failed check. Keep the previous
        # selection until the pending survey answers, without holding this
        # request open. An actual failed survey retains the fail-open policy.
        if result is None or reading != "fresh":
            return _SeatSurveyPending(
                "Friday is still checking which local model is serving. "
                "Your model choice has not changed; try again in a moment.")
        if result["failed"]:
            return None
        live = result["live"]
    except Exception:
        return None
    # THE ARBITER'S OWN SWAPS ARE NOT CONTENTION. A model the plan leases for
    # deep thinking is brought up for its turn by the arbiter, which parks the
    # pinned seats first and restores them after (services/heavy_turn.py), so
    # FridayWeaver serving is not a reason to refuse Bonsai 2.5. And a helper
    # the plan runs on the processor takes no card space at all: refusing
    # FridayWeaver because the CPU-only Ternary sidekick was up was how a bind
    # of the model already serving got "only room for one local model".
    try:
        from agent_friday.services import heavy_turn
        if model == heavy_turn.leased_heavy_model():
            return None
        _cpu = heavy_turn.cpu_only_models()
    except Exception:
        _cpu = set()
    others = [m for m in live if m and m != model and m not in _cpu]
    if not others:
        return None
    return ("%s is already serving on this machine and there is only room for "
            "one local model at a time. Free it first, or give this chat a "
            "cloud model." % others[0])
