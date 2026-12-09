import os
import io
import json
import math
import glob
import subprocess
import base64
import secrets
import sys
import traceback
import uuid
import threading
import asyncio
import re
import html
import calendar
import time as _time
import hashlib as _hashlib
import hmac as _hmac
import queue as _queue
import difflib as _difflib
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, date, timedelta
from pathlib import Path
from urllib.parse import urlencode
from collections import deque as _deque
from functools import wraps
from flask import (Flask, Blueprint, jsonify, request, send_from_directory,
                   send_file, session, redirect, url_for, Response, stream_with_context)
import agent_friday.core as core
from agent_friday.core import (
    CREATIONS_DIR,
    DEFAULT_AGENT_PERSONALITY,
    FRIDAY_DIR,
    SERVER_START_TS,
    SETTINGS_FILE,
    _POPEN_FLAGS,
    _SETUP_MARKER,
    _is_existing_install,
    _load_agent_personality,
    _load_settings,
    _load_settings_raw,
    _network_status,
    _offline_queue_add,
    _offline_queue_list,
    _offline_queue_remove,
    _ollama_available,
    _save_settings,
)  # noqa: E501
from agent_friday.services.agent import (
    TOOL_RINGS,
    _MCP_TOOL_MAP,
    _load_mcp_servers,
    _mcp_register_server_tools,
    _mcp_reload,
    _mcp_unregister_server_tools,
    _save_mcp_servers,
)  # noqa: E501
from agent_friday.services.misc_engine import (
    _spawn_draft_task,
)  # noqa: E501
from agent_friday.services.notifications import (
    _flush_offline_queue,
)  # noqa: E501
from agent_friday.routes._errors import api_error, error_text, public_result
from agent_friday.services.visible_jobs import visible_job

core_bp = Blueprint('core_routes', __name__)



# ═══════════════════════════════════════════════════════════════
#  SERVE UI
# ═══════════════════════════════════════════════════════════════

@core_bp.route('/')
def serve_ui():
    """Serve the main UI, injecting the ephemeral per-startup API token into HTML.

    The token is placed in window.__FRIDAY_API_TOKEN so JavaScript can attach it
    to every API request as the X-Friday-Token header.  It lives only in browser
    JS memory and rotates on each server restart — never persisted to disk.
    """
    return _serve_index()


# A workspace as its own browser tab: /w/<id>. The same page, the same token
# and the same before_request auth as '/'; the only difference is a marker set
# before anything renders, so the page draws that one workspace full-tab and
# never starts the holographic scene. Settings stays in the desktop.
_WS_ID = re.compile(r'^[a-z][a-z0-9_-]{0,31}$')
# Workspaces folded into another keep their old tab address. /w/wiki is the
# Knowledge workspace on its Pages view, still pointing at the same page.
_WS_TAB_ALIASES = {'wiki': ('knowledge', {'view': 'pages'}),
                   'draft': ('media', {'view': 'board'}), 'content': ('media', {'view': 'board'}),
                   'studio': ('media', {'view': 'library'})}


#: Workspaces that used to exist. Their URLs may be bookmarked, linked from an
#: old notification or sitting in someone's history, so they redirect rather than
#: 404. `edition` (the former Friday Edition, not the News front page's
#: editions) and `home` were both landing screens. Nothing deletes the data
#: left at ~/.friday/edition.
_RETIRED_WORKSPACES = {'edition': None, 'home': None}


@core_bp.route('/w/<ws_id>')
def serve_workspace_tab(ws_id):
    # fullmatch: `$` in match() also accepts a trailing newline.
    if not _WS_ID.fullmatch(ws_id or ''):
        return "Not a workspace name.", 404
    if ws_id in _RETIRED_WORKSPACES:
        # None means "the desktop itself". Home and Edition were both landing
        # screens; with both gone the desktop hero IS the landing screen, so
        # their URLs go there rather than to another workspace window.
        target = _RETIRED_WORKSPACES[ws_id]
        return redirect(('/w/' + target) if target else '/')
    if ws_id == 'settings':
        return redirect('/?workspace=settings')
    if ws_id in _WS_TAB_ALIASES:
        target, defaults = _WS_TAB_ALIASES[ws_id]
        args = request.args.to_dict(flat=True)
        for k, v in defaults.items():
            args.setdefault(k, v)
        return redirect('/w/' + target + ('?' + urlencode(args) if args else ''))
    # The name is [a-z0-9_-] by now, so escaping changes nothing; it keeps the
    # rule local: nothing from the URL reaches the page unescaped.
    return _serve_index(
        f'<script>window.__FRIDAY_STANDALONE__="{html.escape(ws_id)}";'
        'document.documentElement.classList.add("ws-standalone");</script>')


def _local_address_script() -> str:
    """Friday's own address on this PC, as far as it is PROVEN to reach this
    process (services/local_address.page_info; never blocks). The page opens
    workspace tabs there when it is itself on bare localhost."""
    try:
        from agent_friday.services import local_address as _la
        info = _la.page_info()
    except Exception:
        info = {}
    data = json.dumps(info).replace('<', '\\u003c')
    return f'<script>window.__FRIDAY_LOCAL_ADDRESS__={data};</script>'


def _installed_bundles_script() -> str:
    """The bundle workspaces installed from the salon (services/workspace_bundles),
    registry-shaped and nothing more, so the dock, the windows and the standalone
    tab know them at load. `<` is escaped so a label cannot close the script."""
    try:
        from agent_friday.services import workspace_bundles as _wb
        keep = ("id", "label", "group", "core", "icon", "glyph", "accent", "blurb", "aliases", "tab", "boundary", "current")
        items = [{k: w.get(k) for k in keep if k in w} for w in _wb.list_installed()]
    except Exception:
        items = []
    data = json.dumps(items).replace('<', '\\u003c')
    return f'<script>window.FRIDAY_INSTALLED_BUNDLES={data};</script>'


def _web_fonts_head() -> str:
    """The Google Fonts link, only when services/web_fonts says to add it."""
    try:
        from agent_friday.services import web_fonts as _wf
        return _wf.head_html()
    except Exception:
        return ''


def _user_override_tags() -> str:
    try:
        from agent_friday.services import user_overrides as _uo
        return _uo.page_tags()
    except Exception:
        return ''


def _build_id_script() -> str:
    """The build this page was served from, recorded before anything runs, so
    static/js/friday_build_watch.js can tell when the server behind an open tab
    has been updated (Part 2 #9: stale tabs). `<` is escaped like the others."""
    data = json.dumps(_build_id()).replace('<', '\\u003c')
    return f'<script>window.__FRIDAY_BUILD_ID__={data};</script>'


def _serve_index(extra_head: str = ''):
    try:
        with open('index.html', encoding='utf-8') as _f:
            _html = _f.read()
        _token_script = (
            f'<script>window.__FRIDAY_API_TOKEN="{core._current_api_token()}";</script>'  # pragma: allowlist secret
        )
        # Inject early in <head> so the token is available before any fetch calls.
        _html = _html.replace('<head>', f'<head>\n{_token_script}{_build_id_script()}{_local_address_script()}'
                                        f'{_installed_bundles_script()}{_web_fonts_head()}{extra_head}', 1)
        # The person's own css (~/.friday/overrides/static), AFTER the
        # page's own so it wins; services/user_overrides decides what loads.
        _user_tags = _user_override_tags()
        if _user_tags and '</body>' in _html:
            _i = _html.rfind('</body>')
            _html = _html[:_i] + _user_tags + _html[_i:]
        return Response(_html, content_type='text/html')
    except FileNotFoundError:
        return ("index.html not found. It is tracked in git — restore it with "
                "`git checkout -- index.html`, or re-clone. It is NOT generated; "
                "nothing in the install path rebuilds it."), 404


@core_bp.route('/static/<path:filename>')
def serve_static_asset(filename):
    # Relative send_from_directory paths resolve against Flask's root_path
    # (inside the package) — not the process cwd that serve_ui's
    # open('index.html') uses — so this route 404'd everything. Anchor to cwd.
    return send_from_directory(os.path.abspath('static'), filename)


@core_bp.route('/user-overrides/static/<name>')
def serve_user_override_asset(name):
    """One stylesheet from ~/.friday/overrides/static, only if it is loaded
    now (plain .css name, overrides.static_css on, resolved inside the
    folder). Never a script, never a directory walk. The file is the one the
    folder listing names (static_asset), served through send_from_directory."""
    try:
        from agent_friday.services import user_overrides as _uo
        found = _uo.static_asset(name)
    except Exception:
        found = None
    if found is None:
        return "Not an override file that is switched on.", 404
    folder, listed = found
    resp = send_from_directory(str(folder), listed, max_age=0)
    resp.headers['Cache-Control'] = 'no-store'
    return resp


@core_bp.route('/api/overrides/status')
def overrides_status():
    """What ~/.friday/overrides holds and what of it is applied. Read-only."""
    try:
        from agent_friday.services import user_overrides as _uo
        return jsonify({"status": "ok", **_uo.status()})
    except Exception as e:  # noqa: BLE001
        traceback.print_exc()
        return api_error(e, "Couldn't read the overrides folder")


@core_bp.route('/assets/<path:filename>')
def serve_asset(filename):
    # The dock loads its workspace icons from assets/icons/<id>.svg; without
    # this route they 404'd and the emoji fallback always showed instead of
    # the designed icon set.
    return send_from_directory(os.path.abspath('assets'), filename)


@core_bp.route('/favicon.ico')
def serve_favicon():
    return send_from_directory(os.path.abspath('static'), 'favicon.ico',
                               mimetype='image/x-icon')


_LIVE_DIR = os.path.join(os.path.abspath('static'), 'live')
_WIDGET_DIR = os.path.join(os.path.abspath('static'), 'widget')


@core_bp.route('/widget')
@core_bp.route('/widget/')
def serve_widget():
    """The condensed widget as a window of its own.

    The same index.html, the same scene and the same voice — started in
    condensed mode and pointed at its own manifest, so Chrome can install it
    and give it a standalone window sized like a widget.

    This is the FALLBACK for "sits on top of other work". An installed PWA
    window is an ordinary window: other windows cover it. The only web API that
    genuinely floats above everything on Windows is Document
    Picture-in-Picture, which the widget offers from its own toolbar.
    """
    try:
        with open('index.html', encoding='utf-8') as _f:
            _html = _f.read()
    except FileNotFoundError:
        return 'index.html not found', 404
    _head = (
        f'<script>window.__FRIDAY_API_TOKEN="{core._current_api_token()}";'  # pragma: allowlist secret
        'window.__FRIDAY_WIDGET=true;</script>'
        + _web_fonts_head() +
        '<link rel="manifest" href="/widget/manifest.json">'
        '<meta name="theme-color" content="#04070e">'
    )
    _html = _html.replace('<head>', '<head>' + chr(10) + _head, 1)
    return Response(_html, content_type='text/html')


@core_bp.route('/widget/manifest.json')
def serve_widget_manifest():
    return send_from_directory(_WIDGET_DIR, 'manifest.json',
                               mimetype='application/manifest+json')


@core_bp.route('/friday-live')
@core_bp.route('/friday-live/')
def serve_friday_live():
    # Same root_path-vs-cwd trap as /static above: a relative directory
    # resolves against src/agent_friday/core/, not the repo root. The Friday
    # Live PWA files live under static/live/; anchor to cwd like the other
    # asset routes. URL paths are unchanged (the manifest scopes to /friday-live).
    # The page opens /ws/live, which needs the session token; the token is
    # injected the way serve_ui does it, and the response is never cached.
    try:
        with open(os.path.join(_LIVE_DIR, 'friday_live.html'), encoding='utf-8') as _f:
            _html = _f.read()
    except FileNotFoundError:
        return 'Friday Live page not found', 404
    _tok = (f'<script>window.__FRIDAY_API_TOKEN="{core._current_api_token()}";'  # pragma: allowlist secret
            '</script>')
    _html = _html.replace('<head>', '<head>' + chr(10) + _tok, 1)
    resp = Response(_html, content_type='text/html')
    resp.headers['Cache-Control'] = 'no-store'
    return resp


@core_bp.route('/friday-live/manifest.json')
def serve_friday_live_manifest():
    return send_from_directory(_LIVE_DIR, 'friday_live_manifest.json', mimetype='application/manifest+json')


@core_bp.route('/friday-live/sw.js')
def serve_friday_live_sw():
    resp = send_from_directory(_LIVE_DIR, 'friday_live_sw.js', mimetype='application/javascript')
    resp.headers['Service-Worker-Allowed'] = '/friday-live/'
    resp.headers['Cache-Control'] = 'no-cache'
    return resp


@core_bp.route('/api/health/capabilities')
def friday_capabilities():
    """Which declared capabilities can actually run in THIS environment.

    Separate from /api/health because the answer is about the build, not the
    session: it does not change until something is installed or the app is
    repackaged. `missing_required` is a list of packaging bugs. `tools_withheld`
    names the tools that were removed from the registry because of them -- and
    a withheld tool is offered to no model on any surface, which is the point.
    """
    try:
        from agent_friday.services import capability_preflight as _cp
        return jsonify(_cp.status())
    except Exception as e:
        return api_error(e, "Couldn't check the capabilities", shape="bare")


def _laya_calibration() -> dict:
    """The calibration guard's verdict, small enough for the health payload.

    Never raises and never imports the ML stack: `laya_backend` answers from the
    loaded agent if there is one and says `known: False` if there is not.
    """
    try:
        from agent_friday.services import laya_backend as _laya
        c = _laya.calibration_report()
        return {"bucket": c["bucket"], "ok": c["ok"], "known": c["known"],
                "temperature": c["temperature"], "in_range": c["in_range"],
                "clamped_buckets": sorted(c["clamped"]),
                "detail": c["detail"]}
    except Exception as e:
        # Marked as exception text so the HTTP boundary swaps it for an id
        # (routes/_errors, user_errors.exception_text). A health payload is
        # served to a browser, and 5.14.3 closed exactly this class of leak.
        from agent_friday.user_errors import exception_text
        return {"ok": True, "known": False,
                "detail": exception_text(e, "calibration unavailable: %s")}


@core_bp.route('/api/decisions/laya_pilot')
def laya_pilot_status():
    """Bounded in-memory chat-preparation measurements; no model loading."""
    try:
        from agent_friday.services import laya_pilot, laya_backend
        settings = _load_settings()
        return jsonify({"status": "ok", **laya_pilot.snapshot(),
                        "enabled": settings.get("laya_pilot_enabled") is True,
                        "ready": laya_backend.is_ready(),
                        "off_record": settings.get("off_record") is True})
    except Exception as e:
        return api_error(e, "Couldn't read the Laya chat pilot")


@core_bp.route('/api/reflex/resolve', methods=['POST'])
def reflex_resolve():
    """Resolve one request to one item: {text} -> services/laya_resolver.Resolution.

    Decides only. The command it returns (navigate_to {kind, id}, or
    library_show for a Library document) is run by the caller through the
    ordinary governed tool path, so governance and receipts are exactly those
    of the tool itself.
    """
    data = request.get_json(silent=True) or {}
    text = str(data.get("text") or "").strip()[:500]
    if not text:
        return jsonify({"status": "error", "message": "text is required"}), 400
    try:
        from agent_friday.services import laya_resolver
        return jsonify(dict(laya_resolver.resolve(text).to_dict(), ok=True))
    except Exception as e:
        return api_error(e, "Couldn't resolve that request")


@core_bp.route('/api/reflex/status')
def reflex_status():
    """Which instant (no model) answers are on, and how they have gone."""
    try:
        from agent_friday.services import reflex_chat
        settings = _load_settings()
        return jsonify({"status": "ok",
                        "approval_replies": reflex_chat.approval_enabled(settings),
                        "open_enabled": reflex_chat.open_enabled(settings),
                        "open_choice": settings.get(reflex_chat.OPEN_SETTING),
                        "stats": reflex_chat.stats()})
    except Exception as e:
        return api_error(e, "Couldn't read the instant-answer status")


@core_bp.route('/api/reflex/open', methods=['POST'])
def reflex_open():
    """The command palette's "open the X": resolve one item and open it.

    Only with the opt-in on, only from this PC. The resolved command runs
    through the ordinary governed tool path (agent._execute_tool), so approvals
    and receipts are exactly those of the tool. {text[, conversation_id]} ->
    {status: "done"|"card"|"ask"|"model"|"off"|"untrusted", reply}. "model" means the
    resolver could not settle it and the request belongs in chat.
    """
    data = request.get_json(silent=True) or {}
    text = str(data.get("text") or "").strip()[:500]
    if not text:
        return jsonify({"status": "error", "message": "text is required"}), 400
    try:
        from agent_friday.services import reflex_chat
        from agent_friday.services import conversations as _conv
        from agent_friday.services.model_router import _current_session_id
        settings = _load_settings()
        if not reflex_chat.open_enabled(settings):
            return jsonify({"status": "off", "reply": ""})
        if not reflex_chat.trusted_surface(data, text):
            return jsonify({"status": "untrusted", "reply": ""}), 403
        cid = _conv.resolve(str(data.get("conversation_id") or "").strip() or None)
        auth = bool(session.get("authenticated")) or not bool(core.FRIDAY_PASSWORD)
        out = reflex_chat.open_turn(text, data, session_id=_current_session_id(),
                                    conversation_id=cid, turn_id=None,
                                    settings=settings, authenticated=auth,
                                    # only a conversation the page named is its own to disarm: Main is not
                                    disarm=bool(str(data.get("conversation_id") or "").strip()))
        if out is None:
            return jsonify({"status": "model", "reply": ""})
        status = "ask" if out["outcome"] == "ask" else ("card" if out["outcome"] == "card" else "done")
        return jsonify({"status": status, "outcome": out["outcome"], "reply": out["reply"]})
    except Exception as e:
        return api_error(e, "Couldn't open that")


@core_bp.route('/api/decisions/label_queue')
def decisions_label_queue():
    """What to ask the owner next: "does this reach outside my machine?"."""
    try:
        from agent_friday.services import laya_labels
        return jsonify({"status": "ok", "items": laya_labels.queue(),
                        "question": "Does this reach outside your machine?"})
    except Exception as e:
        return api_error(e, "Couldn't read the labelling queue")


@core_bp.route('/api/decisions/labels', methods=['GET', 'POST'])
def decisions_labels():
    """The owner's answers. POST {subject, reaches_outside[, note]}."""
    from agent_friday.services import laya_labels
    if request.method == 'GET':
        return jsonify({"status": "ok", "labels": laya_labels.labels()})
    data = request.get_json(silent=True) or {}
    if not isinstance(data.get("reaches_outside"), bool):
        return jsonify({"status": "error",
                        "message": "reaches_outside must be true or false"}), 400
    try:
        row = laya_labels.label(subject=data.get("subject"),
                                reaches_outside=data["reaches_outside"],
                                by="owner", note=str(data.get("note") or ""))
    except ValueError as e:
        return api_error(e, "Couldn't save the label", 400)
    except Exception as e:
        return api_error(e, "Couldn't save the label")
    return jsonify({"status": "ok", "label": row})


#: How recent a missed Laya answer must be to mark the gate degraded. Long
#: enough to survive a Settings visit after the action, short enough that one
#: busy burst at boot does not colour the panel all day.
_RECENT_MISS_S = 15 * 60


@core_bp.route('/api/decisions/gate_status')
def decisions_gate_status():
    """What is actually deciding which actions need the owner's sign-off.

    The settings file says which scanner is SELECTED. This says whether it is
    running, which is a different question and the one that matters when the
    answer is "the model is still loading" or "the download is missing". A
    switch that shows `on` while the gate is in fact keyword-only would be the
    same class of lie the approval log was built to stop.

    Never 500s on a missing model: an absent Laya is a degraded feature with a
    working fallback, not a broken endpoint, and the panel has to be able to
    say so.
    """
    from agent_friday.services import decisions as _dec
    out = {
        "mode": "off",
        "selected_backend": _dec.DEFAULT_BACKEND,
        "effective_backend": _dec.DEFAULT_BACKEND,
        "available": sorted(_dec.available_backends()),
        "laya": {"ready": False, "loading": False, "error": "not installed"},
        "degraded": False,
        "explain": "",
    }
    try:
        out["selected_backend"] = _dec.active_backend()
        out["effective_backend"] = out["selected_backend"]
        out["shadow"] = _dec.shadow_backend()
    except Exception as e:
        out["explain"] = error_text(e, "Could not read the decision settings")
        return jsonify(public_result(out, "Couldn't read the decision gate"))

    try:
        from agent_friday.services import laya_backend as _laya
        # `?retry=1` forces a reload attempt, ignoring the backoff and the
        # attempt budget. For the case where the model failed at boot for a
        # reason since fixed - a transformers import that lost a boot-time
        # race, say - and the alternative is restarting the server to
        # clear one cached string.
        if str(request.args.get("retry", "")).lower() in ("1", "true", "yes"):
            _laya.start_warming(force=True)
        out["mode"] = _laya.current_mode()
        out["laya"] = _laya.status()
        # The settings delta behind each switch position, served rather than
        # re-derived in JavaScript. A mapping written once here and again in
        # two HTML files is a mapping that will eventually disagree with
        # itself, and the disagreement would be a gate in a state neither file
        # believes it is in.
        out["modes"] = _laya.MODES
        out["mode_meaning"] = _laya.MODE_MEANING
    except Exception as e:
        out["laya"] = {"ready": False, "loading": False,
                       "error": error_text(e, "Could not read the Laya status")}

    selected = out["selected_backend"]
    deciding = selected in ("laya", "laya-union")
    shadowing = (not deciding) and out.get("shadow") in ("laya", "laya-union")
    ready = bool((out["laya"] or {}).get("ready"))
    loading = bool((out["laya"] or {}).get("loading"))

    # EVERY EXPLANATION DESCRIBES THE MODE IN FORCE. Shadow used to borrow the
    # union's sentence ("held for your sign-off when either one says it
    # should be") while only the keyword scan was deciding.
    #
    # DEGRADED means: you selected Laya and it is not answering. The gate is
    # still closed - `union_backend` falls back to the keyword verdict - so
    # this is an honesty flag, not an alarm.
    if shadowing:
        if ready:
            out["explain"] = (
                "The keyword scan decides. Laya scores the same actions "
                "alongside it and both answers are logged; it changes no "
                "decision.")
        else:
            out["degraded"] = True
            out["explain"] = (
                "The keyword scan decides. Laya is %s, so its shadow scores "
                "are waiting; each one skipped is logged and scored when it is "
                "back. No decision depends on it."
                % ("still loading" if loading else "not answering (%s)"
                   % ((out["laya"] or {}).get("error") or "unavailable")))
    elif deciding and not ready:
        out["degraded"] = True
        if selected == "laya-union":
            out["effective_backend"] = _dec.DEFAULT_BACKEND
        out["explain"] = (
            "Laya is still loading (about a minute from a cold start). Until "
            "it answers, the keyword scan alone decides - which is exactly "
            "what it did before, so nothing is less protected."
            if loading else
            "Laya is not answering (%s), so the keyword scan alone is "
            "deciding. Approvals still work; the second opinion is missing."
            % ((out["laya"] or {}).get("error") or "unavailable"))
    elif selected == "laya":
        out["explain"] = (
            "Laya alone decides; the keyword scan is not consulted. This is "
            "an evaluation setting, not one of the three switch positions, "
            "and it gives up the guarantee that Laya can only add cards.")
    elif selected == "laya-union":
        out["explain"] = (
            "Both scanners are serving. An action is held for your sign-off "
            "when either one says it should be.")
        # Loaded is not the same as answering. A busy or slow scorer leaves a
        # question to the keyword scan alone; a recent one is degraded too.
        lay = out["laya"] or {}
        last = lay.get("last_missed_ts")
        missed = {k: int(v) for k, v in (lay.get("missed") or {}).items() if v}
        n = sum(missed.values())
        if last and n and _time.time() - float(last) < _RECENT_MISS_S:
            out["degraded"] = True
            out["explain"] = (
                "Laya is loaded but could not answer %d time%s since Friday "
                "started (%s), most recently %d min ago. Each of those was "
                "decided by the keyword scan alone, and a connector read among "
                "them waited for you instead of running."
                % (n, "" if n == 1 else "s",
                   ", ".join("%s %d" % (k.replace("_", " "), v)
                             for k, v in sorted(missed.items())),
                   int((_time.time() - float(last)) // 60)))
        slow = int((out["laya"] or {}).get("slow_answers") or 0)
        if slow:
            # A laptop CPU can be too slow for the second opinion. The gate
            # does not wait for it, and the panel says how often that happened.
            out["explain"] += (
                " Laya was too slow to answer %d time%s on this PC; each of "
                "those was decided by the keyword scan alone."
                % (slow, "" if slow == 1 else "s"))
    else:
        out["explain"] = "The keyword scan alone is deciding."
    # Each scanner scored against the owner's own labels: the evidence a
    # promotion from shadow to on is decided by.
    try:
        from agent_friday.services import laya_labels
        out["evidence"] = laya_labels.evidence()
    except Exception as e:
        out["evidence"] = {"error": error_text(e, "Could not read the labels")}
    return jsonify(public_result(out, "Couldn't read the decision gate"))


#: How long one health payload is served to every caller. The UI, the tray
#: watchdog and the settings panels poll /api/health about 16 times a minute;
#: each computation reads the vault and creations directories and sweeps the
#: providers. Five seconds is shorter than any poller's interval that acts on
#: the answer.
_HEALTH_TTL_S = 5.0
#: The longest any caller waits for a computation in progress. A caller that
#: cannot have a fresh answer by then gets the last good payload marked stale,
#: or a minimal "computing" payload when there is none yet.
_HEALTH_WAIT_S = 2.0
#: A computation still running after this long is abandoned: its result is
#: discarded and the next caller starts a new one.
_HEALTH_COMPUTE_CAP_S = 20.0
#: Abandoned computations still running block new ones beyond this many, so a
#: computation that never returns costs a bounded number of threads.
_HEALTH_MAX_ABANDONED = 2
_health_lock = threading.Lock()
_health_cache = {"at": 0.0, "payload": None, "flight": None, "abandoned": []}


class _HealthFlight:
    """One health computation running on its own thread."""

    __slots__ = ("done", "started", "payload", "error", "thread")

    def __init__(self, started):
        self.done = threading.Event()
        self.started = started
        self.payload = None
        self.error = None
        self.thread = None


def _reset_health_cache_for_tests():
    with _health_lock:
        _health_cache.update(at=0.0, payload=None, flight=None, abandoned=[])


def _health_run(flight):
    try:
        payload = _health_payload()
    except BaseException as e:  # reported to the callers waiting on it
        flight.error = e
        with _health_lock:
            if _health_cache["flight"] is flight:
                _health_cache["flight"] = None
        flight.done.set()
        return
    with _health_lock:
        current = _health_cache["flight"] is flight
        if current:
            _health_cache["payload"] = payload
            _health_cache["at"] = _time.monotonic()
            _health_cache["flight"] = None
    if current:
        flight.payload = payload
    flight.done.set()


def _version_fields():
    """(version, release_name) of the code on disk; None for what cannot be read.

    Cheap (one small file) and shared by the full payload and the
    "still computing" fallback, so a caller that gets the fallback on a cold
    first request still learns which release it is talking to.
    """
    version = None
    try:
        from agent_friday.services.app_version import running_version
        version = running_version()
    except Exception:
        version = None
    if not version:
        try:
            from importlib.metadata import version as _pkg_version
            version = _pkg_version("agent-friday")
        except Exception:
            version = None
    release_name = None
    try:
        from agent_friday.services.app_version import display_version
        dv = display_version()
        release_name = dv if dv and dv != version else None
    except Exception:
        release_name = None
    return version, release_name


def _build_id():
    """The build of the page this process serves (services/app_version.build_id),
    hashed from the same directory `_serve_index` and /static read: the working
    directory. None if it cannot be computed; the page then never prompts."""
    try:
        from agent_friday.services.app_version import build_id
        return build_id(Path(os.path.abspath('.')))
    except Exception:
        return None


def _health_fallback():
    """An immediate answer while a computation is slow: the last good payload
    marked stale, else the cheap boot verdict marked as still computing."""
    with _health_lock:
        payload = _health_cache["payload"]
        at = _health_cache["at"]
    if payload is not None:
        out = dict(payload)
        out["stale"] = True
        out["stale_age_seconds"] = round(max(0.0, _time.monotonic() - at), 1)
        return out
    boot_status = None
    try:
        from agent_friday.services import health_check as _hc
        boot_status = _hc.last_boot_status()
    except Exception:
        boot_status = None
    version, release_name = _version_fields()
    return {
        "status": "unknown",
        "boot_status": boot_status or "unknown",
        "computing": True,
        "version": version,
        "release_name": release_name,
        "build_id": _build_id(),
        "uptime_seconds": int(_time.time() - SERVER_START_TS),
        "server_start": datetime.fromtimestamp(SERVER_START_TS).isoformat(),
    }


def _health_cached():
    """The health payload, computed at most once per ``_HEALTH_TTL_S``.

    Single flight on its own thread: one computation runs at a time and every
    caller shares its result. No caller waits longer than ``_HEALTH_WAIT_S``;
    past that it gets ``_health_fallback()``. A computation running longer
    than ``_HEALTH_COMPUTE_CAP_S`` is abandoned and its result discarded. A
    computation that raises is not cached: the callers waiting on it see the
    error and the next caller computes again.
    """
    start = None
    with _health_lock:
        now = _time.monotonic()
        payload = _health_cache["payload"]
        if payload is not None and now - _health_cache["at"] < _HEALTH_TTL_S:
            return payload
        flight = _health_cache["flight"]
        if flight is not None and now - flight.started >= _HEALTH_COMPUTE_CAP_S:
            _health_cache["abandoned"].append(flight.thread)
            _health_cache["flight"] = flight = None
        if flight is None:
            alive = [t for t in _health_cache["abandoned"] if t.is_alive()]
            _health_cache["abandoned"] = alive
            if len(alive) < _HEALTH_MAX_ABANDONED:
                flight = _HealthFlight(now)
                flight.thread = threading.Thread(
                    target=_health_run, args=(flight,), daemon=True,
                    name="health-compute")
                _health_cache["flight"] = start = flight
    if start is not None:
        start.thread.start()
    if flight is not None and flight.done.wait(_HEALTH_WAIT_S):
        if flight.error is not None:
            raise flight.error
        if flight.payload is not None:
            return flight.payload
    return _health_fallback()


#: How old the memory-file count may be before a background recount starts.
#: The count walks the whole memory tree, so it never runs on a request path.
_MEMORY_COUNT_TTL_S = 300.0
_memory_count_lock = threading.Lock()
_memory_count = {"dir": None, "value": None, "at": 0.0, "running": False}


def _reset_memory_count_for_tests():
    with _memory_count_lock:
        _memory_count.update(dir=None, value=None, at=0.0, running=False)


def _count_memory_json(mem_dir):
    """The number of .json files anywhere under ``mem_dir``; None if absent."""
    if not os.path.isdir(mem_dir):
        return None
    n = 0
    for _root, _dirs, files in os.walk(mem_dir):
        n += sum(1 for f in files if f.endswith(".json"))
    return n


def _memory_entries_refresh_now():
    """Count the memory files on the calling thread and store the count."""
    mem_dir = str(FRIDAY_DIR / "memory")
    try:
        value = _count_memory_json(mem_dir)
    except Exception:
        value = None
    with _memory_count_lock:
        _memory_count.update(dir=mem_dir, value=value, at=_time.monotonic(),
                             running=False)
    return value


def _memory_entries_cached():
    """The last memory-file count, never computed on the caller's thread.

    A count older than ``_MEMORY_COUNT_TTL_S`` (or for a different memory
    directory) starts one background recount and the old value is returned;
    None until the first count finishes.
    """
    mem_dir = str(FRIDAY_DIR / "memory")
    with _memory_count_lock:
        same = _memory_count["dir"] == mem_dir
        value = _memory_count["value"] if same else None
        due = (not same) or (_time.monotonic() - _memory_count["at"] >= _MEMORY_COUNT_TTL_S)
        start = due and not _memory_count["running"]
        if start:
            _memory_count["running"] = True
    if start:
        def _run():
            try:
                _memory_entries_refresh_now()
            finally:
                with _memory_count_lock:
                    _memory_count["running"] = False
        threading.Thread(target=_run, daemon=True, name="memory-count").start()
    return value


@core_bp.route('/api/health')
def friday_health():
    """Return server uptime and system health snapshot for the demo UI."""
    return jsonify(_health_cached())


def _health_payload():
    """One full health computation; served through ``_health_cached``."""
    uptime_s = int(_time.time() - SERVER_START_TS)
    creations_today = 0
    if CREATIONS_DIR.exists():
        today = date.today().isoformat()
        for f in CREATIONS_DIR.iterdir():
            try:
                if f.is_file() and datetime.fromtimestamp(f.stat().st_mtime).date().isoformat() == today:
                    creations_today += 1
            except Exception:
                pass
    settings = _load_settings()
    # `active` is CONFIGURATION (a key is present), never health — decision D1.
    # The health verdict comes from _inference below, which proves inference.
    models = [
        {"name": "Claude Opus 5", "active": bool(core.ANTHROPIC_API_KEY)},
        {"name": "Gemini",     "active": bool(core.GEMINI_API_KEY)},
    ]
    ring_counts = {0: 0, 1: 0, 2: 0, 3: 0}
    for r in TOOL_RINGS.values():
        ring_counts[r] = ring_counts.get(r, 0) + 1

    _vault_state = core._VAULT_ENCRYPTION_STATE
    _vault_warning = _vault_state.get("warning") or _vault_state.get("error") or ""

    # -- About-panel enrichment (all fail-soft; the UI renders an em-dash for
    # missing values). These keys were referenced by Settings->About since
    # v4.x but never actually served, so Mood / Memory Entries / Vault Entries
    # rendered permanently empty.
    # Source checkouts: pyproject.toml wins (installed egg-info can be stale
    # for editable installs). Frozen/pip installs fall back to package metadata.
    # ONE version-detection implementation, in services/app_version.py, which
    # both `friday status` and the weekly update check also consume. There used
    # to be a second tomllib parse of pyproject.toml right here, with a
    # hardcoded "5.0.0" fallback -- so an install whose pyproject could not be
    # read reported a version it had invented, which is precisely the shape of
    # the install-manifest bug (claimed 5.6.4, was 5.6.3). Unknown is now None
    # and the UI renders it as unknown.
    _app_version, _release_name = _version_fields()
    _mood = None
    try:
        from agent_friday.services.model_router import _get_emotional_arc
        _mood = (_get_emotional_arc().state() or {}).get("mood")
    except Exception:
        pass
    _memory_entries = _memory_entries_cached()
    _vault_count = None
    try:
        _vault_dir = FRIDAY_DIR / "vault"
        if _vault_dir.exists():
            _vault_count = sum(1 for _p in _vault_dir.iterdir()
                               if _p.is_file() and not _p.name.startswith("."))
    except Exception:
        pass
    # ── Health verdict (decision D1) ──────────────────────────────────────
    # This field used to be the literal "ok", so /api/health could not report
    # failure: a revoked key, a stopped Ollama daemon or an out-of-credit
    # account all read as healthy. It is now derived from a real one-token
    # generation (cached ~60s inside provider_health, because the tray
    # watchdog polls this endpoint). Only a local seat or an owner-requested
    # probe generates; a paid provider's light shows a key check by default.
    #
    # The HTTP status stays 200 even when status == "down": the tray treats a
    # non-2xx as "server is dead" and would restart a server that is in fact
    # running fine with an unreachable model backend. Liveness (HTTP 200) and
    # inference health (this field) are deliberately different signals.
    _inference = {"status": "unknown", "providers": []}
    try:
        from agent_friday.services.provider_health import inference_health
        # Computed off the request thread and polled by the tray: paid
        # providers get a free key check here. The real probe belongs to the
        # Providers panel (/api/providers/health?deep=1), which is the owner
        # asking.
        _inference = inference_health()
    except Exception as _e:
        _inference = {"status": "unknown", "providers": [],
                      "detail": error_text(_e, "Could not check inference health")}
    _status = _inference.get("status") or "unknown"

    # ── Declared capabilities whose dependency may be absent ─────────────
    # Same reasoning as _inference above: a capability that is configured is
    # not a capability that works. This block reports the ones Friday CLAIMS
    # in her prompt, her tool descriptions or her replies, so a packaging gap
    # is visible here rather than discovered by a user watching a file fail to
    # appear on their desktop. See services/capability_preflight.py.
    _capabilities = {"missing_required": [], "detail": "unavailable"}
    try:
        from agent_friday.services import capability_preflight as _cp
        _capabilities = _cp.status()
    except Exception as _ce:
        _capabilities = {"missing_required": [], "detail": error_text(_ce, "Could not check the capabilities")}

    # ── Boot-critical health contract (PR-6, OS-mode sequence) ────────────
    # A DIFFERENT question from `_status` above: `_status` is inference
    # reachability (a real backend answered a token), which is explicitly
    # NON-critical here (a sealed kiosk with no cloud key yet, or a
    # momentarily-unreachable Anthropic, is not a BOOT failure). This is
    # "did Friday come up in a state fit to be scored healthy by whatever
    # put it there" — greenboot's `30-health.sh` in Friday Linux, or
    # `friday health --exit-code` locally. Additive: does not replace or
    # repurpose `status` above, which existing tests and consumers already
    # depend on meaning "inference verdict" (see
    # tests/api/test_devtools_system_routes.py
    # ::test_status_is_the_probe_verdict_not_a_constant). See
    # services/health_check.py for what each subsystem means.
    try:
        from agent_friday.services import health_check as _hc
        _boot_health = _hc.boot_critical_report(served_over_http=True)
    except Exception as _he:
        _boot_health = {
            "health_schema_version": 1,
            "boot_critical_ok": False,
            "boot_status": "failed",
            "subsystems": {"health_check": {"ok": False,
                                            "detail": error_text(_he, "Could not run the boot health check"),
                                            "critical": True}},
            "deployment": "unknown",
        }

    # The privacy classifier as it is RUNNING, not as installed: Layer 3 can
    # be installed and down (a boot-time import race), and while it is, cloud
    # egress fails closed. Also whether the boot-time ML preload succeeded.
    _privacy = {}
    try:
        from agent_friday.services.privacy_layers import describe as _pl_describe
        from agent_friday.services.privacy_layers import plain_layers as _pl_plain
        from agent_friday.services.sensitivity_classifier import layer3_state
        from agent_friday.services.ml_imports import status as _ml_status
        _l3 = layer3_state()
        # degraded = installed but not running (a fault, retried, with cloud
        # sends held meanwhile). Not installed in this build is a design fact,
        # stated in `layers`, not a fault.
        _privacy = {"summary": _pl_describe(), "layer3": _l3,
                    "layers": _pl_plain(),
                    "degraded": _l3["state"] == "failed, retrying",
                    "ml_preload": _ml_status()}
    except Exception as _pe:
        _privacy = {"summary": "unknown", "error": error_text(_pe, "Could not read the privacy classifier state"), "degraded": True}

    return public_result({
        "status": _status,
        "inference": _inference,
        "privacy_classifier": _privacy,
        "health_schema_version": _boot_health["health_schema_version"],
        "boot_critical_ok": _boot_health["boot_critical_ok"],
        "boot_status": _boot_health["boot_status"],
        "subsystems": _boot_health["subsystems"],
        "deployment": _boot_health["deployment"],
        "capabilities": _capabilities,
        "configuration": {
            "anthropic_key": bool(core.ANTHROPIC_API_KEY),
            "gemini_key": bool(core.GEMINI_API_KEY),
        },
        "version": _app_version,
        "release_name": _release_name,
        # An open tab compares this with the id it loaded with
        # (window.__FRIDAY_BUILD_ID__) and offers a reload when they differ.
        "build_id": _build_id(),
        "mood": _mood,
        "memory_entries": _memory_entries,
        "vault_count": _vault_count,
        "uptime_seconds": uptime_s,
        "server_start": datetime.fromtimestamp(SERVER_START_TS).isoformat(),
        "creations_today": creations_today,
        "models": models,
        "agent_name": settings.get("agent_name", "AGENT FRIDAY"),
        # The default here was `claude-opus-5`, which is not what an
        # unconfigured install uses. It could not actually fire --
        # `_load_settings` merges DEFAULT_SETTINGS, so the key is always
        # present -- but an EMPTY stored value could still report it, and a
        # wrong literal reads as documentation of a default that is not the
        # default. `ANTHROPIC_MODEL_DEFAULT` is the one constant, and it
        # honours the ANTHROPIC_MODEL env override that a literal defeats.
        "orchestrator_model": (settings.get("orchestrator_model")
                               or core.ANTHROPIC_MODEL_DEFAULT),
        "subagent_model": settings.get("subagent_model", "claude-sonnet-5"),
        "creative_model": settings.get("creative_model", "gemini-nano-banana-2"),
        "voice_model": settings.get("voice_model", "gemini-3.8-live"),
        "vault": {
            "encryption_enabled": _vault_state.get("enabled", False),
            "warning": _vault_warning,
        },
        # Stores Friday cannot open or cannot vouch for (services/
        # integrity_report): an encrypted file no known key opens, a broken
        # memory tamper-check. Counts and kinds only.
        "data_integrity": _data_integrity(),
        "governance": {
            "enabled": True,
            "version": "v4.4",
            "policy": "cLaws",
            "decision_bom": "ledger/actions.jsonl (kind decision)",
            "ring_permissions": {
                "ring_0_read": "always_allowed",
                "ring_1_write": "always_allowed",
                "ring_2_network": "requires_auth",
                "ring_3_full": "requires_cc_permission",
            },
            "tool_counts_by_ring": {
                f"ring_{k}": v for k, v in sorted(ring_counts.items())
            },
            # Can the confidence behind the second-opinion gate be believed?
            # laya clamps a checkpoint temperature fitted outside [0.5, 5.0]
            # and says so through `warnings`, which reaches nobody. This is
            # that fact, where a person and a boot check can see it.
            "laya_calibration": _laya_calibration(),
        },
    }, "Couldn't check Friday's health")


# ═══════════════════════════════════════════════════════════════
#  MODEL CATALOG  — single source of truth for the model picker
# ═══════════════════════════════════════════════════════════════

@core_bp.route('/api/models')
def list_models():
    """Return the available-model catalog grouped by UI role.

    Drives every model selector in the UI (orchestrator / subagent / creative /
    voice). Built from the declarative ProviderRegistry + live Ollama detection,
    so adding a provider or model on the backend surfaces it here with zero UI
    changes. Each entry carries availability (is the provider's key present?) so
    the UI can show—but disable—models the user hasn't configured yet.
    """
    try:
        # SERVED FROM THE WARM CACHE, not rebuilt per request.
        #
        # build_catalog() was measured at 18.9 s for 598 models; called
        # synchronously here, it times out the model picker, which then cannot
        # be used to switch seats at all. The value is now
        # warmed at boot, persisted across restarts, and refreshed behind the
        # request - `compute_if_cold` means the very first call on a machine
        # with no cache still gets a real answer rather than an empty picker.
        from agent_friday.services import warm_cache
        from agent_friday.services.model_catalog import build_catalog
        warm_cache.register("model_catalog", build_catalog, ttl_s=900.0)
        cached = warm_cache.get("model_catalog", compute_if_cold=True)
        cat = cached.get("value") or {"roles": {}, "models": [], "providers": []}
        settings = _load_settings()
        # Catalog freshness per hosted/discovery provider — lets the UI say
        # "catalog stale, showing cached" honestly (spec A2). stale=True when
        # older than 24h or never fetched.
        try:
            from agent_friday.services.hosted_catalog import catalog_meta
            cat_meta = catalog_meta()
            # Stale-while-REVALIDATE, with the revalidate part actually wired.
            # This endpoint reported anthropic as stale/never-fetched for its
            # whole life while POST /api/models/refresh sat one screen away,
            # working, waiting to be called (the picker served the hardcoded
            # fallback list while one manual refresh returned the live
            # lineup). Reporting a problem is not handling it — a
            # stale catalog now kicks its own background refresh, throttled so
            # UI polling cannot hammer the provider.
            _kick_stale_catalog_refresh(cat_meta)
        except Exception:
            cat_meta = {}
        return jsonify({
            "status": "ok",
            "roles": cat["roles"],
            "models": cat["models"],
            "providers": cat["providers"],
            "voice_engines": cat.get("voice_engines", []),
            "tts_engines": cat.get("tts_engines", []),
            "catalog_meta": cat_meta,
            # Provenance, so the picker can say "showing a list from 4 minutes
            # ago, refreshing" instead of pretending it is live. A cache that
            # silently serves old data is worse than a slow endpoint, because
            # the slow endpoint is at least honest about what it is doing.
            "cache": {k: cached.get(k) for k in
                      ("ready", "age_s", "stale", "refreshing", "error")},
            "selected": {
                "orchestrator_model": settings.get("orchestrator_model"),
                "subagent_model": settings.get("subagent_model"),
                "creative_model": settings.get("creative_model"),
                # Video has no flat mirror — creative_model IS creative_image
                # (_CAP_FLAT_MAP); the video pick lives only in routing.
                "creative_video_model": ((settings.get("capability_routing")
                                          or {}).get("creative_video")
                                         or {}).get("model"),
                "voice_model": settings.get("voice_model"),
                "voice_engine": settings.get("voice_engine"),
                "local_voice_tts_engine": settings.get("local_voice_tts_engine"),
            },
        })
    except Exception as e:
        return api_error(e, "Couldn't list the models", 200, roles={}, models=[], providers=[], voice_engines=[], catalog_meta={})


_CATALOG_KICK_AT = {}  # provider -> monotonic seconds of last background kick


def _kick_stale_catalog_refresh(cat_meta):
    """Background-refresh any stale hosted catalog, at most once per 10 min.

    Fire-and-forget on a daemon thread: the /api/models response that noticed
    the staleness returns immediately with the cached list, and the NEXT
    request gets the live one. A refresh failure changes nothing — refresh()
    is stale-while-revalidate and never clobbers a good cache.
    """
    import threading
    import time as _t
    for provider, meta in (cat_meta or {}).items():
        if not (meta or {}).get("stale"):
            continue
        now = _t.monotonic()
        if now - _CATALOG_KICK_AT.get(provider, -1e9) < 600:
            continue
        _CATALOG_KICK_AT[provider] = now

        def _run(name=provider):
            try:
                from agent_friday.services.hosted_catalog import refresh
                result = refresh(name)
                if result.get("status") in ("no_key", "not_connected"):
                    return      # a provider nobody connected: nothing to say
                print(f"  [CATALOG] background refresh {name}: "
                      f"{result.get('status')} ({result.get('count', 0)} models)")
            except Exception as e:
                print(f"  [CATALOG] background refresh {name} failed: {e}")

        threading.Thread(target=_run, daemon=True,
                         name=f"catalog-refresh-{provider}").start()


@core_bp.route('/api/models/refresh', methods=['POST'])
def refresh_models_catalog():
    """Force a live hosted-catalog fetch into the discovery cache (spec A2).

    Anthropic /v1/models, OpenRouter /models and/or the Higgsfield catalogue —
    body {"provider": "anthropic"|"openrouter"|"higgsfield"} for one,
    empty/omitted for all.
    Per-provider result: {status: refreshed|no_key|unavailable|error, count,
    fetched_at}. A failed result never clobbers an existing cache
    (stale-while-revalidate), so the picker keeps its last good list.
    """
    try:
        from agent_friday.services.hosted_catalog import (
            HOSTED_PROVIDERS, refresh, refresh_all)
        # Higgsfield enumerates over its MCP connector rather than an HTTP
        # models endpoint, so it has its own module; it refreshes into the
        # same discovery cache and reports the same result shape.
        from agent_friday.services import higgsfield_catalog as _hf_cat
        known = tuple(HOSTED_PROVIDERS) + (_hf_cat.PROVIDER,)
        body = request.get_json(silent=True) or {}
        provider = str(body.get("provider") or "").strip().lower()
        if provider:
            if provider not in known:
                return jsonify(public_result({
                    "status": "error",
                    "message": f"unknown provider '{provider}' — one of: "
                               f"{', '.join(known)}"}, "Couldn't refresh the model catalog")), 400
            results = ({provider: _hf_cat.refresh()}
                       if provider == _hf_cat.PROVIDER
                       else {provider: refresh(provider)})
        else:
            results = refresh_all()
            results[_hf_cat.PROVIDER] = _hf_cat.refresh()
        return jsonify(public_result({"status": "ok", "results": results}, "Couldn't refresh the model catalog"))
    except Exception as e:
        return api_error(e, "Couldn't refresh the model catalog")


# ═══════════════════════════════════════════════════════════════
#  SYSTEM INFO
# ═══════════════════════════════════════════════════════════════

def _system_disks():
    """Per-volume usage in GB. psutil answers in microseconds; the PowerShell
    Get-PSDrive fallback costs a process launch (~1.5 s)."""
    try:
        import psutil
        disks = []
        for part in psutil.disk_partitions(all=False):
            if not part.fstype or 'cdrom' in part.opts:
                continue
            try:
                u = psutil.disk_usage(part.mountpoint)
            except OSError:
                continue
            disks.append({"Name": part.mountpoint.rstrip(':\\/') or part.mountpoint,
                          "UsedGB": round(u.used / 2**30, 2),
                          "FreeGB": round(u.free / 2**30, 2),
                          "TotalGB": round(u.total / 2**30, 2)})
        return disks
    except ImportError:
        pass
    disk_cmd = 'Get-PSDrive -PSProvider FileSystem | Select-Object Name,@{N="UsedGB";E={[math]::Round($_.Used/1GB,2)}},@{N="FreeGB";E={[math]::Round($_.Free/1GB,2)}},@{N="TotalGB";E={[math]::Round(($_.Used+$_.Free)/1GB,2)}} | ConvertTo-Json'
    disk_result = subprocess.run(['powershell', '-Command', disk_cmd], capture_output=True, text=True, timeout=10, creationflags=_POPEN_FLAGS)
    disks = json.loads(disk_result.stdout) if disk_result.stdout.strip() else []
    return [disks] if isinstance(disks, dict) else disks


def _system_top_processes():
    """Top processes by CPU time, read in-process with psutil.

    The PowerShell ``Get-Process`` this replaces cost a process launch and
    about a second of CPU on a quiet machine, and several times that on a
    loaded 4-core one; the cache behind the route only spaced those launches
    out. PowerShell remains the fallback where psutil is not installed. Either
    way callers go through the stale-while-revalidate cache.
    """
    try:
        import psutil
    except ImportError:
        psutil = None
    if psutil is not None:
        # CPU time is one cheap call per process. Memory is read only for the
        # eight that are shown: asking every process for it (hundreds on a
        # busy machine) cost seconds of CPU.
        ranked = []
        for p in psutil.process_iter(["name", "cpu_times"]):
            try:
                t = p.info.get("cpu_times")
                if t is None or p.pid == 0:    # pid 0 is idle time, not a program
                    continue
                ranked.append((float(t.user) + float(t.system), p))
            except (psutil.Error, OSError):
                continue
        ranked.sort(key=lambda r: r[0], reverse=True)
        rows = []
        for cpu_s, p in ranked[:8]:
            try:
                rss = p.memory_info().rss
            except (psutil.Error, OSError):
                rss = 0
            rows.append({"Name": p.info.get("name") or "",
                         "CPU_s": round(cpu_s, 1),
                         "MemMB": round(rss / 2**20, 1)})
        return rows
    proc_cmd = 'Get-Process | Sort-Object CPU -Descending | Select-Object -First 8 Name,@{N="CPU_s";E={[math]::Round($_.CPU,1)}},@{N="MemMB";E={[math]::Round($_.WorkingSet64/1MB,1)}} | ConvertTo-Json'
    proc_result = subprocess.run(['powershell', '-Command', proc_cmd], capture_output=True, text=True, timeout=10, creationflags=_POPEN_FLAGS)
    procs = json.loads(proc_result.stdout) if proc_result.stdout.strip() else []
    return [procs] if isinstance(procs, dict) else procs


@core_bp.route('/api/system')
def system_info():
    """Disk usage (live) and top processes (cached up to 15 s, with the time
    they were read in ``processes_as_of``)."""
    from agent_friday.services import swr_cache
    try:
        disks = _system_disks()
        procs, as_of = swr_cache.get("system.processes", _system_top_processes, fresh_for=15)
        return jsonify({"status": "ok", "disks": disks, "processes": procs,
                        "processes_as_of": datetime.fromtimestamp(as_of).isoformat(timespec="seconds")})
    except Exception as e:
        return api_error(e, "Couldn't read the system information", 200)


@core_bp.route('/api/system/network-status')
def system_network_status():
    """Connectivity state from the network monitor.

    Returns {status: online|degraded|offline|unknown, since, last_online,
    latency_ms, host, offline_auto_local, ollama_available, queued}. Drives the
    top-bar offline badge, the scene desaturation, and tells the UI whether
    local inference is available as a fallback.
    """
    state = _network_status()
    settings = _load_settings_raw()
    return jsonify({
        "status": "ok",
        "network": state,
        "offline_auto_local": bool(settings.get("offline_auto_local", True)),
        "ollama_available": _ollama_available(),
        "queued": len(_offline_queue_list()),
        "active_routing_mode": (_load_settings().get("model_routing") or {}).get("mode", "cloud_only"),
        # Background work paused because Friday is local-only (services/offline_quiet):
        # the page's offline badge names it, so a quiet panel reads as paused, not broken.
        "paused": _offline_paused(),
    })


def _offline_paused():
    try:
        from agent_friday.services import offline_quiet as _oq
        return _oq.paused()
    except Exception:
        return []


@core_bp.route('/api/system/offline-queue', methods=['GET', 'POST', 'DELETE'])
def system_offline_queue():
    """Inspect or manage the offline task queue.

    GET    → {items: [...], count}
    POST   → enqueue {kind, payload} (returns the entry)
    DELETE → ?id=<id> removes one; ?clear=1 empties the queue
    """
    if request.method == 'GET':
        items = _offline_queue_list()
        return jsonify({"status": "ok", "items": items, "count": len(items)})
    if request.method == 'POST':
        data = request.get_json(silent=True) or {}
        kind = (data.get("kind") or "").strip()
        if not kind:
            return jsonify({"status": "error", "message": "kind required"}), 400
        entry = _offline_queue_add(kind, data.get("payload") or {},
                                   dedupe_key=data.get("dedupe_key"))
        return jsonify({"status": "ok", "entry": entry})
    # DELETE
    if request.args.get("clear"):
        for e in _offline_queue_list():
            _offline_queue_remove(e.get("id"))
        return jsonify({"status": "ok", "items": []})
    qid = (request.args.get("id") or "").strip()
    if not qid:
        return jsonify({"status": "error", "message": "id or clear=1 required"}), 400
    ok = _offline_queue_remove(qid)
    return jsonify({"status": "ok" if ok else "not_found", "id": qid})


@core_bp.route('/api/system/offline-queue/flush', methods=['POST'])
def system_offline_queue_flush():
    """Manually replay the offline queue now (normally fired on reconnect)."""
    try:
        result = _flush_offline_queue(reason="manual")
        return jsonify({"status": "ok", **result})
    except Exception as e:
        traceback.print_exc()
        return api_error(e, "Couldn't flush the offline queue")


@core_bp.route('/api/countdowns')
def get_countdowns():
    """The owner's countdowns (services/countdowns.py): from their calendar,
    their commitments and their wiki, the top few in time order, each with
    when and why. ``?kind=personal`` narrows to birthdays and the like (the
    Family workspace); ``?limit=`` asks for more than the start screen's four.
    ``failed`` names any source that could not be read."""
    from agent_friday.services import countdowns as cds
    kind = (request.args.get("kind") or "").strip().lower() or None
    out = cds.countdowns(kind=kind, limit=request.args.get("limit") or cds.TOP)
    return jsonify({"status": "ok", **out})


# ═══════════════════════════════════════════════════════════════
#  JOB MANAGEMENT
# ═══════════════════════════════════════════════════════════════

@core_bp.route('/api/jobs/apply', methods=['POST'])
def apply_job():
    """Friday does not submit job applications. This says so plainly and
    never reports a submission; preparing materials is
    POST /api/pipeline/jobs/<job_id>/apply."""
    data = request.get_json(silent=True) or {}
    title = str(data.get('title') or 'this role')[:200]
    return jsonify({
        "status": "not_submitted", "submitted": False,
        "message": (f"Friday did not apply to {title} and does not submit "
                    f"applications. Submit it yourself on the employer's site; "
                    f"Friday can prepare a tailored CV and cover letter first."),
    })


# ═══════════════════════════════════════════════════════════════
#  DRAFTING / COMPOSITION (placeholder)
# ═══════════════════════════════════════════════════════════════

@core_bp.route('/api/email/draft', methods=['POST'])
def draft_email():
    """Draft a Gmail reply (placeholder)."""
    return jsonify({"status": "placeholder", "draft": "Email drafting coming in Phase C"})


@core_bp.route('/api/onboarding/copy')
def api_onboarding_copy():
    """The onboarding words, so the app wizard renders the SAME ones the
    terminal wizard does.

    There were three onboarding surfaces and they disagreed with each other
    about where secrets go and what Friday can promise. The terminal wizard
    told every user "your private information never leaves your device" while
    writing model_routing.mode: cloud_only. Duplicated copy is how that
    happened, so there is now one module (services/onboarding_copy.py), one set
    of tests holding its promises to the behaviour that keeps them, and this
    endpoint so the browser cannot fork it.
    """
    from agent_friday.services import onboarding_copy as oc
    return jsonify({"status": "ok", "screens": oc.all_screens()})


@core_bp.route('/api/onboarding/acks', methods=['GET', 'POST'])
def api_onboarding_acks():
    """Local acknowledgement flags. Never transmitted anywhere."""
    import json as _json
    path = core.FRIDAY_DIR / "onboarding.json"
    try:
        state = _json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(state, dict):
            state = {}
    except Exception:
        state = {}
    if request.method == 'GET':
        return jsonify({"status": "ok", "acks": state})

    data = request.get_json(silent=True) or {}
    from datetime import datetime, timezone
    for k in ("collects_ack", "cloud_ack", "third_party_ack", "vault_skipped", "keys_unprotected"):
        if k in data:
            state[k] = bool(data[k])
    if data.get("vault_skipped") is True or data.get("keys_unprotected") is True:
        # A21: setup asked and the owner chose not to lock the saved keys: no card later. Only
        # during setup, and never over a decision already made.
        try:
            from agent_friday.services import keystore_offer as _ko
            _ko.record_skip_during_setup("setup")
        except Exception:
            pass
    if data.get("updates_choice") in ("on", "off"):
        state["updates_choice"] = data["updates_choice"]
    if data.get("call_mode_choice") in ("automatic", "ask", "off"):
        # The choice is the setting: recorded here for the wizard's "what is
        # unanswered" and written to settings, where call_watch reads it.
        state["call_mode_choice"] = data["call_mode_choice"]
        try:
            core._save_settings({"call_mode": data["call_mode_choice"]})
        except Exception as e:
            return api_error(e, "Couldn't save the call mode")
    state["updated"] = datetime.now(timezone.utc).isoformat()
    try:
        core.FRIDAY_DIR.mkdir(parents=True, exist_ok=True)
        tmp = path.with_name(path.name + ".tmp")
        tmp.write_text(_json.dumps(state, indent=2), encoding="utf-8")
        os.replace(tmp, path)
    except Exception as e:
        return api_error(e, "Couldn't save the onboarding state")
    return jsonify({"status": "ok", "acks": state})


@core_bp.route('/api/setup/status')
def api_setup_status():
    initialized = _is_existing_install()
    # Auto-stamp the marker so future checks are instant
    if initialized and not _SETUP_MARKER.exists():
        try:
            _SETUP_MARKER.parent.mkdir(parents=True, exist_ok=True)
            _SETUP_MARKER.write_text(datetime.now().isoformat(), encoding='utf-8')
        except Exception:
            pass
    return jsonify({"initialized": initialized})


@core_bp.route('/api/setup/skip', methods=['GET', 'POST'])
def api_setup_skip():
    """Permanently mark setup complete — for existing installs that predate the wizard."""
    try:
        _SETUP_MARKER.parent.mkdir(parents=True, exist_ok=True)
        _SETUP_MARKER.write_text(datetime.now().isoformat(), encoding='utf-8')
    except Exception as e:
        return api_error(e, "Couldn't skip setup")
    return jsonify({"status": "ok"})


@core_bp.route('/api/setup/complete', methods=['POST'])
def api_setup_complete():
    """Persist first-run choices and mark setup complete.

    Accepts the classic fields (agent_name, *_model, tts_voice, ...), the
    onboarding payload (distribution, providers, capability_routing) and the
    consent screen's routing_mode. The work is services/setup_complete.py,
    shared with the setup chat so both surfaces complete setup the same way:
    keys encrypted in the credential store, never settings.json; the routing
    mode merged into model_routing; personality.json written only here.
    """
    data = request.get_json(silent=True) or {}
    from agent_friday.services.setup_complete import complete_setup
    from agent_friday.services import screen_click as _screen_click_sc
    # A routing answer counts as the owner's setup choice only from a click on this page.
    _via = 'setup' if _screen_click_sc.screen_session(request) else 'unverified'
    try:
        return jsonify(complete_setup(data, routing_via=_via))
    except Exception as e:
        return api_error(e, "Couldn't finish setup")


# ── Agent Settings endpoints ──────────────────────────────────
#: Settings whose value must come from a fixed set, with the set. An
#: out-of-range value here is not a harmless typo: `voice_engine` and
#: `local_voice_tts_engine` are both read with `or <default>` fallbacks at the
#: consumption site, so an unrecognised string silently resolves to something
#: other than what was written -- a control that reports success and does
#: something else. Rejecting the write is how the setting keeps its meaning.
_VOICE_ENUMS = {
    "voice_engine": ("local", "local-gpu", "gemini", "openai", "auto"),
    "local_voice_tts_engine": ("piper", "kokoro"),
    # Clean-sheet §8.1: per-stage GPU policy, read by voice_manifest.
    "voice_ear_gpu": ("never", "preferred", "if_free", "required"),
    "voice_mouth_gpu": ("never", "preferred", "if_free", "required"),
    # The voice front (local voice spec §6).
    "voice_front_model": ("auto", "ternary-bonsai:1.7b", "qwen3-4b-instruct-2507", "qwen3-1.7b"),
    "voice_tool_routing": ("laya", "model"),
    "voice_live_reflex": ("off", "shadow", "on"),
    "voice_live_reduce_local_model": ("off", "seat_if_up"),
    "voice_brain_during_calls": ("auto", "parked", "resident"),
    "voice_async_routing": ("local_only", "follow_model_routing"),
    # Not a voice key, but the same rule: an unknown value would silently
    # resolve to automatic, which is not what was written.
    "call_mode": ("automatic", "ask", "off"),
    # Typed chat: who picks the tool (services/chat_tool_routing). Same rule. Turning it up
    # (model -> shadow -> laya) also takes the owner's press: see owner_action 'chat_tool_routing'.
    "chat_tool_routing": ("laya", "shadow", "model"),
}


def _is_cloud_voice_engine(val):
    """True for a registered cloud voice provider, bare ("elevenlabs") or
    prefixed ("cloud:elevenlabs"): the values cloud_voice.resolve_provider
    reads. Whether the provider is usable is decided there, not at the write."""
    if not isinstance(val, str):
        return False
    name = val.strip().lower()
    if name.startswith("cloud:"):
        name = name.split(":", 1)[1].strip()
    try:
        from agent_friday.services import cloud_voice
        return name in cloud_voice.PROVIDERS
    except Exception:
        return False


def _check_voice_enums(new_settings):
    """Return an error dict when a voice enum is written out of range, else None.

    Availability is deliberately NOT checked here. A user may select an engine
    that cannot run right now; the settings UI greys it with a reason and the
    engine refuses at load with an actionable code. Refusing the *write* would
    stop someone configuring a machine before installing on it.
    """
    for key, allowed in _VOICE_ENUMS.items():
        if key not in new_settings:
            continue
        val = new_settings.get(key)
        if key == "voice_engine" and _is_cloud_voice_engine(val):
            continue
        if not isinstance(val, str) or val.strip().lower() not in allowed:
            return {"status": "error",
                    "message": ("%s must be one of: %s (got %r)"
                                % (key, ", ".join(allowed), val))}
    return None


def _check_cloud_voice_switch(new_settings):
    """A settings write that would move `voice_engine` from local to cloud voice
    (Gemini) is not applied: it raises the question "just this call, or always?"
    (services/local_voice_readiness.ask_cloud_switch) and answers 409
    `needs_choice`; local-only mode answers 409 `refused` with its reason. None
    when the write is not that switch. Cloud synthesis providers are a different
    mode (the reply text only) and keep their own disclosure."""
    try:
        from agent_friday.services import local_voice_readiness as _lvr_g
        return _lvr_g.gate_settings_write(new_settings)
    except Exception:
        # Fail CLOSED: a gate that cannot run must not let voice move to the cloud unasked.
        from agent_friday.services.voice_engines import is_cloud
        if isinstance(new_settings, dict) and is_cloud(new_settings.get("voice_engine")):
            return {"http": 409, "body": {"status": "error",
                                          "message": "Cloud voice could not be asked about just now, so nothing "
                                                     "was changed. Try again in Settings, Voice."}}
        return None


def _check_background_idle_minutes(new_settings):
    """`background_idle_minutes` is a whole number of minutes in the range the
    Local AI queue accepts (services/background_gate). An error dict, or None.
    A value outside it would be clamped silently at the reader, so the row
    would report one wait and the queue apply another."""
    if "background_idle_minutes" not in new_settings:
        return None
    from agent_friday.services import background_gate as _bg
    val = new_settings.get("background_idle_minutes")
    ok = (isinstance(val, int) and not isinstance(val, bool)
          and _bg.MIN_IDLE_MINUTES <= val <= _bg.MAX_IDLE_MINUTES)
    if ok:
        return None
    return {"status": "error",
            "message": ("background_idle_minutes must be a whole number of "
                        "minutes from %d to %d (got %r)"
                        % (_bg.MIN_IDLE_MINUTES, _bg.MAX_IDLE_MINUTES, val))}


def _check_podcast_length(new_settings):
    """`podcasts.length` maps known shows to known lengths (podcast_engine
    LENGTH_SHOWS, LENGTHS). An error dict, or None. An unknown value would be
    read back as the recommended length, so the row would show one length
    and the episodes run another."""
    pod = (new_settings or {}).get("podcasts")
    if not isinstance(pod, dict) or "length" not in pod:
        return None
    from agent_friday.services import podcast_engine as _pe
    val = pod.get("length")
    bad = (not isinstance(val, dict)
           or any(k not in _pe.LENGTH_SHOWS or v not in _pe.LENGTHS for k, v in val.items()))
    if not bad:
        return None
    return {"status": "error",
            "message": ("podcasts.length maps a show (%s) to a length (%s); got %r"
                        % (", ".join(_pe.LENGTH_SHOWS), ", ".join(_pe.LENGTHS), val))}


def _check_dismissed_countdowns(new_settings):
    """`dismissed_countdowns` maps a countdown id to the epoch seconds when it passes (the start screen's hide
    control writes it). Anything else would be read as nothing hidden, so a hidden countdown would come back.
    An error dict, or None."""
    if "dismissed_countdowns" not in (new_settings or {}):
        return None
    val = new_settings["dismissed_countdowns"]
    ok = isinstance(val, dict) and len(val) <= 500 and all(
        isinstance(k, str) and 0 < len(k) <= 300 and isinstance(v, (int, float)) and not isinstance(v, bool)
        and math.isfinite(v) and v >= 0                 # Infinity/NaN would make the settings answer unparseable
        for k, v in val.items())
    if ok:
        return None
    return {"status": "error", "message": "dismissed_countdowns maps a countdown id to the time it passes, in seconds"}


def _check_interruption_settings(new_settings):
    """The interruption budget is a whole number from 0 (no limit) to 60, and quiet hours are two
    HH:MM times. A bad value would be read as the default, so the row would say one thing and the
    policy do another (services/interruption_policy). An error dict, or None."""
    if "interruption_budget_per_hour" in new_settings:
        v = new_settings.get("interruption_budget_per_hour")
        if isinstance(v, bool) or not isinstance(v, int) or not 0 <= v <= 60:
            return {"status": "error",
                    "message": ("interruption_budget_per_hour must be a whole number from 0 "
                                "(no limit) to 60 (got %r)" % (v,))}
    for key in ("quiet_hours_start", "quiet_hours_end"):
        if key in new_settings:
            v = new_settings.get(key)
            ok = False
            if isinstance(v, str) and len(v) == 5 and v[2] == ":" and v[:2].isdigit() and v[3:].isdigit():
                ok = int(v[:2]) <= 23 and int(v[3:]) <= 59
            if not ok:
                return {"status": "error",
                        "message": "%s must be a time like 22:00 (got %r)" % (key, v)}
    for key in ("quiet_hours_enabled", "honour_focus_assist"):
        if key in new_settings and not isinstance(new_settings.get(key), bool):
            return {"status": "error", "message": "%s must be true or false" % key}
    return None


def _check_local_only_seats(new_settings):
    """Refuse a cloud model on a seat declared local-only. 400, or None.

    NOT a revival of `_check_local_model_seat_gate` below, which is a deliberate
    no-op: that one refused a user's chosen model for failing a homegrown quality
    eval. This is a coherence rule with a much narrower reach -- a seat that
    exists specifically so a body of private text never leaves the machine cannot
    be aimed off the machine.

    Example: the Memory keeper seat, whose description reads "Local only", set
    to a cloud model. Nothing leaks (the runtime refuses before any call), but
    the feature is silently off and the UI offered the choice.
    """
    try:
        from agent_friday.services.seat_policy import local_only_violations
        bad = local_only_violations((new_settings or {}).get("capability_routing"))
    except Exception:
        return None                      # never block a save on our own bug
    if not bad:
        return None
    first = bad[0]
    return {
        "status": "error",
        "error": "local_only_seat",
        "detail": first["why"],
        "message": first["why"],
        "seats": bad,
    }


def _check_local_model_seat_gate(new_settings):
    """No-op. The seat gate is REMOVED (maintainer decision).

    This used to reject a `model_routing.local_model` save on two counts: a
    failed structural conformance gate, and a failed-or-missing honesty
    battery record. Both refused the save outright, so a model the user had
    explicitly chosen could not take the seat — and an ungated model was
    refused simply for never having been measured.

    That is the roadblock. Gating a user-selected model behind a homegrown
    eval is not standard practice, and the structural failures it fired on
    turned out to be a harness problem, not a model one: the same models
    scored 1/10 and 0/10 under the broken harness and 10/10 once it was
    fixed. The honesty record it refused `gemma4:26b` on contained eleven
    timeouts and one HTTP error — eleven empty answers, no model output at
    all.

    Kept as a function returning None so the call site and its tests stay
    honest about the fact that nothing is checked here any more, rather than
    the call quietly disappearing.
    """
    return None


@core_bp.route('/api/capabilities/state', methods=['GET'])
def api_capabilities_state():
    """The live capability picture the model reads every turn, for any UI or
    health surface that wants the same truth (services/capability_state.py).
    Absent and unconfigured are distinct, and unconfigured names its key."""
    try:
        from agent_friday.services import capability_state as _cs
        try:
            federation = _cs.federation_as_dicts()
        except Exception as fed_err:  # noqa: BLE001 - the six federation rows failing must not take the other capabilities with them
            import logging as _lg
            _lg.getLogger("friday.capabilities").warning("federation capability rows failed: %s", fed_err)
            federation = []
        return jsonify({"status": "ok", "capabilities": _cs.as_dicts(),
                        "federation": federation,
                        "states": list(_cs.STATES), "health_states": list(_cs.HEALTH_STATES),
                        "groups": list(_cs.GROUPS)})
    except Exception as e:
        return api_error(e, "Couldn't load the capabilities", key="error")


_LOCAL_SEAT_PROVIDERS = frozenset({"ollama-local", "llama-cpp-local", "arbiter-local",
                                   "local", "local-comfyui"})


def _check_seat_installed(new_settings):
    """Refuse to bind a LOCAL seat to a model that is not on this machine.

    This is not the removed conformance gate above: it asks nothing about
    quality, only whether the weights exist. Without it, the picker can write
    `capability_routing.reasoning = gemma4:12b` on a machine that does not
    have it, the save returns 200, the UI announces success, and
    `local_seats.resolve()` substitutes another model at INFO in a log nobody
    reads. A seat change that cannot
    be served must fail here, out loud, naming what is missing and what is
    installed -- not succeed on paper and be quietly rewritten at dispatch.

    Returns an error dict (HTTP 400 at the call site) or None. When the
    installed list cannot be read at all (daemon down AND an empty store)
    the save is allowed: refusing on an unknown would lock the user out of a
    control that may be perfectly valid.
    """
    if not isinstance(new_settings, dict):
        return None
    wanted = []
    cr = new_settings.get("capability_routing")
    if isinstance(cr, dict):
        for cap, entry in cr.items():
            if not isinstance(entry, dict):
                continue
            model = str(entry.get("model") or "").strip()
            prov = str(entry.get("provider") or "").strip().lower()
            if not model:
                continue
            # A WRITE THAT OMITS `provider` USED TO SKIP THIS CHECK ENTIRELY.
            #
            # The gate only fired when the caller DECLARED a local provider, so a
            # seat write with no provider sailed straight through and a local
            # model with no weights on this machine was accepted with 200 -- the
            # exact "succeeds on paper, quietly rewritten at dispatch" failure
            # this function exists to prevent, reachable by simply not saying who
            # serves the model.
            #
            # And the UI does exactly that: model-catalog entries carry
            # `provider` (singular) while index.html reads `m.providers`
            # (plural), so `provider` arrives undefined and JSON.stringify drops
            # the key; a seat bound to `gemma4:definitely-not-installed-9z`
            # would otherwise get a cheerful 200.
            #
            # So infer locality when it was not declared. A gateway id always
            # contains '/' (anthropic/claude-opus-5.5) and is never local;
            # excluding those first stops a cloud model being asked to prove it
            # is installed.
            if not prov and "/" not in model:
                try:
                    from agent_friday.routing.model_router import provider_family
                    if provider_family(model) == "local":
                        prov = "local"
                except Exception:
                    pass
            if prov in _LOCAL_SEAT_PROVIDERS:
                wanted.append((f"capability_routing.{cap}", model, prov))
    mr = new_settings.get("model_routing")
    if isinstance(mr, dict) and str(mr.get("local_model") or "").strip():
        wanted.append(("model_routing.local_model",
                       str(mr["local_model"]).strip(), "local"))
    if not wanted:
        return None
    try:
        from agent_friday.services import local_seats
        installed = sorted({n for n, _ in local_seats.installed(force=True)})
    except Exception:
        installed = []
    # A COLD seat (Qwen 4, Bonsai 2.5) is on disk with its engine but has no
    # server until the Arbiter leases it, so `local_seats.installed()` never
    # lists it and every pick of one was refused as "not installed" (12-09).
    # It is installed; what can still stop it is memory, said as memory.
    from agent_friday.services import seat_fit
    cold = seat_fit.cold_seats()
    if not installed and not cold:
        return None
    running = set(installed)            # served now: it already fits
    installed = sorted(running | set(cold))
    from agent_friday.services.local_only_guard import is_cloud_model_tag
    for key, model, prov in wanted:
        # A cloud-relayed tag is not a local model: the installed check does
        # not apply (seat_policy covers it under local-only).
        if is_cloud_model_tag(model):
            continue
        if model in installed:
            short = (seat_fit.shortfall(model)
                     if model in cold and model not in running else None)
            if short:
                return {
                    "status": "error",
                    "error": "seat_does_not_fit",
                    "key": key, "model": model, "provider": prov,
                    "resource": short["resource"],
                    "need_mib": short["need_mib"], "have_mib": short["have_mib"],
                    "detail": short["detail"],
                }
            continue
        return {
            "status": "error",
            "error": "seat_not_installed",
            "key": key, "model": model, "provider": prov,
            "installed": installed,
            "detail": (f"{model} is not installed on this machine, so it cannot "
                       f"take the {key.split('.')[-1]} seat. Installed local "
                       f"models: {', '.join(installed)}. Pull it first (for "
                       f"example `ollama pull {model}`) or pick one of the "
                       f"installed models. Nothing was changed."),
        }
    return None


@core_bp.route('/api/settings/changes', methods=['GET'])
def api_setting_changes():
    """Who last changed a Settings row and when (the provenance line), newest first. The values it
    snapshotted for Undo stay server-side."""
    from agent_friday.services import setting_proposals
    try:
        limit = max(1, min(50, int(request.args.get('limit') or 20)))
    except (TypeError, ValueError):
        limit = 20
    return jsonify({"status": "ok", "changes": setting_proposals.changes(
        str(request.args.get('path') or '').strip(), limit)})


@core_bp.route('/api/settings/changes/<change_id>/undo', methods=['POST'])
def api_setting_change_undo(change_id):
    """The owner's own Undo of a Friday-proposed change (30 days; only the newest change of a row). Undoing a change
    that turned a power off would turn it back on: that needs the owner's press on Friday's page on this PC (PF-28)."""
    from agent_friday.services import setting_proposals
    if setting_proposals.undo_needs_press(change_id):
        from agent_friday.core import _is_local_request
        from agent_friday.services import screen_click
        if not (_is_local_request() and screen_click.screen_session(request)):
            return jsonify({"status": "refused", "error": "desk_proof_required",
                            "text": "Turning this back on needs your press on Friday's page on this PC."}), 403
    res = setting_proposals.undo(change_id=change_id)
    return jsonify({"status": "ok" if res["ok"] else "refused", **res}), (200 if res["ok"] else 409)


def _effective_guarded(settings):
    """What each guarded setting is IN EFFECT (the narrower of settings.json and the owner's recorded
    click), for the Settings page to show instead of the file's bare word. Never raises."""
    try:
        from agent_friday.services import guarded_settings as _gs
        return {k: _gs.effective(k, (settings or {}).get(k), block=True) for k in _gs.GUARDED}
    except Exception:
        return {}


@core_bp.route('/api/settings', methods=['GET', 'POST'])
def api_settings():
    """GET: return current agent settings + personality.
    POST: merge new values into ~/.friday/settings.json and (optionally) save personality.
    """
    if request.method == 'GET':
        _cur = _load_settings()
        return jsonify({
            "status": "ok",
            "settings": _cur,
            "effective": _effective_guarded(_cur),
            "personality": _load_agent_personality(),
            "default_personality": DEFAULT_AGENT_PERSONALITY,
        })
    try:
        data = request.get_json(silent=True) or {}
        new_settings = data.get('settings') or {}
        if isinstance(new_settings, dict) and 'meeting_archive' in new_settings:
            # Whether meetings are searchable is chosen only at /api/meetings/archive (on, from the
            # Friday window); the generic settings write is not a way to say yes for the owner.
            new_settings = {k: v for k, v in new_settings.items() if k != 'meeting_archive'}
        if isinstance(new_settings, dict) and 'ledger_archive_after_days' in new_settings:
            # How long the action record stays live (A22) is changed only at
            # /api/ledger/retention, on this PC, by a press, with a receipt.
            new_settings = {k: v for k, v in new_settings.items() if k != 'ledger_archive_after_days'}
        if isinstance(new_settings, dict) and ('voice_engine_choice' in new_settings
                                               or 'voice_switch_back' in new_settings):
            # The record of a cloud voice choice and its switch-back offer are written only by the
            # question and its answer (services/local_voice_readiness), never by a settings write.
            new_settings = {k: v for k, v in new_settings.items()
                            if k not in ('voice_engine_choice', 'voice_switch_back')}
        if isinstance(new_settings, dict) and (bool(new_settings.get('computer_control_enabled'))
                                               or 'approvals_policy' in new_settings):
            # Turning Computer Control on (Friday could then press a card on this PC's screen) and
            # changing which kinds of action wait for approval are approvals in their own right:
            # a press on this PC's own screen (services/desk_press), never a write from elsewhere.
            from agent_friday.services import screen_click as _screen_click_ap
            _refused_ap = _screen_click_ap.press_refusal(
                request, "Change this with a press in Settings, on the computer Friday runs on.")
            if _refused_ap is not None:
                return _refused_ap

        # Laya's safe writes widen only on the owner's own click on this server's page: a
        # same-origin browser request that carries the page's rotating token (the check the
        # Library's pick-folders route uses). A body that merely says owner_action is refused.
        _sw_owner = False
        if data.get('owner_action') == 'laya_safe_writes':
            from agent_friday.services import screen_click as _screen_click
            if not _screen_click.screen_session(request):
                return jsonify({"status": "denied",
                                "error": "this setting changes only from the Settings page"}), 403
            _sw_owner = True

        # Who picks the tool for a typed turn turns up the same way (D1/L2): the Settings > Laya control's own
        # press on this page. A body that merely says owner_action is refused; turning it down needs nothing.
        _ctr_owner = False
        if data.get('owner_action') == 'chat_tool_routing':
            from agent_friday.services import screen_click as _screen_click_ctr
            if not _screen_click_ctr.screen_session(request):
                return jsonify({"status": "denied",
                                "error": "this setting turns up only from the Settings page"}), 403
            _ctr_owner = True

        # Who may approve out loud in a room loosens the same way: the Settings > Voice
        # control's own click on this page. A body that merely says owner_action is refused.
        _room_owner = False
        if data.get('owner_action') == 'room_approvals':
            from agent_friday.services import screen_click as _screen_click_ra
            if not _screen_click_ra.screen_session(request):
                return jsonify({"status": "denied",
                                "error": "this setting changes only from the Settings page"}), 403
            _room_owner = True

        # What the household TV may remember widens the same way: the Settings > Privacy control's own
        # click on this page (services/tv_memory_access, TV-P1). A body that merely says owner_action is refused
        # (test_tv_memory_controls.py::test_the_settings_route_needs_the_click_for_the_owner_action).
        _tvm_owner = False
        if data.get('owner_action') == 'tv_memory_access':
            from agent_friday.services import screen_click as _screen_click_tvm
            if not _screen_click_tvm.screen_session(request):
                return jsonify({"status": "denied",
                                "error": "this setting changes only from the Settings page"}), 403
            _tvm_owner = True

        # FR-1 (toolcall-integrity-v5): a local model may only take Friday's
        # tool-using seat if it passes the structural conformance gate — see
        # services/model_seat_gate.py. Runs once per model (cached after);
        # a model that has never been gated is gated now, synchronously,
        # before the seat change is persisted. A red model is rejected, not
        # silently substituted — the recommendation is surfaced, the choice
        # stays the user's.
        seat_error = _check_local_model_seat_gate(new_settings)
        if seat_error is not None:
            return jsonify(seat_error), 400

        local_only_error = _check_local_only_seats(new_settings)
        if local_only_error is not None:
            return jsonify(local_only_error), 400

        installed_error = _check_seat_installed(new_settings)
        if installed_error is not None:
            return jsonify(installed_error), 400

        enum_error = _check_voice_enums(new_settings)
        if enum_error is not None:
            return jsonify(enum_error), 400

        # Moving voice from local to the cloud is never a silent write: it becomes the question
        # "just this call, or always?" (and local-only mode refuses it, with its reason).
        cloud_gate = _check_cloud_voice_switch(new_settings)
        if cloud_gate is not None:
            return jsonify(cloud_gate["body"]), cloud_gate["http"]

        idle_error = _check_background_idle_minutes(new_settings)
        if idle_error is not None:
            return jsonify(idle_error), 400

        podcast_error = _check_podcast_length(new_settings)
        if podcast_error is not None:
            return jsonify(podcast_error), 400

        interrupt_error = _check_interruption_settings(new_settings)
        if interrupt_error is not None:
            return jsonify(interrupt_error), 400

        countdown_error = _check_dismissed_countdowns(new_settings)
        if countdown_error is not None:
            return jsonify(countdown_error), 400

        from agent_friday.services import owner_choices as _oc
        choice_error = _oc.validate(new_settings)
        if choice_error is not None:
            return jsonify(choice_error), 400

        # Persist only the caller's delta — _save_settings re-merges with the
        # on-disk file. Spreading _load_settings() in here would risk persisting
        # the non-persistent offline routing overlay (mode=local_only).
        # Only the owner's own mode controls say so; anything else that
        # carries a mode keeps the current one (core._save_settings).
        # The mode control's own click on this page records HOW the mode was chosen: only a
        # verified click (same-origin, the page's session token) is "settings", and only that
        # makes a choice of cloud only count as consent (privacy/cloud_consent.py). A body that
        # merely says owner_action still moves the mode, as before, but is "unverified".
        # Only the Settings > Models control says routing_surface 'settings_models'; other mode
        # buttons (the chat's offer after a local-only refusal) move the mode but are not the
        # Settings choice the owner ruled is consent.
        _routing_owner = data.get('owner_action') == 'routing_mode'
        _routing_via = ''
        if _routing_owner:
            from agent_friday.services import screen_click as _screen_click_rm
            _routing_via = ('settings' if (data.get('routing_surface') == 'settings_models'
                                           and _screen_click_rm.screen_session(request))
                            else 'unverified')
        # Ruling 12: a write that turns off the record on says which services keep
        # their own records (the on-screen switches confirm first; this is not blocked).
        _off_before = None
        if isinstance(new_settings, dict) and new_settings.get('off_record'):
            try:
                _off_before = dict(_load_settings() or {})
            except Exception:
                _off_before = {}
        merged = _save_settings(
            new_settings,
            owner_routing_change=_routing_owner,
            owner_safe_writes_change=_sw_owner,
            routing_change_via=_routing_via,
            owner_room_approvals_change=_room_owner,
            owner_tv_memory_change=_tvm_owner,
            owner_chat_routing_change=_ctr_owner)
        if isinstance(new_settings, dict) and 'voice_engine' in new_settings:
            try:
                from agent_friday.services import local_voice_readiness as _lvr_w
                _lvr_w.note_engine_written(new_settings.get('voice_engine'))
            except Exception:
                pass

        # A seat change must reach the PLAN, not just dispatch.
        #
        # A plan computed once at boot and never again means choosing a model
        # in the UI changes what answers while the residency plan keeps
        # describing the old seat. Everything that reads the plan — the pause
        # forecaster above all — then reasons about a model that is not
        # serving anyone, and a "cold model" warning appears before every
        # message for a model that is warm.
        #
        # The plan is recomputed, but capability_routing is deliberately NOT
        # rebound from it: the user's selection is the input here, and a save
        # that quietly rewrote their choice back to whatever fits would be the
        # same silent-override defect wearing different clothes. Where the choice
        # cannot be seated the plan records a refusal with its reason, which
        # /api/residency/status and Settings -> Models both surface.
        if any(k in (new_settings or {}) for k in
               ('capability_routing', 'orchestrator_model', 'subagent_model')):
            def _replan_after_seat_change():
                try:
                    from agent_friday.services.residency_arbiter import get_arbiter
                    from agent_friday.services import residency_catalog as _rc
                    from agent_friday.services import seat_binding as _sb
                    arb = get_arbiter()
                    if arb is None:
                        return
                    arb.entries = _rc.installed_entries(arb.profile)
                    plan = arb.compute_plan(_sb.overrides_from_settings(merged))
                    seats = {r: (v or {}).get('model_id')
                             for r, v in (plan.get('seats') or {}).items()}
                    print('  [RESIDENCY] replanned after a seat change: %s' % seats)
                    for f in (plan.get('refusals') or []):
                        print('  [RESIDENCY] cannot seat %s: %s'
                              % (f.get('role'), f.get('explanation')))
                except Exception as _e:
                    print('  [RESIDENCY] replan after seat change failed: %s' % _e)

            import threading
            threading.Thread(target=_replan_after_seat_change, daemon=True,
                             name='residency-replan').start()
        personality = data.get('personality')
        if personality is not None:
            # Settings edits use the same canonical file, validation and version
            # history as the personality API and the next prompt's reader.
            if not isinstance(personality, str):
                return jsonify({"status": "error",
                                "message": "personality must be a string"}), 400
            from agent_friday.services import soul
            saved = soul.save_soul(personality)
            if not saved.get("ok"):
                return jsonify(public_result({
                    "status": "error",
                    "message": saved.get("error") or "Couldn't save the personality",
                }, "Couldn't save the personality")), 400
        _out = {
            "status": "ok",
            "settings": merged,
            "effective": _effective_guarded(merged),
            "personality": _load_agent_personality(),
        }
        if _off_before is not None:
            try:
                from agent_friday.services import off_record_external as _ore
                _said = _ore.reply(_off_before, merged)
                if _said:
                    _out["off_record_external"] = _said
            except Exception:
                pass
        return jsonify(_out)
    except Exception as e:
        traceback.print_exc()
        return api_error(e, "Couldn't save the settings")


# ── MCP server management API ────────────────────────────────────────────────
@core_bp.route('/api/mcp/status', methods=['GET'])
def api_mcp_status():
    """Live status of every configured MCP server + its discovered tools."""
    # Read the manager off the live module, never `from ... import _MCP_MANAGER`:
    # that binds the value at import time, which is None because _mcp_boot()
    # runs later. Importing it by value made this endpoint report
    # "available: false, 0 tools" for the life of the process while ~99 tools
    # were in fact registered - a working subsystem reporting itself dead.
    import agent_friday.services.agent as _agent_svc
    _MCP_MANAGER = _agent_svc._MCP_MANAGER
    if _MCP_MANAGER is None:
        return jsonify({"status": "ok", "available": False, "servers": {}})
    try:
        servers = _MCP_MANAGER.status()
        # F9: a server extension security disabled reports a live handshake
        # status of plain 'disabled' with no reason -- overlay the real cause
        # (from gate_mcp_config's registry) so this endpoint agrees with
        # /api/connectors instead of leaving the block illegible.
        try:
            from agent_friday.services.extension_security import get_blocked_reason
            for name, info in servers.items():
                reason = get_blocked_reason(name)
                if reason and isinstance(info, dict):
                    info["status"] = "blocked_by_policy"
                    info["security_note"] = reason
        except Exception:
            pass
        try:
            # BD-07, A30: tools withheld for want of a manifest, each with the reason.
            from agent_friday.governance import tool_manifests as _tm
            for name, missing in _tm.unavailable().items():
                if missing and isinstance(servers.get(name), dict):
                    servers[name]["unavailable_tools"] = missing
                    servers[name]["manifest_note"] = (
                        "%d tool(s) not offered: %s" % (len(missing), sorted(set(missing.values()))[0]))
        except Exception:
            pass
        return jsonify({
            "status": "ok",
            "available": True,
            "servers": servers,
            "registered_tools": sorted(_agent_svc._MCP_TOOL_MAP.keys()),
        })
    except Exception as e:
        traceback.print_exc()
        return api_error(e, "Couldn't load the MCP status")


@core_bp.route('/api/mcp/servers', methods=['GET', 'POST'])
def api_mcp_servers():
    """GET: the raw mcp_servers.json config.
    POST: replace it ({"servers": {...}}) and hot-reload the manager."""
    if request.method == 'GET':
        return jsonify({"status": "ok", "config": _load_mcp_servers()})
    # A server entry is a command this PC runs as the owner (it could even open Friday's own
    # page in a browser here and press a card): a press on this PC's own screen.
    from agent_friday.services import screen_click as _screen_click_mcp
    _refused_mcp = _screen_click_mcp.press_refusal(
        request, "Change Friday's connectors with a press in Settings, on the computer Friday runs on.")
    if _refused_mcp is not None:
        return _refused_mcp
    try:
        data = request.get_json(silent=True) or {}
        cfg = data.get("config") or data
        if "servers" not in cfg:
            cfg = {"servers": cfg.get("servers", {})}
        if not isinstance(cfg.get("servers"), dict):
            return jsonify({"status": "error",
                            "message": "config.servers must be an object"}), 400
        _save_mcp_servers(cfg)
        reload_result = _mcp_reload()
        return jsonify({"status": "ok", "config": cfg, "reload": reload_result})
    except Exception as e:
        traceback.print_exc()
        return api_error(e, "Couldn't update the MCP servers")


@core_bp.route('/api/mcp/hosts', methods=['GET'])
def api_mcp_hosts():
    """The remote add-on server hosts Friday may reach (governance/mcp_hosts), without
    addresses' paths or any keys: host, who allowed it, when, for which server."""
    from agent_friday.governance import mcp_hosts
    rows = [{"host": mcp_hosts.display(k), "key": k, "made_by": v.get("made_by"),
             "made_at": v.get("made_at"), "server": v.get("server"), "verified": v.get("verified")}
            for k, v in sorted(mcp_hosts.all_hosts().items())]
    return jsonify({"status": "ok", "hosts": rows})


@core_bp.route('/api/mcp/hosts/remove', methods=['POST'])
def api_mcp_hosts_remove():
    """Take a host off the list: the owner's press on Friday's page only."""
    from agent_friday.governance import mcp_hosts
    from agent_friday.services import screen_click as _sc
    if not _sc.screen_session(request):
        return jsonify({"status": "error", "message": "Nothing was changed: only your press "
                        "on Friday's own page can change the add-on server host list."}), 403
    key = str((request.get_json(silent=True) or {}).get("host") or "").strip()
    if not key:
        return jsonify({"status": "error", "message": "Say which host to remove."}), 400
    try:
        removed = mcp_hosts.remove(key, made_by="owner:ui")
    except mcp_hosts.HostRefused:
        return jsonify({"status": "error", "message": "Nothing was changed: the add-on server host "
                        "list could not be read."}), 409
    return jsonify({"status": "ok", "removed": bool(removed),
                    "message": ("Friday will not reach %s any more." % mcp_hosts.display(key))
                    if removed else "That host was not on the list."})


@core_bp.route('/api/mcp/restart', methods=['POST'])
def api_mcp_restart():
    """Restart a single MCP server and re-register its tools."""
    import agent_friday.services.agent as _agent_svc  # live module state
    _MCP_MANAGER = _agent_svc._MCP_MANAGER
    if _MCP_MANAGER is None:
        return jsonify({"status": "error", "message": "MCP unavailable"}), 503
    try:
        data = request.get_json(silent=True) or {}
        name = (data.get("name") or "").strip()
        if not name:
            return jsonify({"status": "error", "message": "name required"}), 400
        _mcp_unregister_server_tools(name)
        from agent_friday.services import screen_click as _sc
        # Asking again about a host the owner declined takes the owner's press on screen.
        ok = _MCP_MANAGER.restart(name, on_ready=_mcp_register_server_tools,
                                  ask_again=_sc.screen_session(request))
        return jsonify({"status": "ok", "restarted": ok,
                        "agent_friday.server": _MCP_MANAGER.status().get(name, {})})
    except Exception as e:
        traceback.print_exc()
        return api_error(e, "Couldn't restart the MCP server")


@core_bp.route('/api/mcp/authorize', methods=['POST'])
def api_mcp_authorize():
    """Start the OAuth 2.1 browser flow for a remote (url-based) MCP server.

    Body: {"name": "<server>", "open_browser": true?}. Returns the auth_url
    (also opened in the desktop browser by default); once the user approves,
    the server restarts and its tools register automatically.
    """
    import agent_friday.services.agent as _agent_svc  # live module state
    mgr = _agent_svc._MCP_MANAGER
    if mgr is None:
        return jsonify({"status": "error", "message": "MCP unavailable"}), 503
    try:
        data = request.get_json(silent=True) or {}
        name = (data.get("name") or "").strip()
        if not name:
            return jsonify({"status": "error", "message": "name required"}), 400
        result = mgr.authorize(
            name,
            open_browser=bool(data.get("open_browser", True)),
            on_ready=_mcp_register_server_tools,
        )
        code = 200 if result.get("ok") else 400
        return jsonify({"status": "ok" if result.get("ok") else "error",
                        **result}), code
    except Exception as e:
        traceback.print_exc()
        return api_error(e, "Couldn't start the MCP sign-in")


@core_bp.route('/api/mcp/authorize/status', methods=['GET'])
def api_mcp_authorize_status():
    """Poll an in-flight authorization: none|pending|done|error (+ auth_url)."""
    import agent_friday.services.agent as _agent_svc
    mgr = _agent_svc._MCP_MANAGER
    if mgr is None:
        return jsonify({"status": "error", "message": "MCP unavailable"}), 503
    name = (request.args.get("name") or "").strip()
    if not name:
        return jsonify({"status": "error", "message": "name required"}), 400
    try:
        return jsonify({"status": "ok", **mgr.auth_status(name)})
    except Exception as e:
        traceback.print_exc()
        return api_error(e, "Couldn't check the MCP sign-in")


@core_bp.route('/api/mcp/reload', methods=['POST'])
def api_mcp_reload():
    """Reload the whole MCP config from disk and restart all servers."""
    # Starting every command on disk as the owner is a press on this PC's own screen.
    from agent_friday.services import screen_click as _screen_click_rl
    _refused_rl = _screen_click_rl.press_refusal(
        request, "Reload connectors with a press in Settings, on the computer Friday runs on.")
    if _refused_rl is not None:
        return _refused_rl
    try:
        result = _mcp_reload()
        return jsonify({"status": "ok", "reload": result})
    except Exception as e:
        traceback.print_exc()
        return api_error(e, "Couldn't reload the MCP servers")


# ═══════════════════════════════════════════════════════════════
#  MODEL ROUTING & OLLAMA STATUS ENDPOINTS
# ═══════════════════════════════════════════════════════════════

@core_bp.route('/api/model-stats')
def model_stats():
    """Return model routing statistics (requests per model, estimated savings)."""
    try:
        from agent_friday.routing.model_router import get_router
        router = get_router()
        stats = router.get_stats()
        settings = _load_settings()
        routing_cfg = settings.get('model_routing') or {}
        stats['mode'] = routing_cfg.get('mode', 'cloud_only')
        return jsonify(stats)
    except Exception as e:
        return api_error(e, "Couldn't load the model stats", 200, shape="bare", mode="cloud_only", local_requests=0, cloud_requests=0, estimated_savings=0)


# ═══════════════════════════════════════════════════════════════
#  FILE ANALYSIS (Gemini)
# ═══════════════════════════════════════════════════════════════

#: What the uploader accepts, shared with the UI so the file picker and the
#: server cannot drift apart.
ANALYZE_IMAGE_EXT = ('png', 'jpg', 'jpeg', 'gif', 'webp')
ANALYZE_TEXT_EXT = ('txt', 'md', 'py', 'js', 'html', 'css', 'json', 'ts',
                    'tsx', 'yaml', 'yml', 'toml')


def _analyze_mode() -> str:
    try:
        from agent_friday.services.cloud_mode_policy import normalize_mode
        return normalize_mode(((_load_settings() or {}).get('model_routing') or {})
                              .get('mode'))
    except Exception:
        # Fails closed, like routing_mode(): the cloud is reached only on an
        # affirmative read.
        return 'local_only'


def _analyze_record(provider, action, reason, nbytes):
    try:
        from agent_friday.services.egress_gate import record_binary_egress
        record_binary_egress(provider, 'uploaded_file', action=action,
                             reason=reason, byte_len=nbytes)
    except Exception as _e:
        print(f"  [ANALYZE] egress record failed: {_e}")


def _analyze_withheld(filename, what, why, remedy):
    """A refusal the user can read, for a send Local only does not permit."""
    return jsonify({
        "filename": filename, "type": "withheld", "withheld": True,
        "analysis": ("I did not analyse %s, because that would mean sending it "
                     "off this machine and you have chosen Local only.\n\n%s\n\n%s"
                     % (what, why, remedy)),
        "vision_events": [{
            "kind": "vision_withheld",
            "text": "🔒 %s stayed on your machine. Local only is on and %s"
                    % (filename, why[0].lower() + why[1:] if why else "there is no local path for it."),
            "ts": _time.time(),
        }],
    })


@core_bp.route('/api/analyze', methods=['POST'])
@visible_job('Analyzing a file', kind='analyze_file', workspace='files')
def analyze_file():
    """Analyze an uploaded file, locally where possible.

    THE ROUTING MODE IS CHECKED BEFORE ANYTHING IS SENT. This endpoint existed
    for months with no caller, and wiring it up unchanged would have reopened
    the hole `routes/chat.py` once carried: an image reaching Gemini
    regardless of the mode the user chose.

    The comment that used to sit on the image branch said image bytes cannot be
    text-classified by the egress gate, so sending them "is a conscious
    tradeoff, not a silent leak." The premise is true and the conclusion does
    not follow. Unclassifiable bytes are still a send, a send is still a
    decision, and a decision made without consulting the mode the user set is
    silent no matter how deliberate it was when it was written. It was also
    only half true in practice: `gate_text` already ran on the PDF and text
    branches, so the file whose comment defended ungated egress was gating two
    of its four paths.
    """
    from agent_friday.services import global_stop as _gs_an
    if _gs_an.active():
        return jsonify({"error": "Everything is stopped. Press Resume to analyze files.",
                        "code": "everything_stopped"}), 423
    if 'file' not in request.files:
        return jsonify({"error": "No file provided"}), 400

    file = request.files['file']
    filename = file.filename
    content = file.read()
    nbytes = len(content or b"")
    mode = _analyze_mode()
    local_only = mode == 'local_only'
    prefer_local = mode in ('local_only', 'local_preferred')
    events = []

    try:
        from google import genai
        from google.genai import types
        from agent_friday.services import egress_gate as _eg
        try:
            from agent_friday.services import capability_preflight as _cap_preflight
        except Exception:
            # A preflight that cannot import must not cost the user the upload;
            # the PDF branch below falls back to the honest "no extractable
            # text" message, which is still true, just less specific.
            _cap_preflight = None

        ext = filename.rsplit('.', 1)[-1].lower() if '.' in filename else ''

        # Held in a box, not returned fresh per call. Building the Client
        # inline inside the expression that used it -- `_cloud_client().models
        # .generate_content(...)` -- left nothing holding a reference, so it
        # was collected and its transport closed while the request was still
        # in flight: "Cannot send a request, as the client has been closed."
        # Caught on the first live smart-mode upload, which is the argument for
        # testing both directions rather than the one that was interesting.
        _client_box = []

        def _cloud_client():
            # A workspace job's card names the model about to read the file.
            from agent_friday.services import visible_jobs as _vj
            _vj.note_inference('gemini-2.5-flash', local=False)
            from agent_friday.services import cloud_intent as _cloud_intent
            _cloud_intent.require("google-gemini", "analyze_file", "gemini-2.5-flash")
            if not _client_box:
                _client_box.append(
                    genai.Client(api_key=core.GEMINI_API_KEY))  # pragma: allowlist secret
            return _client_box[0]

        def _disclose(what):
            events.append({
                "kind": "vision_cloud",
                "text": "👁 %s went to Google (Gemini) to be analysed. Switch "
                        "to Local only in Settings → Models to keep "
                        "uploads on this machine." % what,
                "ts": _time.time(),
            })

        if ext in ANALYZE_IMAGE_EXT:
            # 1 ── the local seat first, when the mode asks for local.
            if prefer_local:
                try:
                    from agent_friday.services import local_vision as _lv
                    _res = _lv.describe(
                        base64.b64encode(content).decode(),
                        mime=f"image/{'jpeg' if ext == 'jpg' else ext}",
                        prompt=("Describe this image. If it looks like a job "
                                "posting or a resume, note the key "
                                "requirements. Be concise."))
                except Exception as _e:
                    _res = {"ok": False, "reason": error_text(_e, "Local vision failed")}
                if _res.get("ok"):
                    _analyze_record('local:' + str(_res.get('model')), 'allow',
                                    'described on-device; nothing left the machine',
                                    nbytes)
                    return jsonify({"filename": filename, "type": "image",
                                    "analysis": _res["text"],
                                    "analysed_by": _res.get("model"),
                                    "vision_events": []})
                if local_only:
                    _analyze_record('gemini', 'block',
                                    'local_only: image withheld (%s)' % public_result(_res.get("reason"), "Local vision failed"),
                                    nbytes)
                    return _analyze_withheld(
                        filename, "that image",
                        "The local seat could not read it: %s." % public_result(_res.get("reason"), "Local vision failed"),
                        "Give the conversational seat a model with a vision "
                        "projector, or switch to Local preferred and I will "
                        "use the cloud when the local seat cannot.")

            # 2 ── cloud, only where the mode permits it, and never silently.
            mime = f"image/{'jpeg' if ext == 'jpg' else ext}"
            from agent_friday.services.image_egress import ledger_words, strip_metadata
            _sent, _meta = strip_metadata(content)
            response = _cloud_client().models.generate_content(
                model='gemini-2.5-flash',
                contents=[
                    types.Part.from_bytes(data=_sent, mime_type=mime),
                    "You are Friday. Describe this image. If it looks like a job posting or resume, analyze it for key requirements and fit."
                ]
            )
            _analyze_record('gemini', 'allow',
                            'routing mode %s permits cloud vision; %s'
                            % (mode, ledger_words(_meta)), len(_sent))
            _disclose("An image you uploaded")
            return jsonify({"filename": filename, "type": "image",
                            "analysis": response.text, "vision_events": events})
        elif ext == 'pdf':
            # There is no local document path yet, and saying so is the whole
            # job. The EXTRACTION is local -- pdfplumber runs here -- but the
            # summary needs a model, and the conversational seat is not wired
            # for document text. Under Local only that is a refusal with a
            # reason, never a quiet trip to Gemini with the extracted contents
            # of someone's bank statement.
            if local_only:
                _analyze_record('gemini', 'block',
                                'local_only: PDF withheld, no local document path',
                                nbytes)
                return _analyze_withheld(
                    filename, "that PDF",
                    "The text can be pulled out here, but summarising it needs "
                    "a model and the local seat is not wired for documents yet.",
                    "Switch to Local preferred or Smart if you are happy for "
                    "this one to go to Gemini. Wiring the local seat for "
                    "document text is a small change and is not done yet.")
            try:
                import pdfplumber
                import io
                with pdfplumber.open(io.BytesIO(content)) as pdf:
                    text = '\n'.join(page.extract_text() or '' for page in pdf.pages[:10])
                if text.strip():
                    # Egress gate: the PDF's extracted text is user content going to
                    # a cloud provider (Gemini), which does not route through
                    # seal_outbound. Gate it fail-closed before it leaves the device.
                    _gated_pdf = _eg.gate_text(text[:8000], "gemini", "analyze_file.pdf")
                    response = _cloud_client().models.generate_content(
                        model='gemini-2.5-flash',
                        contents=f'You are Friday. Summarize this PDF document concisely. If it looks like a job posting, evaluate the key requirements and note the role level.\n\n{_gated_pdf}'
                    )
                    _analyze_record('gemini', 'allow',
                                    'routing mode %s permits cloud document '
                                    'analysis; text passed the egress gate' % mode,
                                    nbytes)
                    _disclose("Text from a PDF you uploaded")
                    return jsonify({"filename": filename, "type": "pdf",
                                    "analysis": response.text,
                                    "vision_events": events})
            except ImportError:
                pass
            # No text came back -- either pdfplumber is absent, or the PDF is a
            # scan with no text layer. Those are DIFFERENT failures and the old
            # message conflated them, then handed the user a pip command for
            # Friday's own missing dependency as though it were their chore.
            # Say which one it is, and say whose problem it is.
            _pdf_gap = _cap_preflight.explain("pdf_text") if _cap_preflight else ""
            if _pdf_gap:
                _analyze_record('none', 'block',
                                'pdfplumber missing: PDF text extraction '
                                'unavailable in this build', nbytes)
                return jsonify({
                    "filename": filename, "type": "pdf",
                    "capability_missing": "pdf_text",
                    "analysis": (
                        f"I received the PDF ({len(content)//1024}KB) but I "
                        f"cannot read it. {_pdf_gap} Nothing was sent anywhere "
                        f"and nothing was analysed. Paste the text you care "
                        f"about into the chat and I'll work from that."),
                })
            return jsonify({
                "filename": filename, "type": "pdf",
                "analysis": (
                    f"I received the PDF ({len(content)//1024}KB) and opened it, "
                    f"but there is no extractable text in it -- it is most "
                    f"likely a scan or an image-only export. I did not analyse "
                    f"anything. If you can export a text PDF, or paste the part "
                    f"you care about, I can work from that."),
            })
        elif ext in ANALYZE_TEXT_EXT:
            # Same reasoning as the PDF branch. gate_text below redacts what it
            # can classify, which is a real protection and is not the same
            # thing as permission to send: under Local only the answer is no.
            if local_only:
                _analyze_record('gemini', 'block',
                                'local_only: text file withheld, no local document path',
                                nbytes)
                return _analyze_withheld(
                    filename, "that file",
                    "Reading it needs a model, and the local seat is not wired "
                    "for document text yet.",
                    "Paste the part you care about into the chat instead — the "
                    "local seat answers that — or switch to Local preferred "
                    "for this one.")
            text = content.decode('utf-8', errors='replace')[:8000]
            job_keywords = ['responsibilities', 'qualifications', 'salary', 'benefits', 'apply', 'experience required']
            is_job = sum(1 for kw in job_keywords if kw.lower() in text.lower()) >= 2
            # Egress gate: uploaded file text is user content bound for Gemini
            # (which bypasses seal_outbound). Gate fail-closed before it leaves.
            text = _eg.gate_text(text, "gemini", "analyze_file.text")
            if is_job:
                prompt = f'You are Friday. This looks like a job posting. Evaluate the key requirements, role level, and compensation signals. Rate attractiveness 1-10 and explain.\n\n{text}'
            else:
                prompt = f'You are Friday. Analyze this {ext} file and summarize its purpose and key content:\n\n{text}'
            response = _cloud_client().models.generate_content(
                model='gemini-2.5-flash',
                contents=prompt
            )
            _analyze_record('gemini', 'allow',
                            'routing mode %s permits cloud document analysis; '
                            'text passed the egress gate' % mode, nbytes)
            _disclose("Text from a file you uploaded")
            return jsonify({"filename": filename,
                            "type": "text" if not is_job else "job_posting",
                            "analysis": response.text, "vision_events": events})
        else:
            return jsonify({"filename": filename, "type": ext, "analysis": f"File received ({len(content)} bytes). Type: .{ext} — drop a text, image, or PDF for full analysis."})
    except Exception as e:
        traceback.print_exc()
        return api_error(e, "Couldn't analyze the file", 200, shape="bare", key="analysis", filename=filename)


def _data_integrity() -> dict:
    try:
        from agent_friday.services import integrity_report
        return integrity_report.health_field()
    except Exception as e:  # never fail health; say the check itself failed
        return {"ok": False, "problems": [{"store": "integrity_report",
                "state": "check_failed", "records": None,
                "message": "Friday could not run its data checks (%s)." % type(e).__name__}]}
