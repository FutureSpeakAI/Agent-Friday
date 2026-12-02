"""Complete your sovereignty setup (NS-37.9-2): the newer first-run steps for an install that predates them.

  GET  /api/sovereignty-setup   {status, applies, steps, waiting}: each step's real state, read now
  POST /api/sovereignty-setup   {step, mark: done | skipped | clear}: the owner's press on Friday's own page on this
                                PC only. "done" only for the review steps (connectors, autonomy); the recovery key
                                cannot be marked.

services/sovereignty_setup.py says what each step reads. Nothing here sends anything anywhere.
"""
from __future__ import annotations

from flask import Blueprint, jsonify, request

from agent_friday.core import login_required
from agent_friday.services import sovereignty_setup as ss

sovereignty_setup_bp = Blueprint("sovereignty_setup", __name__)

# The refusal code Friday's pages answer by fetching this launch's desk key and pressing once more
# (services/desk_press), the same as routes/doctor.py.
_DESK_PROOF = "desk_proof_required"


def _press_here():
    from agent_friday.core import _is_local_request
    from agent_friday.services import screen_click
    return _is_local_request() and screen_click.screen_session(request)


@sovereignty_setup_bp.route("/api/sovereignty-setup", methods=["GET"])
@login_required
def sovereignty_setup_view():
    return jsonify(dict(ss.view(), status="ok"))


@sovereignty_setup_bp.route("/api/sovereignty-setup", methods=["POST"])
@login_required
def sovereignty_setup_mark():
    if not _press_here():
        return jsonify({"status": "error", "code": _DESK_PROOF,
                        "error": "Mark setup steps on Friday's own page, on this PC."}), 403
    data = request.get_json(silent=True) or {}
    try:
        m = ss.mark(str(data.get("step") or ""), str(data.get("mark") or ""), by="owner:ui")
    except ss.MarkError as e:
        return jsonify({"status": "error", "error": str(e)}), 409
    return jsonify(dict(ss.view(), status="ok", marked=m))
