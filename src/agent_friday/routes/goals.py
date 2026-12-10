"""
Agent Friday — Durable Goals & Approvals API
FutureSpeak.AI · Asimov's Mind

V6_WHOLENESS_SPEC.md §4 Phase 5 / AUTONOMY_SPEC.md §8 (A3). API-complete;
GoalsWS (the UI panel) is deferred to A8 per AUTONOMY_SPEC §2 — this build is
backend/API-first.

  GET    /api/goals                              list (?status=)
  POST   /api/goals                               create
  GET    /api/goals/<goal_id>                     detail
  PATCH  /api/goals/<goal_id>                     update mutable fields
  POST   /api/goals/<goal_id>/transition          {"status": "..."} — state-machine move
  POST   /api/goals/<goal_id>/milestones          add a milestone
  POST   /api/goals/<goal_id>/milestones/<mid>/run   advance one attempt-cycle now
  POST   /api/goals/<goal_id>/milestones/<mid>/restart  start a milestone a restart
                                                   or a failed run stopped; needs
                                                   {"confirm_unknown_outcome": true}
                                                   from a click on Friday's own page
  GET    /api/goals/<goal_id>/receipts            signed proof-of-work receipts
  GET    /api/goals/summary                       the Goals card (?finished=1 adds archived)
  GET    /api/goals/review                        latest weekly review doc
  POST   /api/goals/review/run                    force-run the weekly review job now

General approval queue (services/approvals.py) — not goal-specific, but
exposed from this Blueprint per AUTONOMY_SPEC A3's "routes/goals.py — CRUD +
approve + receipts + review":

  GET    /api/approvals                           list (?status=, ?subject_type=, ?kind=)
  GET    /api/approvals/<approval_id>              detail
  POST   /api/approvals/<approval_id>/decide       {"decision": "approve"|"deny", "note"?}
                                                   -> {"won": bool, "already_decided": bool}
  GET    /api/approvals/events                    SSE: pending list, then pending/resolved

Reads are open (mirrors routes/scheduler.py's own read/mutate split);
mutations require an authenticated session (@login_required — loopback
callers, i.e. the desktop app itself, are always trusted).

Note on run_milestone_route: this executes SYNCHRONOUSLY within the request,
matching orchestrator.delegate()'s own "spawn, block until done, return"
philosophy (V6 §2 substrate table lists orchestrator.delegate as exactly this
shape). The PRIMARY autonomous execution path for real goal progress is the
scheduler-driven services.goals.run_due_milestones tick (registered as the
'goal_milestones_tick' builtin), not this endpoint — this route exists as an
on-demand "run it now" utility (the same relationship
POST /api/schedules/<id>/run-now has to the scheduler's own tick loop, except
that one dispatches to a background thread and returns immediately; this one
is intentionally synchronous so a caller gets the actual outcome — done /
escalated / pending_approval / budget_exceeded — in the response body without
a second poll).
"""
from __future__ import annotations

from flask import Blueprint, jsonify, request

from agent_friday.services import screen_click as _screen_click
from agent_friday.core import login_required
from agent_friday.services import goals as _goals
from agent_friday.services import approvals as _approvals
from agent_friday.services import card_facts as _card_facts
from agent_friday.routes._errors import api_error, public_result
from agent_friday.user_errors import message_only

goals_bp = Blueprint("goals", __name__)

#: Milestone fields only Friday itself writes. A request names a milestone's
#: work; it never sets how far that work got (a milestone posted as already
#: running or done would be settled or counted as if Friday had done it).
_SERVER_MILESTONE_FIELDS = ("status", "done_at", "verification", "approval_id", "attempts",
                            "artifacts", "run", "last_run", "blocker", "last_blocker")


def _requested_milestone(m):
    if not isinstance(m, dict):
        return {}
    return {k: v for k, v in m.items() if k not in _SERVER_MILESTONE_FIELDS}


# ── A press on this PC's own screen ────────────────────────────────────────
# Approving a card over HTTP is a press on a card in Friday's page, and it counts
# only when that page is open on this PC (services/screen_click.screen_session:
# loopback with no forwarding evidence, a local Host, this launch's desk key).
# A tap through a tunnel, a proxy or a LAN bind, a script on this PC, or a page
# that never fetched the desk key approves nothing. Declining stays open to every
# channel. Voice and a typed reply have their own paths and their own rules.

def _press_required(approval_id, decision):
    """None when this decision may go ahead, else the response that refuses it."""
    if decision != "approve" or _screen_click.screen_session(request):
        return None
    if approval_id is not None and not _approvals.get_approval(approval_id):
        return jsonify({"ok": False, "error": "not found"}), 404
    return _screen_click.press_refusal(
        request, "Approve this with a press on the card, on the computer Friday runs on.")


@goals_bp.route("/api/desk/where", methods=["GET"])
@login_required
def desk_where():
    """Where Friday's page on this PC fetches this launch's desk key: a port on
    127.0.0.1 and the launch's epoch (services/desk_press). Neither is secret: a
    browser on another device cannot reach that address."""
    from agent_friday.services import desk_press as _dp
    resp = jsonify(_dp.where())
    resp.headers["Cache-Control"] = "no-store"
    return resp


# ═══════════════════════════════════════════════════════════════════════════
#  Goals CRUD
# ═══════════════════════════════════════════════════════════════════════════

@goals_bp.route("/api/goals", methods=["GET"])
def list_goals_route():
    status = request.args.get("status")
    if status and status not in _goals.STATUSES + _goals.LEGACY_STATUSES + ("live",):
        return jsonify({"ok": False, "error": f"status must be one of {sorted(_goals.STATUSES)} or 'live'"}), 400
    return jsonify({"ok": True, "goals": _goals.list_goals(status=status),
                    "unreadable": _goals.unreadable_goals()})


@goals_bp.route("/api/goals/summary", methods=["GET"])
def goals_summary_route():
    """The Goals card: every goal with its state, what each milestone waits
    on, and the moves the owner can make (§17.13)."""
    include = request.args.get("finished") in ("1", "true", "yes")
    return jsonify({"ok": True, **_goals.summaries(include_finished=include)})


@goals_bp.route("/api/goals", methods=["POST"])
@login_required
def create_goal_route():
    data = request.get_json(silent=True) or {}
    title = (data.get("title") or "").strip()
    if not title:
        return jsonify({"ok": False, "error": "title is required"}), 400
    verification_mode = data.get("verification_mode", "auto")
    if verification_mode not in ("auto", "manual"):
        return jsonify({"ok": False, "error": "verification_mode must be 'auto' or 'manual'"}), 400
    status = data.get("status", "proposed")
    if status not in ("proposed", "draft", "approved", "active", "paused"):
        return jsonify({"ok": False, "error": "a new goal starts proposed, approved, active or paused"}), 400
    try:
        goal = _goals.create_goal(
            title=title, description=data.get("description", ""),
            owner=data.get("owner", "owner"), deadline=data.get("deadline"),
            milestones=[_requested_milestone(m) for m in (data.get("milestones") or [])],
            success_criteria=data.get("success_criteria", ""),
            linked_schedules=data.get("linked_schedules"), linked_chains=data.get("linked_chains"),
            budget_cap_mψ=data.get("budget_cap_mψ", 0),
            approval_required=bool(data.get("approval_required", False)),
            verification_mode=verification_mode, status=status,
        )
    except Exception as e:
        return api_error(e, "Couldn't create the goal", 400, shape="ok")
    return jsonify({"ok": True, "goal": goal}), 201


@goals_bp.route("/api/goals/drafts", methods=["GET"])
@login_required
def goal_drafts_route():
    """Goal drafts Friday wrote from conversation (draft_goal), waiting for
    the owner: each with its questions, plain summary and summary_id."""
    from agent_friday.services import goal_tools
    return jsonify({"ok": True, "drafts": goal_tools.drafts()})


@goals_bp.route("/api/goals/drafts/<draft_id>", methods=["DELETE"])
@login_required
def goal_draft_discard_route(draft_id):
    from agent_friday.services import goal_tools
    if not goal_tools.discard(str(draft_id)[:40]):
        return jsonify({"ok": False, "error": "no such draft"}), 404
    return jsonify({"ok": True})


@goals_bp.route("/api/goals/draft", methods=["POST"])
@login_required
def draft_goal_route():
    """§17.4: what Friday understood, the questions it still needs answered,
    and the goal in plain words. Creates nothing."""
    from agent_friday.services import goal_definition
    spec = request.get_json(silent=True)
    if not isinstance(spec, dict):
        return jsonify({"ok": False, "error": "send the goal as a JSON object"}), 400
    return jsonify({"ok": True, **goal_definition.draft(spec)})


@goals_bp.route("/api/goals/define", methods=["POST"])
@login_required
def define_goal_route():
    """Create the goal the owner confirmed: {"goal": <the same spec>,
    "summary_id": <from /api/goals/draft>}. Refused (409) while a question is
    open or when the goal is not the one whose summary was confirmed."""
    from agent_friday.services import goal_definition
    body = request.get_json(silent=True)
    if not isinstance(body, dict) or not isinstance(body.get("goal"), dict):
        return jsonify({"ok": False, "error": "send {goal, summary_id}"}), 400
    # The owner's yes to the summary is a click in Friday's own window: a
    # program on this PC can draft a goal, but cannot confirm one for them.
    if not _screen_click.screen_session(request):
        return jsonify({"ok": False, "error": "needs_screen_click",
                        "message": "Confirm a new goal from the Goals card in Friday's window."}), 403
    try:
        goal = _goals.define_goal(body["goal"], body.get("summary_id"))
    except goal_definition.DefinitionRefused as e:
        return api_error(e, "Couldn't create the goal", 409, shape="ok")
    if isinstance(body.get("draft_id"), str):
        # A draft Friday wrote from conversation is used up once confirmed.
        from agent_friday.services import goal_tools
        goal_tools.discard(body["draft_id"][:40])
    return jsonify({"ok": True, "goal": goal}), 201


@goals_bp.route("/api/goals/<goal_id>", methods=["GET"])
def get_goal_route(goal_id):
    goal = _goals.get_goal(goal_id)
    if not goal:
        return jsonify({"ok": False, "error": "not found"}), 404
    return jsonify({"ok": True, "goal": goal})


@goals_bp.route("/api/goals/<goal_id>", methods=["PATCH", "POST"])
@login_required
def update_goal_route(goal_id):
    patch = request.get_json(silent=True) or {}
    if not isinstance(patch, dict):
        return jsonify({"ok": False, "error": "send a JSON object"}), 400
    if "autonomy" in patch:
        # Letting Friday do more on her own is the owner's click, never a
        # request from a program (tightening needs no click).
        from agent_friday.services import goal_definition
        current = _goals.get_goal(goal_id)
        if current is not None and goal_definition.loosens(current.get("autonomy"), patch["autonomy"]) \
                and not _screen_click.screen_session(request):
            return jsonify({"ok": False, "error": "needs_screen_click",
                            "message": "Allow more from the Goals card in Friday's window."}), 403
    try:
        goal = _goals.update_goal(goal_id, patch)
    except ValueError as e:
        return api_error(e, "Couldn't update the goal", 400, shape="ok")
    if not goal:
        return jsonify({"ok": False, "error": "not found"}), 404
    return jsonify({"ok": True, "goal": goal})


@goals_bp.route("/api/goals/<goal_id>/transition", methods=["POST"])
@login_required
def transition_goal_route(goal_id):
    data = request.get_json(silent=True) or {}
    new_status = (data.get("status") or "").strip()
    if new_status not in _goals.STATUSES + _goals.LEGACY_STATUSES:
        return jsonify({"ok": False, "error": f"status must be one of {sorted(_goals.STATUSES)}"}), 400
    try:
        goal = _goals.transition_goal(goal_id, new_status, reason=data.get("reason", ""))
    except KeyError:
        return jsonify({"ok": False, "error": "not found"}), 404
    except ValueError as e:
        return api_error(e, "Couldn't update the goal", 409, shape="ok")
    return jsonify({"ok": True, "goal": goal})


@goals_bp.route("/api/goals/<goal_id>/milestones", methods=["POST"])
@login_required
def add_milestone_route(goal_id):
    data = request.get_json(silent=True) or {}
    if not (data.get("name") or "").strip():
        return jsonify({"ok": False, "error": "milestone name is required"}), 400
    goal = _goals.add_milestone(goal_id, _requested_milestone(data))
    if not goal:
        return jsonify({"ok": False, "error": "not found"}), 404
    return jsonify({"ok": True, "goal": goal}), 201


@goals_bp.route("/api/goals/<goal_id>/milestones/<milestone_id>/run", methods=["POST"])
@login_required
def run_milestone_route(goal_id, milestone_id):
    result = _goals.run_milestone(goal_id, milestone_id)
    if "error" in result and result.get("status") is None:
        # goal/milestone not found, or goal not active — a request-shape problem
        return jsonify(public_result(result, "Couldn't run the milestone")), 404 if "not found" in (result.get("error") or "") else 409
    return jsonify(public_result(result, "Couldn't run the milestone")), 200


@goals_bp.route("/api/goals/<goal_id>/milestones/<milestone_id>/restart", methods=["POST"])
@login_required
def restart_milestone_route(goal_id, milestone_id):
    """Start again a milestone that a restart or a failed run stopped. Its
    earlier attempt had begun, so a step such as a send may already have
    happened: the confirmation must be a click on Friday's own page, never a
    word or a program that names itself the owner (services/screen_click)."""
    data = request.get_json(silent=True) or {}
    confirm = data.get("confirm_unknown_outcome") is True
    if confirm and not _screen_click.screen_session(request):
        return jsonify({"ok": False, "error": "needs_screen_click",
                        "message": "Starting this again is confirmed with a click in Friday's own window."}), 403
    result = _goals.restart_milestone(goal_id, milestone_id, confirm_unknown_outcome=confirm)
    if result.get("status") == "not_found":
        return jsonify({"ok": False, "error": "not found"}), 404
    if not result.get("ok"):
        return jsonify({"ok": False, "status": result.get("status"),
                        "message": message_only(result.get("error") or "")}), 409
    return jsonify(public_result(result, "Couldn't start the milestone again")), 200


@goals_bp.route("/api/goals/<goal_id>/receipts", methods=["GET"])
def get_receipts_route(goal_id):
    receipts = _goals.get_receipts(goal_id)
    if receipts is None:
        return jsonify({"ok": False, "error": "not found"}), 404
    return jsonify({"ok": True, "receipts": receipts, "count": len(receipts)})


# ═══════════════════════════════════════════════════════════════════════════
#  Weekly review
# ═══════════════════════════════════════════════════════════════════════════

@goals_bp.route("/api/goals/review", methods=["GET"])
def get_review_route():
    review = _goals.latest_review()
    if not review:
        return jsonify({"ok": True, "review": None})
    return jsonify(public_result({"ok": True, "review": review}, "Couldn't load the review"))


@goals_bp.route("/api/goals/review/run", methods=["POST"])
@login_required
def run_review_route():
    result = _goals.run_weekly_review()
    return jsonify({"ok": True, **result})


# ═══════════════════════════════════════════════════════════════════════════
#  Outcome memory (north star §4.7; services/outcome_memory)
# ═══════════════════════════════════════════════════════════════════════════
#
# Owner only: a signed-in session (login_required) and the owner principal.
# An observer credential (or any principal that is not the owner) gets 403,
# not a sealed copy. Writes go through login_required like every mutation here.
#   GET    /api/outcomes                      list (?limit=, newest first; ?due=1 due revisits;
#                                             ?export=1 every record, readable)
#   POST   /api/outcomes/<id>/correct         {"outcome"?, "unresolved"?, "note"?}: a correction event
#   POST   /api/outcomes/<id>/resolve         {"note"?}
#   DELETE /api/outcomes/<id>                 forget one record (deletion receipt)
#   POST   /api/outcomes/forget               {"goal_id"|"action_id"|"task_id"}: forget its records

def _owner_only():
    try:
        from flask import g as _g
        who = getattr(_g, "friday_principal", "user") or "user"
    except Exception:
        who = "user"
    if who != "user":
        return jsonify({"ok": False, "error": "outcomes are only served to the owner"}), 403
    return None


def _outcome_id(rid):
    rid = str(rid or "")
    return rid if rid.startswith("out_") and len(rid) <= 40 and rid[4:].isalnum() else None


@goals_bp.route("/api/outcomes", methods=["GET"])
@login_required
def list_outcomes_route():
    refused = _owner_only()
    if refused:
        return refused
    from agent_friday.services import outcome_memory as _om
    if request.args.get("export") in ("1", "true", "yes"):
        resp = jsonify({"ok": True, **_om.export()})
        resp.headers["Content-Disposition"] = "attachment; filename=friday-outcomes.json"
        return resp
    try:
        limit = int(request.args.get("limit") or 100)
    except (TypeError, ValueError):
        limit = 100
    rows = _om.due_revisits() if request.args.get("due") in ("1", "true", "yes") else _om.records(limit=limit)
    return jsonify({"ok": True, "outcomes": rows, "count": len(rows), "total": _om.count(),
                    "limit": _om.LIST_MAX})


@goals_bp.route("/api/outcomes/<rid>/correct", methods=["POST"])
@login_required
def correct_outcome_route(rid):
    refused = _owner_only()
    if refused:
        return refused
    rid = _outcome_id(rid)
    if not rid:
        return jsonify({"ok": False, "error": "not found"}), 404
    from agent_friday.services import outcome_memory as _om
    body = request.get_json(silent=True) or {}
    out = _om.correct(rid, outcome=body.get("outcome"), unresolved=body.get("unresolved"),
                      note=body.get("note") if isinstance(body.get("note"), str) else None)
    if not out.get("ok"):
        code = 404 if out.get("error") == "not_found" else 400
        return jsonify({"ok": False, "error": str(out.get("error"))[:200]}), code
    return jsonify(out)


@goals_bp.route("/api/outcomes/<rid>/resolve", methods=["POST"])
@login_required
def resolve_outcome_route(rid):
    refused = _owner_only()
    if refused:
        return refused
    rid = _outcome_id(rid)
    if not rid:
        return jsonify({"ok": False, "error": "not found"}), 404
    from agent_friday.services import outcome_memory as _om
    body = request.get_json(silent=True) or {}
    out = _om.resolve(rid, note=body.get("note") if isinstance(body.get("note"), str) else None)
    if not out.get("ok"):
        code = 404 if out.get("error") == "not_found" else 400
        return jsonify({"ok": False, "error": str(out.get("error"))[:200]}), code
    return jsonify(out)


@goals_bp.route("/api/outcomes/<rid>", methods=["DELETE"])
@login_required
def forget_outcome_route(rid):
    refused = _owner_only()
    if refused:
        return refused
    rid = _outcome_id(rid)
    if not rid:
        return jsonify({"ok": False, "error": "not found"}), 404
    from agent_friday.services import outcome_memory as _om
    out = _om.forget_record(rid)
    if not out.get("ok"):
        return jsonify(out), 404 if out.get("error") == "not_found" else 400
    return jsonify(out)


@goals_bp.route("/api/outcomes/forget", methods=["POST"])
@login_required
def forget_outcomes_route():
    refused = _owner_only()
    if refused:
        return refused
    from agent_friday.services import outcome_memory as _om
    body = request.get_json(silent=True) or {}
    for kind in ("goal", "action", "task"):
        ident = body.get(kind + "_id")
        if isinstance(ident, str) and ident.strip():
            return jsonify(_om.forget_subject(kind, ident.strip()))
    return jsonify({"ok": False, "error": "say which goal_id, action_id or task_id"}), 400


# ═══════════════════════════════════════════════════════════════════════════
#  General approval queue (services/approvals.py)
# ═══════════════════════════════════════════════════════════════════════════

# AN APPROVAL CARD IS NOT AN ORDINARY READ.
#
# The module header's "reads are open" split is right for goals and routines -
# a status list is not sensitive. An approval is different: it is the full
# description of an action Friday is waiting to take, including whatever
# argument it carries, and the queue is a map of what this machine is about to
# do next. `/decide` was already gated; reading the card was not, so the
# contents were available to any non-loopback caller while the decision was
# protected. Loopback - the desktop app - is unaffected either way.
@goals_bp.route("/api/approvals", methods=["GET"])
@login_required
def list_approvals_route():
    status = request.args.get("status")
    subject_type = request.args.get("subject_type")
    kind = request.args.get("kind")
    if status and status not in _approvals.STATUSES:
        return jsonify({"ok": False, "error": f"status must be one of {sorted(_approvals.STATUSES)}"}), 400
    # Each card with its facts (services/card_facts, NS-18.4-3): worked out now, never stored.
    return jsonify({"ok": True,
                    "approvals": [_card_facts.with_facts(a) for a in
                                  _approvals.list_approvals(status=status, subject_type=subject_type, kind=kind)]})


@goals_bp.route("/api/liquid/approval-slot", methods=["GET"])
@login_required
def approval_slot_route():
    """Ids of the pending cards for one subject, and nothing else (NS-41.3-1). The shell draws
    each card itself. Errors are fixed codes; the caller's text is never echoed."""
    from agent_friday.services import approval_slot as _slot
    try:
        ids = _slot.pending_ids(request.args.get("subject"), request.args.get("kind"))
    except _slot.BadSlot as bad:
        return jsonify({"ok": False, "error": bad.code}), 400
    return jsonify({"ok": True, "ids": ids})


@goals_bp.route("/api/approvals/<approval_id>", methods=["GET"])
@login_required
def get_approval_route(approval_id):
    appr = _approvals.get_approval(approval_id)
    if not appr:
        return jsonify({"ok": False, "error": "not found"}), 404
    return jsonify({"ok": True, "approval": _card_facts.with_facts(appr)})


#: How long Inspect looks through the action record for the decision that
#: names a card, before it says the card's action is not recorded.
INSPECT_SCAN_S = 1.5


def _action_of_card(approval_id):
    """(action id, timed out): the action id of the newest decision or outcome
    that names this card (action_gate writes the card's id as `approval`), or
    None; and whether the search stopped at INSPECT_SCAN_S before it finished
    (then "no action id" means "not read in time", not "not recorded"). Only
    compared with what the record holds."""
    import time as _time
    from agent_friday.services import action_ledger
    from agent_friday.services import explain as _explain
    deadline = _time.monotonic() + INSPECT_SCAN_S
    timed_out = []

    def names_card(e):
        rec = e.get("rec") if isinstance(e.get("rec"), dict) else {}
        return rec.get("approval") == approval_id or rec.get("approval_id") == approval_id

    def stop():
        if _time.monotonic() > deadline:
            timed_out.append(True)
            return True
        return False

    rows = action_ledger.entries(["decision", "outcome"], newest_first=True, limit=1,
                                 where=names_card, stop=stop)
    for e in rows:
        rec = e.get("rec") if isinstance(e.get("rec"), dict) else {}
        env = rec.get("envelope") if isinstance(rec.get("envelope"), dict) else {}
        aid = _explain.valid_id(rec.get("action_id") or env.get("action_id"))
        if aid:
            return aid, False
    return None, bool(timed_out)


@goals_bp.route("/api/approvals/<approval_id>/inspect", methods=["GET"])
@login_required
def inspect_approval_route(approval_id):
    """Inspect (NS-18.4-3): the card's facts and the "why did Friday do that"
    answer (services/explain, A13) for the action the card is about, read
    only. The action is the one whose decision names this card; else the
    card's task; else the answer says it is not recorded yet. Ids, names and
    fixed words only, as explain gives them. Owner only, like every card read."""
    try:
        appr = _approvals.get_approval(approval_id)
        if not appr:
            return jsonify({"ok": False, "error": "not found"}), 404
        from agent_friday.services import explain as _explain
        facts = _card_facts.safe_card_facts(appr)
        card_id = appr.get("approval_id")
        aid, timed_out = _action_of_card(card_id)
        tid = None if aid else _explain.valid_id((appr.get("payload") or {}).get("task_id"))
        if not (aid or tid):
            if timed_out:
                # the search ran out of time: that is not "nothing is recorded"
                return jsonify({"ok": True, "approval_id": card_id, "card_facts": facts,
                                "linked_by": None, "explain": None, "timed_out": True,
                                "text": "The action record could not be read in time, so Friday "
                                        "cannot say yet what it records for this card. Try "
                                        "Inspect again in a moment."})
            return jsonify({"ok": True, "approval_id": card_id, "card_facts": facts,
                            "linked_by": None, "explain": None, "timed_out": False,
                            "text": "No action record names this card yet: Friday records it "
                                    "when the action is decided or runs."})
        try:
            out = _explain.explain(action_id=aid, task_id=tid)
        except _explain.Busy:
            resp = jsonify({"ok": False, "code": "busy",
                            "error": "Another explanation is being read. Try again in a moment."})
            resp.status_code = 429
            resp.headers["Retry-After"] = "2"
            return resp
        return jsonify({"ok": True, "approval_id": card_id, "card_facts": facts,
                        "linked_by": "action_id" if aid else "task_id",
                        "explain": out, "text": str(out.get("text") or "")})
    except Exception as e:  # noqa: BLE001
        return api_error(e, "This card could not be inspected right now.")


@goals_bp.route("/api/approvals/<approval_id>/decide", methods=["POST"])
@login_required
def decide_approval_route(approval_id):
    data = request.get_json(silent=True) or {}
    decision = (data.get("decision") or "").strip().lower()
    if decision not in ("approve", "deny"):
        return jsonify({"ok": False, "error": "decision must be 'approve' or 'deny'"}), 400
    by = _screen_click.decided_by(request, data.get("decided_by", "owner"), for_ids=[approval_id])
    refused = _press_required(approval_id, decision)
    if refused is not None:
        return refused
    why = _approvals.refusal_for(approval_id, decision, by)
    if why:
        return jsonify({"ok": False, "error": "needs_approve_button", "message": why}), 403
    rec, won = _approvals.decide_with_outcome(approval_id, decision, decided_by=by, note=data.get("note", ""))
    if not rec:
        return jsonify({"ok": False, "error": "not found"}), 404
    if rec.get("unlock_refused"):
        # A risky card the press alone cannot approve: Windows Hello did not verify (or was not set up).
        return jsonify({"ok": False, "error": "needs_device_unlock", "message": rec["unlock_refused"]}), 403
    # `won` is False when the card was already decided (in another tab, by
    # voice, by a text reply) or had expired: this request changed nothing,
    # and the page says so instead of implying its click did.
    return jsonify({"ok": True, "approval": rec, "won": won, "already_decided": not won})


def _snapshot_event(pending):
    """The full pending list, with the ids a page lists without popping open (quiet hours, over the
    hour's budget, Focus Assist: services/interruption_policy). Every card is in `pending` either way."""
    # A card the hold marks (held, or released quietly by the cap) is listed, never popped open by a
    # page that connects or reloads later; the policy's own verdict covers the rest.
    quiet = [p.get("approval_id") for p in pending
             if p.get("held_by_policy") or p.get("hold_capped")]
    try:
        from agent_friday.services import interruption_policy as _ip
        quiet += [p.get("approval_id") for p in pending
                  if p.get("approval_id") not in quiet
                  and _ip.held("approval:%s" % p.get("approval_id"))]
    except Exception:
        pass
    return {"type": "snapshot", "pending": [_card_facts.with_facts(p) for p in pending], "quiet": quiet}


def _with_card_facts(evt):
    """A `pending` frame's card with its facts (services/card_facts), on a copy:
    the same event object is queued to every page."""
    if isinstance(evt, dict) and evt.get("type") == "pending" and isinstance(evt.get("approval"), dict):
        return dict(evt, approval=_card_facts.with_facts(evt["approval"]))
    return evt


#: Seconds between heartbeats on a quiet approvals stream.
BEAT_S = 20


@goals_bp.route("/api/approvals/events", methods=["GET"])
@login_required
def approval_events_route():
    """SSE: every open Friday page's feed of approval cards
    (services/approval_feed.py). The first frame is the full pending list, so
    a page that opens or reconnects later has every waiting card; after that,
    `pending` and `resolved` frames as cards are created and decided, and a
    `beat` frame when nothing has happened for BEAT_S seconds.

    The pages of one address share one stream between them (the browser
    allows about six open connections per address, and a stream per tab would
    use them up): one tab holds it and relays to the others, see
    fridayApprovalFeed in index.html."""
    import json as _json
    import queue as _queue
    from flask import Response, stream_with_context
    from agent_friday.services import approval_feed

    def stream():
        # Subscribe BEFORE reading the list: a card created in between then
        # arrives twice (the page keys cards by id) rather than not at all.
        q = approval_feed.subscribe()
        try:
            pending = _approvals.list_approvals(status="pending")
            yield "data: " + _json.dumps(_snapshot_event(pending), default=str) + "\n\n"
            while True:
                try:
                    evt = q.get(timeout=BEAT_S)
                except _queue.Empty:
                    # A data frame, not an SSE comment: the tab holding the
                    # stream passes it on, and the other tabs of that address
                    # take the stream over when they stop hearing it.
                    yield 'data: {"type": "beat"}\n\n'
                    continue
                if evt.get("type") == "resync":
                    evt = _snapshot_event(_approvals.list_approvals(status="pending"))
                evt = _with_card_facts(evt)
                yield "data: " + _json.dumps(evt, default=str) + "\n\n"
        finally:
            approval_feed.unsubscribe(q)

    return Response(stream_with_context(stream()), mimetype="text/event-stream",
                    headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})


# ── Governance grants: outward powers for work nobody is watching ──────────
# A scheduled or background job may take an outward action (send, post,
# change a calendar, run a non-read command) only with a grant the owner made
# here: named tools, one job's scope, an expiry and a use count. Everything
# else it attempts waits on an approval card. See governance/action_gate.py.

#: The grant record fields the owner may set when making a scoped grant
#: (governance/grant_record.new_fields). Anything else in the body is ignored.
_GRANT_LIMIT_FIELDS = ("principal", "subject_kind", "arg_constraints", "data_scope",
                       "destination_scope", "starts_at", "money_cap", "time_cap_s",
                       "quiet_hours", "remote_allowed")


def _owner_principal() -> bool:
    """The request is the owner's, not the read-only observer credential's
    (core.check_auth sets the principal; a request it did not mark passed
    login_required as the owner's)."""
    from flask import g as _flask_g
    return getattr(_flask_g, "friday_principal", "user") == "user"


@goals_bp.route("/api/governance/grants", methods=["GET"])
@login_required
def list_governance_grants():
    """The scoped grants (as before) and, for the owner on Friday's own page
    only, every grant of every kind as one record (governance/grant_record):
    who it is for, what it may do, where, how often, until when, and what it
    does in quiet hours and from a remote channel. Read-only.

    The records name recipients, paths and apps, so they are sent only to a
    request carrying the page's own X-Friday-Token (as /api/governance/send-grants
    demands). Without it the answer is the scoped list alone, as before."""
    from agent_friday.governance import action_gate
    if not _owner_principal():
        return jsonify({"error": "Grants are shown to the owner only."}), 403
    import agent_friday.core as _core
    if not _core._api_token_valid(request.headers.get("X-Friday-Token")):
        return jsonify({"grants": action_gate.list_grants()})
    from agent_friday.governance import grant_record
    try:
        view = grant_record.all_records()
    except Exception:  # noqa: BLE001 - the list below still answers
        view = {"records": [], "unreadable": ["all"]}
    return jsonify({"grants": action_gate.list_grants(), "records": view["records"],
                    "unreadable": view["unreadable"]})


@goals_bp.route("/api/governance/grants", methods=["POST"])
@login_required
def create_governance_grant():
    from agent_friday.governance import action_gate
    refused = _press_required(None, "approve")      # a standing yes for outward work is an approval
    if refused is not None:
        return refused
    body = request.get_json(silent=True) or {}
    try:
        g = action_gate.create_grant(
            tools=list(body.get("tools") or []), scope=str(body.get("scope") or ""),
            expires_in_seconds=float(body.get("expires_in_seconds") or 0),
            max_uses=int(body.get("max_uses", 1)), created_by="owner",
            note=str(body.get("note") or ""),
            limits={k: body[k] for k in _GRANT_LIMIT_FIELDS if k in body})
    except (TypeError, ValueError) as e:
        return api_error(e, "Couldn't create the grant", 400, shape="bare")
    return jsonify({"grant": g}), 201


@goals_bp.route("/api/governance/receipts", methods=["GET"])
@login_required
def governance_receipts():
    """What Friday did: every checkpoint decision in a window, each with its
    signature checked, plus the background tasks that finished in it.
    Read-only. `since` / `until` are epoch seconds; `since` defaults to 24
    hours ago. `date=YYYY-MM-DD` with `tz_offset_min` (the browser's
    getTimezoneOffset) selects that local day instead."""
    import calendar as _cal
    import time as _t
    from datetime import datetime as _dt
    from agent_friday.services import morning_receipt
    now = _t.time()
    try:
        day = (request.args.get("date") or "").strip()
        if day:
            # Local midnight in UTC = UTC midnight of that date plus the
            # browser's offset (getTimezoneOffset is UTC minus local).
            off = int(request.args.get("tz_offset_min") or 0)
            start = _cal.timegm(_dt.strptime(day, "%Y-%m-%d").timetuple()) + off * 60
            since, until = float(start), float(start + 86400)
        else:
            since = float(request.args.get("since") or (now - 86400))
            until = float(request.args["until"]) if request.args.get("until") else now
    except (TypeError, ValueError):
        return jsonify({"error": "since/until must be epoch seconds; date must be YYYY-MM-DD"}), 400
    if until < since:
        return jsonify({"error": "until is before since"}), 400
    return jsonify(morning_receipt.build(since, until))


@goals_bp.route("/api/governance/grants/<grant_id>", methods=["DELETE"])
@login_required
def revoke_governance_grant(grant_id):
    from agent_friday.governance import action_gate
    return jsonify({"revoked": action_gate.revoke_grant(grant_id)})


# ── Pre-approved sends: the owner's standing yes for named recipients ───────
# governance/send_grants.py. Made, listed and revoked only here, by the owner;
# no tool can. A skill's declared `permissions` are shown so the owner can
# approve what it needs in one press; the declaration itself grants nothing.
# Every one of these routes also demands the page's own X-Friday-Token, even
# from loopback (as routes/owner_security.py and routes/library.py do): a page
# in another origin, or any local process without the page, cannot read,
# make or revoke a pre-approval through the owner's browser session.


def _page_token_required(f):
    from functools import wraps

    @wraps(f)
    def wrapped(*args, **kwargs):
        import agent_friday.core as _core
        if not _core._api_token_valid(request.headers.get("X-Friday-Token")):
            return jsonify({"error": "Pre-approved sends answer only Friday's own page "
                                     "(the request did not carry its token). Nothing was read or changed."}), 403
        return f(*args, **kwargs)
    return wrapped


@goals_bp.route("/api/governance/send-grants", methods=["GET"])
@login_required
@_page_token_required
def list_send_grants():
    from agent_friday.governance import send_grants
    from agent_friday import skill_registry
    live = send_grants.list_grants()
    skills = []
    try:
        for sk in skill_registry.load_skills():
            needs = skill_registry.send_permissions(sk)
            refused = skill_registry.refused_send_permissions(sk)
            browse = skill_registry.browse_domains(sk)
            if needs or refused or browse:
                mine_all = [g for g in live if g.get("scope") == "skill" and g.get("skill") == sk.name
                            and g.get("in_force")]
                # A browse approval (the sites the skill reads) is not a send approval.
                mine = [g for g in mine_all if not g.get("browse_domains")]
                seen = [g for g in mine_all if g.get("browse_domains")]
                skills.append({"name": sk.name, "description": sk.description, "needs": needs,
                               # The web domains it declares it reads, approved once as a list (item 6).
                               "browse": browse,
                               "browse_granted": [g["grant_id"] for g in seen if not g.get("changed")],
                               "browse_changed": [g["grant_id"] for g in seen if g.get("changed")],
                               # Declared but never pre-approvable, with the reason.
                               "refused": refused,
                               # Approved for the skill as it is now.
                               "granted": [g["grant_id"] for g in mine if not g.get("changed")],
                               # Approved, but the skill was edited since: it no
                               # longer covers anything until approved again.
                               "changed": [g["grant_id"] for g in mine if g.get("changed")]})
    except Exception:
        skills = []
    return jsonify(public_result({"grants": live, "log": send_grants.log(30), "skills": skills,
                                  "actions": send_grants.SEND_ACTIONS, "options": send_grants.options()},
                                 "Couldn't list the pre-approved sends"))


@goals_bp.route("/api/governance/send-grants", methods=["POST"])
@login_required
@_page_token_required
def create_send_grant():
    from agent_friday.governance import send_grants
    refused = _press_required(None, "approve")      # a pre-approved send is an approval made in advance
    if refused is not None:
        return refused
    body = request.get_json(silent=True) or {}
    # the grant record's further limits (governance/grant_record), when given
    limits = body.get("limits") if isinstance(body.get("limits"), dict) else None
    try:
        if body.get("scope") == "skill" and body.get("browse_domains") is not None:
            # The sites a skill declares it reads: exactly the list the page showed (a changed list is refused
            # with the new one). Reading only, never a send.
            g = send_grants.create_browse_grant(str(body.get("skill") or ""), body.get("browse_domains"),
                                                created_by="owner")
        elif body.get("scope") == "skill":
            # Approving a skill's needs approves exactly the list the owner
            # saw: the page sends it, and it must equal what the skill
            # declares now. A skill rewritten since the page loaded is refused
            # with its new list, never approved unseen.
            g = send_grants.create_for_skill(str(body.get("skill") or ""),
                                             body.get("recipients"), created_by="owner",
                                             limits=limits)
        else:
            g = send_grants.create(
                scope=str(body.get("scope") or "recipients"), recipients=body.get("recipients"),
                actions=body.get("actions") or ("send_email",),
                schedule_id=str(body.get("schedule_id") or ""),
                created_by="owner", note=str(body.get("note") or "made in Settings"),
                limits=limits)
    except send_grants.SkillChanged as e:
        return jsonify({"error": e.user_message, "needs": e.needs}), 409
    except (TypeError, ValueError) as e:
        return api_error(e, "Couldn't create the pre-approval", 400, shape="bare")
    return jsonify({"grant": g}), 201


@goals_bp.route("/api/governance/send-grants/<grant_id>/reapprove", methods=["POST"])
@login_required
@_page_token_required
def reapprove_send_grant(grant_id):
    """One press: a job or skill grant whose job or skill changed after it was
    made is approved again for the job or skill as it is now. For a skill the
    page sends the list it shows, as for a first approval."""
    from agent_friday.governance import send_grants
    refused = _press_required(None, "approve")
    if refused is not None:
        return refused
    body = request.get_json(silent=True) or {}
    try:
        g = send_grants.reapprove(grant_id, body.get("recipients"), by="owner")
    except send_grants.SkillChanged as e:
        return jsonify({"error": e.user_message, "needs": e.needs}), 409
    except (TypeError, ValueError) as e:
        return api_error(e, "Couldn't re-approve", 400, shape="bare")
    return jsonify({"grant": g}), 201


@goals_bp.route("/api/governance/send-grants/options", methods=["POST"])
@login_required
@_page_token_required
def set_send_grant_options():
    """The owner's switch: may a request made by voice use a pre-approval?
    Kept signed beside the grants, not in settings.json, so no tool that
    writes settings can turn it on."""
    from agent_friday.governance import send_grants
    body = request.get_json(silent=True) or {}
    if "voice_may_use" not in body:
        return jsonify({"error": "say voice_may_use: true or false"}), 400
    if bool(body["voice_may_use"]):
        # Letting voice spend pre-approvals widens who may send; turning it off is open to the page.
        refused = _press_required(None, "approve")
        if refused is not None:
            return refused
    return jsonify({"options": send_grants.set_voice_may_use(bool(body["voice_may_use"]), by="owner")})


@goals_bp.route("/api/governance/send-grants/<grant_id>", methods=["DELETE"])
@login_required
@_page_token_required
def revoke_send_grant(grant_id):
    from agent_friday.governance import send_grants
    return jsonify({"revoked": send_grants.revoke(grant_id, by="owner")})


@goals_bp.route("/api/governance/outward-tools", methods=["GET"])
@login_required
def list_outward_tools():
    """The actions a grant can cover: every registered tool the governance
    checkpoint classifies as outward, in its own words. Read from the live
    registry and the checkpoint's classifier, so the Grants screen offers
    exactly what the gate would otherwise hold."""
    from agent_friday.governance import action_gate
    from agent_friday.services import agent as _agent
    from agent_friday.services import decisions as _dec
    from agent_friday.services import desktop_grants as _dg
    out = []
    for name in sorted(_agent.CLAUDE_TOOL_HANDLERS):
        if _dg.is_desktop_tool(name):
            # Desktop control is granted per app (Computer Control), not per
            # job, and classifying it here would probe the live desktop.
            continue
        probe = {"publish_at": "x"} if name == "content_create_post" else \
                {"command": "Remove-Item x"} if name == "run_command" else {}
        try:
            # A listing, not an action: logged as a probe, apart from the real
            # traffic a promotion of the gate is judged on.
            with _dec.purpose("probe:grants_screen"):
                klass, why = action_gate.classify(name, probe)
        except Exception:
            klass, why = action_gate.OUTWARD, "unclassified"
        if klass == action_gate.OUTWARD and name not in action_gate.SELF_GATED:
            # The gate's explanation is meant for the owner; only its message
            # travels (docs/security/codeql-residual.md).
            out.append({"name": name, "why": message_only(why),
                        "label": _GRANT_LABELS.get(name)
                        or _connector_label(name),
                        # one use within a day only (action_gate.NARROW_GRANT_ONLY)
                        "one_at_a_time": action_gate.narrow_grant_only(name)})
    return jsonify({"tools": out})


#: Plain words for the Grants screen. A tool missing here still appears, under
#: a label built from its name, so a new outward tool is never hidden.
_GRANT_LABELS = {
    "create_calendar_event": "Create calendar events and send invites",
    "update_calendar_event": "Change calendar events",
    "delete_calendar_event": "Delete calendar events",
    "annotate_calendar_events": "Add notes to calendar events",
    "content_create_post": "Schedule a new social post",
    "content_schedule_post": "Schedule an existing social post",
    "delete_task": "Delete tasks",
    "complete_task": "Complete Google Tasks",
    "create_task": "Create Google Tasks",
    "update_task": "Change Google Tasks",
    "install_package": "Install software",
    "run_command": "Run commands that change things",
    "run_sandboxed": "Run Python code in the sandbox",
    "spawn_interactive_session": "Start a terminal session",
    "send_to_session": "Type into an open terminal session",
}


def _connector_label(name):
    words = name[4:].split("_") if name.startswith("mcp_") else name.split("_")
    if name.startswith("mcp_") and len(words) > 1:
        return "%s: %s" % (words[0].capitalize(), " ".join(words[1:]))
    return " ".join(words).capitalize()
