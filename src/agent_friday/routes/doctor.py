"""Doctor and safe mode (services/doctor.py, services/safe_mode.py).

  GET  /doctor                        the Doctor page (plain, local)
  POST /api/doctor/report             run the checks now; the report is kept
                                      under <home>/doctor/reports/
  GET  /api/doctor/reliability        connector change success and crash-free
                                      runs, measured on this PC (this PC only)
  GET  /api/doctor/reports            the newest saved reports (id, time, counts)
  GET  /api/doctor/reports/<id>.<json|txt>
                                      a saved report as a file to save and
                                      attach by hand (A3: never sent by Friday)
  POST /api/doctor/support            make the support bundle (a zip in
                                      Documents, Friday Support; a press here)
  GET  /api/doctor/safety-metrics    the safety metrics held at zero (this PC only)
  GET  /api/doctor/local-model        the local model's state and the repairs offered
  POST /api/doctor/local-model/repair a repair: restart, verify or runtime (a press here)
  GET  /api/doctor/known-issues       this release's known issues (KNOWN_ISSUES.md)
  GET  /api/doctor/stores             every store Friday keeps: version, size,
                                      location (read-only, this PC only)
  GET  /api/doctor/diagnostic         is this a diagnostic start, is the next one,
                                      and the newest diagnostic report (this PC only)
  POST /api/doctor/diagnostic         {"next_start": true|false}: make the next
                                      start a diagnostic start (one start only).
                                      A press on Friday's own page only.
  GET  /api/doctor/after-upgrade      what an upgrade or restore could not sort
                                      out, and the index rebuilds waiting or done
  POST /api/doctor/after-upgrade/<id>/sorted
                                      the owner marks one item sorted (a press)
  POST /api/doctor/rebuild            {"index": name}: rebuild one derived index
                                      now (a press; runs in the background)
  GET  /api/safe-mode                 is this run in safe mode, and the next?
  POST /api/safe-mode                 {"next_start": true|false}: start in safe
                                      mode next time, or leave it. A press on
                                      Friday's own page only.

Nothing here sends anything anywhere. Not on the observer's read-only list.
"""
from __future__ import annotations

from pathlib import Path

from flask import Blueprint, jsonify, request, send_file

from agent_friday.core import login_required
from agent_friday.routes._errors import api_error
from agent_friday.services import doctor, safe_mode

doctor_bp = Blueprint("doctor", __name__)

# The refusal code Friday's pages answer by fetching this launch's desk key and
# pressing once more (services/desk_press).
_DESK_PROOF = "desk_proof_required"

_PAGE = Path(__file__).resolve().parents[3] / "static" / "doctor.html"


def _page_path() -> Path:
    # the same folder /static/ is served from (core_routes.serve_static_asset)
    import os
    for p in (Path(os.path.abspath("static")) / "doctor.html", _PAGE):
        if p.is_file():
            return p
    return _PAGE


@doctor_bp.route("/doctor", methods=["GET"])
@login_required
def doctor_page():
    from flask import Response

    from agent_friday import core
    if not core._is_local_request():
        return "The Doctor opens on this PC only.", 403
    try:
        html = _page_path().read_text(encoding="utf-8")
    except OSError:
        return "Doctor page not found", 404
    # the session token, injected the way serve_ui does it (state changes
    # from this page carry it; the safe-mode switch also needs the page click)
    tok = ('<script>window.__FRIDAY_API_TOKEN="%s";</script>'  # pragma: allowlist secret
           % core._current_api_token())
    html = html.replace("<head>", "<head>\n" + tok, 1)
    resp = Response(html, content_type="text/html")
    resp.headers["Cache-Control"] = "no-store"
    return resp


@doctor_bp.route("/api/doctor/report", methods=["POST"])
@login_required
def doctor_report():
    from agent_friday.core import _is_local_request
    if not _is_local_request():
        return jsonify({"status": "error", "error": "The Doctor runs on this PC only."}), 403
    try:
        rep = doctor.save()
        return jsonify({"status": "ok", "report": rep, "text": doctor.render_text(rep)})
    except Exception as e:  # noqa: BLE001
        return api_error(e, "The Doctor report could not be made.")


@doctor_bp.route("/api/doctor/reliability", methods=["GET"])
@login_required
def doctor_reliability():
    """Connector change success rates and crash-free runs, measured on this
    PC (services/reliability_metrics). Counts only; this PC only."""
    from agent_friday.core import _is_local_request
    if not _is_local_request():
        return jsonify({"status": "error", "error": "On this PC only."}), 403
    try:
        from agent_friday.services import reliability_metrics
        resp = jsonify({"status": "ok", **reliability_metrics.metrics()})
        resp.headers["Cache-Control"] = "no-store"
        return resp
    except Exception as e:  # noqa: BLE001
        return api_error(e, "Reliability could not be measured.")


@doctor_bp.route("/api/doctor/reports", methods=["GET"])
@login_required
def doctor_reports():
    from agent_friday.core import _is_local_request
    if not _is_local_request():
        return jsonify({"status": "error", "error": "The Doctor runs on this PC only."}), 403
    try:
        return jsonify({"status": "ok", "reports": doctor.history()})
    except Exception as e:  # noqa: BLE001
        return api_error(e, "The saved Doctor reports could not be listed.")


@doctor_bp.route("/api/doctor/reports/<rid>.<kind>", methods=["GET"])
@login_required
def doctor_report_file(rid, kind):
    from agent_friday.core import _is_local_request
    if not _is_local_request():
        return jsonify({"status": "error", "error": "The Doctor runs on this PC only."}), 403
    p = doctor.saved(rid, kind)
    if p is None:
        return jsonify({"status": "error", "error": "No such report."}), 404
    resp = send_file(str(p), mimetype="application/json" if kind == "json" else "text/plain",
                     as_attachment=True, download_name=p.name)
    resp.headers["Cache-Control"] = "no-store"
    return resp


@doctor_bp.route("/api/doctor/safety-metrics", methods=["GET"])
@login_required
def doctor_safety_metrics():
    """The safety and privacy metrics held at zero (services/safety_metrics,
    §35.7-1). Read-only; this PC only; never sent."""
    from agent_friday.core import _is_local_request
    if not _is_local_request():
        return jsonify({"status": "error", "error": "The Doctor runs on this PC only."}), 403
    from agent_friday.services import safety_metrics
    checks = [doctor._check(cid, dom, fn) for cid, dom, fn in doctor.CHECKS
              if cid in safety_metrics.SELF_TEST_CHECKS]
    resp = jsonify({"status": "ok", **safety_metrics.metrics(checks)})
    resp.headers["Cache-Control"] = "no-store"
    return resp


@doctor_bp.route("/api/doctor/local-model", methods=["GET"])
@login_required
def doctor_local_model():
    """The local model's state and the repairs offered (services/local_repair).
    This PC only."""
    from agent_friday.core import _is_local_request
    if not _is_local_request():
        return jsonify({"status": "error", "error": "The Doctor runs on this PC only."}), 403
    from agent_friday.services import local_repair
    resp = jsonify({"status": "ok", **local_repair.state()})
    resp.headers["Cache-Control"] = "no-store"
    return resp


@doctor_bp.route("/api/doctor/local-model/repair", methods=["POST"])
@login_required
def doctor_local_model_repair():
    """Start one repair: {"repair": "restart"|"verify"|"runtime"}. A press on
    Friday's own page, on this PC; one at a time."""
    if not _press_here():
        return jsonify({"status": "error", "code": "press_required",
                        "error": "Repair on Friday's own page, on this PC."}), 403
    from agent_friday.services import local_repair
    what = (request.get_json(silent=True) or {}).get("repair")
    try:
        job = local_repair.start(str(what or ""), by="owner:ui")
        return jsonify({"status": "ok", "job": job}), 202
    except local_repair.RepairError as e:
        busy = "running already" in e.user_message
        return jsonify({"status": "error", "code": "busy" if busy else "not_offered",
                        "error": e.user_message}), 409 if busy else 400


@doctor_bp.route("/api/doctor/known-issues", methods=["GET"])
@login_required
def doctor_known_issues():
    """The known issues of this release (KNOWN_ISSUES.md, §36.0-7). Public
    text; read-only."""
    from agent_friday.core import _is_local_request
    from agent_friday.services import known_issues
    # which ones apply describes this machine: only for a request from it
    resp = jsonify({"status": "ok", **known_issues.load(mark=_is_local_request())})
    resp.headers["Cache-Control"] = "no-store"
    return resp


@doctor_bp.route("/api/doctor/stores", methods=["GET"])
@login_required
def doctor_stores():
    """Every store Friday keeps: version, size, location (§37.3-1). Read-only;
    on this PC only, like the page that shows it."""
    from agent_friday.core import _is_local_request
    if not _is_local_request():
        return jsonify({"status": "error", "error": "The Doctor runs on this PC only."}), 403
    try:
        from agent_friday.services import store_inventory
        inv = store_inventory.public(store_inventory.cached(doctor._home()))
        try:                             # what each store declares (services/store_policy, §11.7-3)
            from agent_friday.services import store_policy
            pol = store_policy.all_policies()
            inv["policies"] = {r["store"]: pol[r["store"]] for r in inv.get("stores") or [] if r["store"] in pol}
        except Exception:  # noqa: BLE001 - the list never fails for its declarations
            inv["policies"] = {}
        resp = jsonify({"status": "ok", **inv})
        resp.headers["Cache-Control"] = "no-store"
        return resp
    except Exception as e:  # noqa: BLE001
        return api_error(e, "The list of stores could not be made.")


@doctor_bp.route("/api/doctor/diagnostic", methods=["GET"])
@login_required
def doctor_diagnostic():
    """A diagnostic start's report (§33.5-6). Read-only; this PC only."""
    from agent_friday.core import _is_local_request
    if not _is_local_request():
        return jsonify({"status": "error", "error": "The Doctor runs on this PC only."}), 403
    try:
        from agent_friday.services import diagnostic_start
        rep = diagnostic_start.latest()
        resp = jsonify({"status": "ok", "active": diagnostic_start.active(),
                        "next_start": diagnostic_start.next_marker().exists(), "report": rep,
                        "this_run": bool(rep) and rep.get("id") == diagnostic_start.this_run_id(),
                        "text": diagnostic_start.render_text(rep) if rep else None})
        resp.headers["Cache-Control"] = "no-store"
        return resp
    except Exception as e:  # noqa: BLE001
        return api_error(e, "The diagnostic report could not be read.")


@doctor_bp.route("/api/doctor/diagnostic", methods=["POST"])
@login_required
def doctor_diagnostic_next():
    if not _press_here():
        return jsonify({"status": "error", "code": "press_required",
                        "error": "Choose this on Friday's own page, on this PC."}), 403
    body = request.get_json(silent=True) or {}
    if not isinstance(body.get("next_start"), bool):
        return jsonify({"status": "error", "error": "next_start must be true or false."}), 400
    try:
        from agent_friday.services import diagnostic_start
        on = diagnostic_start.set_next_start(body["next_start"])
        try:
            from agent_friday.services import action_ledger
            action_ledger.try_append("decision", {
                "tool": "diagnostic_start:next_start", "class": "owner", "decision": "allow",
                "surface": "doctor", "reason": "on" if on else "off"})
        except Exception:
            pass
        return jsonify({"status": "ok", "next_start": on})
    except Exception as e:  # noqa: BLE001
        return api_error(e, "The next start could not be set to a diagnostic start.")


@doctor_bp.route("/api/doctor/after-upgrade", methods=["GET"])
@login_required
def doctor_after_upgrade():
    """§37.3-9, §37.3-10. Read-only; this PC only."""
    from agent_friday.core import _is_local_request
    if not _is_local_request():
        return jsonify({"status": "error", "error": "The Doctor runs on this PC only."}), 403
    try:
        from agent_friday.services import derived_rebuild, upgrade_review
        resp = jsonify({"status": "ok", "items": upgrade_review.listing(),
                        "rebuild": derived_rebuild.state()})
        resp.headers["Cache-Control"] = "no-store"
        return resp
    except Exception as e:  # noqa: BLE001
        return api_error(e, "The list could not be read.")


@doctor_bp.route("/api/doctor/after-upgrade/<iid>/sorted", methods=["POST"])
@login_required
def doctor_after_upgrade_sorted(iid):
    if not _press_here():
        return jsonify({"status": "error", "code": "press_required",
                        "error": "Choose this on Friday's own page, on this PC."}), 403
    from agent_friday.services import upgrade_review
    it = upgrade_review.resolve(str(iid)[:40])
    if it is None:
        return jsonify({"status": "error", "error": "No such open item."}), 404
    try:
        from agent_friday.services import action_ledger
        action_ledger.try_append("decision", {
            "tool": "upgrade_review:sorted", "class": "owner", "decision": "allow",
            "surface": "doctor", "reason": it["code"]})
    except Exception:
        pass
    return jsonify({"status": "ok", "item": it})


@doctor_bp.route("/api/doctor/rebuild", methods=["POST"])
@login_required
def doctor_rebuild():
    if not _press_here():
        return jsonify({"status": "error", "code": "press_required",
                        "error": "Choose this on Friday's own page, on this PC."}), 403
    from agent_friday.services import derived_rebuild
    body = request.get_json(silent=True) or {}
    ix = body.get("index")
    if not isinstance(ix, str) or ix not in derived_rebuild.INDEXES:
        return jsonify({"status": "error", "error": "Unknown index."}), 400
    if safe_mode.active():
        return jsonify({"status": "error", "code": "safe_mode",
                        "error": "Rebuilds wait for a normal start; leave safe mode first."}), 409
    if derived_rebuild.busy():
        return jsonify({"status": "busy", "error": "A rebuild is running; try again when it is done."}), 409
    derived_rebuild.request([ix], "asked on the Doctor page")
    try:
        from agent_friday.services import action_ledger
        action_ledger.try_append("decision", {
            "tool": "derived_rebuild:" + ix, "class": "owner", "decision": "allow",
            "surface": "doctor", "reason": "rebuild now"})
    except Exception:
        pass
    _threading.Thread(target=derived_rebuild.run_pending, kwargs={"only": ix},
                      name="derived-rebuild-now", daemon=True).start()
    return jsonify({"status": "ok", "started": ix})


@doctor_bp.route("/api/safe-mode", methods=["GET"])
@login_required
def safe_mode_state():
    return jsonify({"status": "ok", **safe_mode.plan()})


@doctor_bp.route("/api/safe-mode", methods=["POST"])
@login_required
def safe_mode_set():
    from agent_friday.core import _is_local_request
    from agent_friday.services import screen_click
    # this PC only: safe mode is never switched from a page reached through a
    # tunnel or the LAN
    if not (_is_local_request() and screen_click.screen_session(request)):
        return jsonify({"status": "error", "code": _DESK_PROOF,
                        "error": "Choose this on Friday's own page, on this PC."}), 403
    body = request.get_json(silent=True) or {}
    if not isinstance(body.get("next_start"), bool):
        return jsonify({"status": "error", "error": "next_start must be true or false."}), 400
    try:
        after_upgrade = safe_mode.marker_reason() == safe_mode.MIGRATION_FAILED
        plan = safe_mode.set_next_start(body["next_start"])
        if after_upgrade and not body["next_start"]:
            try:                         # the owner has seen it and left safe mode: sorted
                from agent_friday.services import upgrade_review
                for it in upgrade_review.listing():
                    if it["code"] in ("migration_failed", "migration_cut_off", "migration_link"):
                        upgrade_review.resolve(it["id"])
            except Exception:  # noqa: BLE001
                pass
        try:
            from agent_friday.services import action_ledger, policy_version
            # a receipt names its action (BD-11a): the ledger refuses one without
            action_ledger.try_append("decision", {
                "action_id": policy_version.new_action_id(),
                "policy_version": policy_version.current_id(),
                "tool": "safe_mode:next_start", "class": "owner", "decision": "allow",
                "surface": "doctor", "reason": ("on" if body["next_start"] else "off")
                + (" (after a failed upgrade)" if after_upgrade else "")})
        except Exception:
            pass
        return jsonify({"status": "ok", **plan,
                        "restart_needed": plan["next_start_safe"] != plan["active"]})
    except Exception as e:  # noqa: BLE001
        return api_error(e, "Safe mode could not be set for the next start.")


# ── Backup and restore (services/friday_bundle.py) ──────────────────────────

import threading as _threading

_BUNDLE_JOB: dict = {"state": "idle"}
_BUNDLE_LOCK = _threading.Lock()


def _press_here():
    from agent_friday.core import _is_local_request
    from agent_friday.services import screen_click
    return _is_local_request() and screen_click.screen_session(request)


@doctor_bp.route("/api/doctor/repair/search-index", methods=["POST"])
@login_required
def repair_search_index():
    """Rebuild the conversation search index from the transcripts (NS-32.6-1, 32.5 'Doctor offers
    index repair'). The owner's press on this PC; the transcripts are only read."""
    if not _press_here():
        return jsonify({"status": "error", "code": _DESK_PROOF,
                        "error": "Rebuild the search index on Friday's own page, on this PC."}), 403
    from agent_friday.services import conversation_fts
    if conversation_fts.repair_running():
        return jsonify({"status": "error", "error": "The search index is already being rebuilt."}), 409

    def _run():
        try:
            conversation_fts.repair("owner:doctor")
        except Exception as e:  # noqa: BLE001
            print(f"[doctor] search index rebuild failed: {type(e).__name__}")
    _threading.Thread(target=_run, name="doctor-search-index-repair", daemon=True).start()
    return jsonify({"status": "ok", "started": True,
                    "message": "Rebuilding the search index from your conversations. They are not changed."}), 202


@doctor_bp.route("/api/doctor/repair/knowledge-graph", methods=["POST"])
@login_required
def repair_knowledge_graph():
    """Keep the graph's damaged files aside and rebuild its wiki layer from the wiki pages
    (BD-16; 32.5). Runs no model. The owner's press on this PC."""
    if not _press_here():
        return jsonify({"status": "error", "code": _DESK_PROOF,
                        "error": "Rebuild the knowledge graph on Friday's own page, on this PC."}), 403
    from agent_friday.services import memory_store_repair as m
    if not m.begin_kg_repair():
        return jsonify({"status": "error", "error": "The knowledge graph is already being rebuilt."}), 409

    def _run():
        try:
            m.repair_kg("owner:doctor", begun=True)
        except Exception as e:  # noqa: BLE001
            print(f"[doctor] knowledge graph rebuild failed: {type(e).__name__}")
    _threading.Thread(target=_run, name="doctor-knowledge-graph-repair", daemon=True).start()
    return jsonify({"status": "ok", "started": True,
                    "message": "Rebuilding the knowledge graph's page layer from your wiki. Damaged "
                               "files are kept, not deleted; facts a model found that were in them "
                               "are in the kept copy, and re-finding them (which runs a model) is "
                               "on the knowledge graph page."}), 202


@doctor_bp.route("/api/doctor/repair/vector-memory", methods=["POST"])
@login_required
def repair_vector_memory():
    """Rebuild the conversation memory from the transcripts beside the one in use, then switch
    (BD-16 C2b; 32.5). Corrections are kept. The owner's press on this PC."""
    if not _press_here():
        return jsonify({"status": "error", "code": _DESK_PROOF,
                        "error": "Rebuild the conversation memory on Friday's own page, on this PC."}), 403
    from agent_friday.services import memory_store_repair as m
    if m.vector_rebuild_running():
        return jsonify({"status": "error", "error": "The conversation memory is already being rebuilt."}), 409
    h = m.vector_health()
    if h.get("state") not in ("damaged", "unreadable"):
        return jsonify({"status": "error", "code": "not_damaged",
                        "error": "The conversation memory is not damaged; there is nothing to rebuild."}), 409
    accept = bool((request.get_json(silent=True) or {}).get("confirm_loss"))
    if not accept and (h.get("why") not in ("quick_check", "unreadable")
                       or m.LAST_VECTOR_REBUILD.get("needs_confirm")):
        # The store does not open (or a rebuild found it unreadable): the transcripts are all there is.
        return jsonify({"status": "error", "code": "confirm_loss",
                        "error": "The conversation memory can't be read, so rebuilding it from your "
                                 "conversations keeps only the most recent turns of each; older recall "
                                 "is lost. Rebuild anyway?"}), 409
    if not m.begin_vector_rebuild():
        return jsonify({"status": "error", "error": "The conversation memory is already being rebuilt."}), 409

    def _run():
        try:
            m.rebuild_vector("owner:doctor", begun=True, accept_loss=accept)
        except Exception as e:  # noqa: BLE001
            print(f"[doctor] conversation memory rebuild failed: {type(e).__name__}")
    _threading.Thread(target=_run, name="doctor-vector-memory-repair", daemon=True).start()
    return jsonify({"status": "ok", "started": True,
                    "message": "Rebuilding the conversation memory from your conversations, beside "
                               "the one in use. Your corrections are kept; your conversations are "
                               "not changed."}), 202


@doctor_bp.route("/api/restore/state", methods=["GET"])
@login_required
def restore_state():
    from agent_friday.services import friday_bundle
    why = friday_bundle.restore_hold()
    left = []
    if why:
        try:
            from agent_friday.services import restore_reestablish
            left = restore_reestablish.blockers()
        except Exception as e:  # noqa: BLE001
            left = [{"code": "check_failed", "what": "restore",
                     "said": "Friday could not check what is still needed (%s)." % type(e).__name__}]
    return jsonify({"status": "ok", "held": bool(why), "why": why, "blockers": left})


@doctor_bp.route("/api/restore/resume", methods=["POST"])
@login_required
def restore_resume():
    if not _press_here():
        return jsonify({"status": "error", "code": _DESK_PROOF,
                        "error": "Resume on Friday's own page, on this PC."}), 403
    from agent_friday.services import friday_bundle
    try:
        done = friday_bundle.resume_after_restore("owner:ui")
        return jsonify({"status": "ok", "resumed": done})
    except friday_bundle.NotReestablished:
        # Friday's own words only: a fixed sentence, then what blocks it as a
        # list read again from the checks (never text taken from the exception).
        from agent_friday.services import restore_reestablish
        try:
            left = restore_reestablish.blockers()
        except Exception:  # noqa: BLE001 - the page's Check again shows the list
            left = []
        return jsonify({"status": "error", "code": "not_reestablished",
                        "error": "Friday couldn't resume yet; here's what's blocking it.",
                        "blockers": [{k: str(b.get(k) or "") for k in ("code", "what", "said")}
                                     for b in left if isinstance(b, dict)]}), 409
    except Exception as e:  # noqa: BLE001
        return api_error(e, "Outward actions could not be resumed.")


@doctor_bp.route("/api/bundle/create", methods=["POST"])
@login_required
def bundle_create():
    """Make a Friday Bundle in Documents/Friday Bundles, then verify it. Runs in
    the background; GET /api/bundle/status follows it. The passphrase is used
    in memory and never stored."""
    if not _press_here():
        return jsonify({"status": "error", "code": _DESK_PROOF,
                        "error": "Make a bundle from Friday's own page, on this PC."}), 403
    from agent_friday.services import friday_bundle as fb
    body = request.get_json(silent=True) or {}
    pw = body.get("passphrase") or ""
    if not isinstance(pw, str) or len(pw) < fb.MIN_PASSPHRASE:
        return jsonify({"status": "error", "error": "The passphrase must be at least %d characters."
                        % fb.MIN_PASSPHRASE}), 400
    from agent_friday.services import passphrase_strength
    weak = passphrase_strength.refusal(pw)
    if weak:
        return jsonify({"status": "error", "code": "weak_passphrase", "error": weak}), 400
    cats = body.get("categories") or list(fb.CATEGORIES)
    if not isinstance(cats, list) or not all(c in fb.CATEGORIES for c in cats):
        return jsonify({"status": "error", "error": "Unknown category."}), 400
    with _BUNDLE_LOCK:
        if _BUNDLE_JOB.get("state") == "running":
            return jsonify({"status": "error", "error": "A bundle is already being made."}), 409
        _BUNDLE_JOB.clear()
        _BUNDLE_JOB.update(state="running", started=__import__("time").time())

    def _run():
        import time as _t
        from pathlib import Path as _P

        from agent_friday.paths import friday_home
        dest_dir = fb.documents_dir() / "Friday Bundles"
        dest = dest_dir / ("friday-%s%s" % (_t.strftime("%Y%m%d-%H%M%S"), fb.SUFFIX))
        made = False
        try:
            m = fb.create(dest, pw, categories=cats)
            made = True
            v = fb.verify(dest, pw)
            fb._remember(_P(friday_home()), dest, m["bundle_id"], verified=v["ok"])
            try:                         # a bundle made here is a receipt too (doctor_repairs.FLOW)
                from agent_friday.services import action_ledger
                action_ledger.try_append("backup", {"event": "bundle_made", "surface": "doctor",
                                                    "bundle_id": m["bundle_id"], "file": dest.name,
                                                    "files": len(m["files"]), "verified": bool(v["ok"]),
                                                    "categories": sorted(cats)})
            except Exception:  # noqa: BLE001 - backups/last_bundle.json keeps it either way
                pass
            _BUNDLE_JOB.update(state="done", bundle_id=m["bundle_id"], file=dest.name,
                               files=len(m["files"]), verified=v["ok"])
        except Exception as e:  # noqa: BLE001
            if made:                     # made but it does not check: deleted, as a scheduled one is
                try:
                    dest.unlink()
                except OSError:
                    pass
            try:
                from agent_friday.services import action_ledger
                action_ledger.try_append("backup", {"event": "bundle_failed", "surface": "doctor",
                                                    "stage": "verify" if made else "make",
                                                    "error": type(e).__name__})
            except Exception:  # noqa: BLE001
                pass
            _BUNDLE_JOB.update(state="failed", error=str(e) if isinstance(e, fb.BundleError)
                               else "The bundle could not be made (%s)." % type(e).__name__)
    _threading.Thread(target=_run, name="friday-bundle", daemon=True).start()
    return jsonify({"status": "ok", "state": "running"})


@doctor_bp.route("/api/bundle/status", methods=["GET"])
@login_required
def bundle_status():
    return jsonify({"status": "ok", **{k: v for k, v in _BUNDLE_JOB.items()}})


# ── Scheduled bundles and the strength meter (services/backup_schedule.py) ──

@doctor_bp.route("/api/bundle/strength", methods=["POST"])
@login_required
def bundle_strength():
    """How hard a bundle passphrase is to guess. This PC only; nothing kept."""
    from agent_friday.core import _is_local_request
    if not _is_local_request():
        return jsonify({"status": "error", "error": "On this PC only."}), 403
    from agent_friday.services import passphrase_strength
    body = request.get_json(silent=True) or {}
    pw = body.get("passphrase")
    a = passphrase_strength.assess(pw if isinstance(pw, str) else "")
    return jsonify({"status": "ok", **a})


@doctor_bp.route("/api/bundle/schedule", methods=["GET"])
@login_required
def bundle_schedule_get():
    from agent_friday.core import _is_local_request
    from agent_friday.services import backup_schedule
    try:
        st = backup_schedule.public_state()
        if not _is_local_request() and st.get("folder"):
            st["folder"] = "(shown on this PC only)"      # a share name can say a lot
        return jsonify({"status": "ok", "schedule": st})
    except Exception as e:  # noqa: BLE001
        return api_error(e, "The backup schedule could not be read.")


@doctor_bp.route("/api/bundle/schedule", methods=["POST"])
@login_required
def bundle_schedule_set():
    """{"enabled", "every", "folder", "keep", "rehearse_days", "passphrase"}.
    A press on Friday's own page, on this PC."""
    if not _press_here():
        return jsonify({"status": "error", "code": "press_required",
                        "error": "Change the backup schedule on Friday's own page, on this PC."}), 403
    from agent_friday.services import backup_schedule
    body = request.get_json(silent=True) or {}
    try:
        st = backup_schedule.set_schedule(
            enabled=body.get("enabled"), every=str(body.get("every") or "weekly"),
            folder=body.get("folder"), keep=body.get("keep", backup_schedule.DEFAULT_KEEP),
            rehearse_days=body.get("rehearse_days", backup_schedule.DEFAULT_REHEARSE_DAYS),
            passphrase=(body.get("passphrase") or None) if isinstance(body.get("passphrase"), str) else None)
        return jsonify({"status": "ok", "schedule": st})
    except backup_schedule.ScheduleError as e:
        return api_error(e, "The backup schedule could not be changed.", 400)
    except Exception as e:  # noqa: BLE001
        return api_error(e, "The backup schedule could not be changed.")


@doctor_bp.route("/api/bundle/schedule/<what>", methods=["POST"])
@login_required
def bundle_schedule_act(what):
    """run: make a scheduled bundle now; rehearse: the restore rehearsal now.
    A press on Friday's own page, on this PC. Runs in the background."""
    if what not in ("run", "rehearse"):
        return jsonify({"status": "error", "error": "Unknown action."}), 404
    if not _press_here():
        return jsonify({"status": "error", "code": "press_required",
                        "error": "Do this on Friday's own page, on this PC."}), 403
    from agent_friday.services import backup_schedule

    def _go():
        try:
            if what == "run":
                backup_schedule.run_now()
            else:
                backup_schedule.rehearse()
        except Exception:  # noqa: BLE001 - the state says what happened
            pass
    _threading.Thread(target=_go, name="bundle-schedule-" + what, daemon=True).start()
    return jsonify({"status": "ok", "started": what})


# ── The support bundle (services/support_bundle.py; A3) ─────────────────────

@doctor_bp.route("/api/doctor/support", methods=["POST"])
@login_required
def doctor_support_bundle():
    """Make the support bundle (services/support_bundle.py) in Documents,
    Friday Support: the Doctor report, the store inventory and redacted log
    excerpts, to attach by hand (A3: Friday never sends it). A press on
    Friday's own page, on this PC."""
    if not _press_here():
        return jsonify({"status": "error", "code": "press_required",
                        "error": "Make it on Friday's own page, on this PC."}), 403
    from agent_friday.services import support_bundle
    body = request.get_json(silent=True) or {}
    try:
        r = support_bundle.make(by="owner:ui", cloud_ok=body.get("cloud_ok") is True)
        return jsonify({"status": "ok", **r})
    except support_bundle.CloudFolder as e:
        return api_error(e, "The support bundle could not be made.", 409, key="error", code="cloud_folder")
    except support_bundle.SupportError as e:
        return api_error(e, "The support bundle could not be made.", 400, key="error")
    except Exception as e:  # noqa: BLE001
        return api_error(e, "The support bundle could not be made.")


# ── The readable export (services/readable_export.py) ───────────────────────

@doctor_bp.route("/api/export/readable", methods=["POST"])
@login_required
def export_readable():
    """Write the human-readable export (services/readable_export.py) to
    Documents/Friday Exports. A press on Friday's own page, on this PC: it
    writes the owner's data out unencrypted."""
    if not _press_here():
        return jsonify({"status": "error", "code": "press_required",
                        "error": "Export on Friday's own page, on this PC."}), 403
    from agent_friday.services import friday_bundle, readable_export
    body = request.get_json(silent=True) or {}
    only = body.get("only")
    if only is not None and not (isinstance(only, list) and all(isinstance(c, str) for c in only)):
        return jsonify({"status": "error", "error": "only is a list of categories."}), 400
    dest = friday_bundle.documents_dir() / "Friday Exports"
    if readable_export.cloud_synced(dest) and body.get("cloud_ok") is not True:
        # the export is unencrypted: a synced Documents folder copies it off this PC
        return jsonify({"status": "error", "code": "cloud_folder", "folder": str(dest),
                        "error": "Documents on this PC is synced to the cloud (%s), so the plain "
                                 "files would be copied off this PC. Export anyway?" % dest}), 409
    try:
        r = readable_export.export(dest, only=only, by="owner:ui")
        return jsonify({"status": "ok", **r})
    except readable_export.ExportError as e:
        return api_error(e, "The export could not be made.", 400, key="error")
    except Exception as e:  # noqa: BLE001
        return api_error(e, "The export could not be made.")


# ── The first backup (services/first_backup.py) ─────────────────────────────

@doctor_bp.route("/api/bundle/first-run", methods=["GET"])
@login_required
def first_backup_status():
    """Whether the first backup is still to be set up (§34.4-9)."""
    from agent_friday.services import first_backup
    return jsonify({"status": "ok", **first_backup.status()})


@doctor_bp.route("/api/bundle/first-run/answer", methods=["POST"])
@login_required
def first_backup_answer():
    """{choice: not_now | never}, a press on Friday's own page, on this PC.
    Saying yes is turning scheduled bundles on."""
    if not _press_here():
        return jsonify({"status": "error", "code": "press_required",
                        "error": "Decide this on Friday's own page, on this PC."}), 403
    from agent_friday.services import first_backup
    body = request.get_json(silent=True) or {}
    try:
        return jsonify({"status": "ok", **first_backup.answer(str(body.get("choice") or ""))})
    except first_backup.FirstBackupError as e:
        return api_error(e, "That could not be saved.", 400, key="error")
    except Exception as e:  # noqa: BLE001
        return api_error(e, "That could not be saved.")


# ── The weekly "send a Doctor report?" ask (A3; services/doctor_weekly.py) ──

@doctor_bp.route("/api/doctor/weekly", methods=["GET"])
@login_required
def doctor_weekly_status():
    from agent_friday.services import doctor_weekly
    return jsonify({"status": "ok", **doctor_weekly.status()})


@doctor_bp.route("/api/doctor/weekly/<what>", methods=["POST"])
@login_required
def doctor_weekly_act(what):
    """answer {choice, local_only_too} | prepare | send {sha256, account_id} | skip.
    prepare shows the exact text; every other step is a press on Friday's own
    page, on this PC. Send raises the normal approval card: nothing leaves until
    the owner approves it there."""
    from agent_friday.core import _is_local_request
    from agent_friday.services import doctor_weekly
    if what not in ("answer", "prepare", "send", "skip"):
        return jsonify({"status": "error", "error": "Unknown action."}), 404
    if what == "prepare":
        if not _is_local_request():
            return jsonify({"status": "error", "error": "On this PC only."}), 403
    elif not _press_here():
        return jsonify({"status": "error", "code": "press_required",
                        "error": "Decide this on Friday's own page, on this PC."}), 403
    body = request.get_json(silent=True) or {}
    try:
        if what == "answer":
            return jsonify({"status": "ok", **doctor_weekly.answer(
                str(body.get("choice") or ""), local_only_too=body.get("local_only_too") is True)})
        if what == "prepare":
            return jsonify({"status": "ok", **doctor_weekly.prepare()})
        if what == "send":
            return jsonify({"status": "ok", **doctor_weekly.send(
                str(body.get("sha256") or ""), account_id=body.get("account_id") or None)})
        return jsonify({"status": "ok", **doctor_weekly.skip()})
    except doctor_weekly.WeeklyError as e:
        return api_error(e, "That could not be done.", 400)
    except Exception as e:  # noqa: BLE001
        return api_error(e, "That could not be done.")


# ── Suspicion is not a confirmed compromise (NS-26.25-2; services/compromise.py) ──

@doctor_bp.route("/api/security/compromise", methods=["GET"])
@login_required
def compromise_status():
    from agent_friday.services import compromise
    try:
        return jsonify({"status": "ok", **compromise.check()})
    except compromise.CompromiseError as e:
        return api_error(e, "The compromise state could not be read.", 500)


@doctor_bp.route("/api/security/compromise/confirm", methods=["POST"])
@login_required
def compromise_confirm():
    if not _press_here():
        return jsonify({"status": "error", "code": "press_required",
                        "error": "Confirm a compromise on Friday's own page, on this PC."}), 403
    from agent_friday.services import compromise
    try:
        return jsonify({"status": "ok", **compromise.confirm("owner:ui")})
    except compromise.CompromiseError as e:
        return api_error(e, "That could not be done.", 500)


@doctor_bp.route("/api/security/compromise/clear", methods=["POST"])
@login_required
def compromise_clear():
    if not _press_here():
        return jsonify({"status": "error", "code": "press_required",
                        "error": "Clear this on Friday's own page, on this PC."}), 403
    from agent_friday.services import compromise
    try:
        return jsonify({"status": "ok", **compromise.clear("owner:ui")})
    except compromise.CompromiseError as e:
        return api_error(e, "That could not be done.", 500)


# ── Revoke all action authority (north star §18.12; services/authority.py) ──

@doctor_bp.route("/api/authority", methods=["GET"])
@login_required
def authority_status():
    from agent_friday.services import authority
    return jsonify({"status": "ok", **authority.status()})


@doctor_bp.route("/api/authority/revoke-all", methods=["POST"])
@login_required
def authority_revoke_all():
    """Take back all action authority. The owner's own session (the page's
    token), from this PC or the owner's remote session: taking authority away
    is never made harder than giving it. Restoring is on this PC only."""
    from agent_friday import core
    from agent_friday.services import authority
    if not core._api_token_valid(request.headers.get("X-Friday-Token")):
        return jsonify({"status": "error", "error": "Do this from Friday's own page."}), 403
    try:
        return jsonify({"status": "ok", **authority.revoke_all("owner:ui")})
    except authority.AuthorityError as e:
        return api_error(e, "Authority could not be changed.", 500)


@doctor_bp.route("/api/authority/restore", methods=["POST"])
@login_required
def authority_restore():
    if not _press_here():
        return jsonify({"status": "error", "code": "press_required",
                        "error": "Restore action authority on Friday's own page, on this PC."}), 403
    from agent_friday.services import authority
    try:
        return jsonify({"status": "ok", **authority.restore("owner:ui")})
    except authority.AuthorityError as e:
        return api_error(e, "Authority could not be changed.", 500)
