"""Routes for the file browsers (services/studio_files.py): Studio's 3D browser, and with ?scope=pc (or "scope": "pc"
in a POST body) the owner's Browse this PC in the Library and Media, which reaches every drive, only from this PC.
request-change never takes the PC scope: that browser is read-only.

Reads are GETs. The three POSTs that act outside the page (open, reveal,
request-change) require a JSON body and refuse a cross-origin Origin header,
so another web page open in the same browser cannot trigger them against the
loopback-trusted server.
"""
from urllib.parse import urlparse

from flask import Blueprint, Response, jsonify, request, send_file

from agent_friday.core import login_required
from agent_friday.services import studio_files as sf
from agent_friday.services.library import pages, procrun
from agent_friday.routes._errors import api_error

studio_files_bp = Blueprint('studio_files', __name__)


def _denied(e: sf.Denied):
    """403 with the refusal as written: Denied is a UserFacingError whose
    message names the rule, never the filesystem."""
    return jsonify({'status': 'denied', 'error': e.user_message}), 403


def _scope(src=None):
    """('pc' or '', None) or ('', refusal). The PC scope (every drive, Home) is the owner's on-screen browser: it
    answers only a request made on this machine (VIEWERS FB1)."""
    a = request.args if src is None else src
    if str(a.get('scope') or '') != sf.PC_SCOPE:
        return '', None
    from agent_friday.core import _is_local_request
    if not _is_local_request():
        return '', (jsonify({'status': 'denied', 'error': 'browsing this PC is only available on this PC'}), 403)
    return sf.PC_SCOPE, None


def _same_origin_json():
    if not request.is_json:
        return jsonify({'status': 'error', 'error': 'JSON body required'}), 415
    origin = request.headers.get('Origin')
    if origin and urlparse(origin).netloc != request.host:
        return jsonify({'status': 'denied', 'error': 'cross-origin request refused'}), 403
    return None


@studio_files_bp.route('/api/studio-files/roots')
@login_required
def sf_roots():
    scope, bad = _scope()
    if bad:
        return bad
    try:
        return jsonify({'status': 'ok', 'roots': sf.list_browse_roots() if scope else sf.list_roots()})
    except sf.Denied as e:
        return _denied(e)


@studio_files_bp.route('/api/studio-files/scan')
@login_required
def sf_scan():
    a = request.args
    scope, bad = _scope()
    if bad:
        return bad
    try:
        out = sf.scan(a.get('root', ''), a.get('path', ''),
                      limit=a.get('limit', type=int) or sf.DEFAULT_LIMIT,
                      max_depth=a.get('depth', type=int) or 6, scope=scope)
    except sf.Denied as e:
        return _denied(e)
    return jsonify({'status': 'ok', **out})


@studio_files_bp.route('/api/studio-files/thumb')
@login_required
def sf_thumb():
    a = request.args
    scope, bad = _scope()
    if bad:
        return bad
    try:
        got = sf.thumbnail(a.get('root', ''), a.get('path', ''), a.get('s', type=int) or 128, scope=scope)
    except sf.Denied as e:
        return _denied(e)
    if not got:
        return Response(status=204)
    data, etag = got
    if request.if_none_match and etag in request.if_none_match:
        return Response(status=304)
    resp = Response(data, mimetype='image/webp')
    resp.set_etag(etag)
    resp.headers['Cache-Control'] = 'private, max-age=86400'
    return resp


@studio_files_bp.route('/api/studio-files/raw')
@login_required
def sf_raw():
    a = request.args
    scope, bad = _scope()
    if bad:
        return bad
    try:
        if a.get('text'):
            return jsonify({'status': 'ok', **sf.text_preview(a.get('root', ''), a.get('path', ''), scope)})
        p = sf.resolve(a.get('root', ''), a.get('path', ''), scope)
    except sf.Denied as e:
        return _denied(e)
    if not p.is_file():
        return _denied(sf.Denied('not a file'))
    mimetype, inline = sf.serve_type(p)
    resp = send_file(str(p), mimetype=mimetype, conditional=True,
                     as_attachment=not inline and mimetype == 'application/octet-stream',
                     download_name=p.name)
    resp.headers['X-Content-Type-Options'] = 'nosniff'
    if mimetype.startswith('application/pdf'):
        # No viewer, script, font or network reference may come from the file.
        resp.headers['Content-Security-Policy'] = 'sandbox; default-src \'none\''
    else:
        resp.headers['Content-Security-Policy'] = 'sandbox; default-src \'none\'; img-src \'self\'; media-src \'self\'; style-src \'unsafe-inline\''
    resp.headers['Cache-Control'] = 'private, no-cache'
    return resp


def _pdf_path(a):
    scope, bad = _scope(a)
    if bad:
        raise sf.Denied('browsing this PC is only available on this PC')
    p = sf.resolve(a.get('root', ''), a.get('path', ''), scope)
    if not p.is_file() or p.suffix.lower() != '.pdf':
        raise sf.Denied('not a PDF')
    return p


@studio_files_bp.route('/api/studio-files/pdfinfo')
@login_required
def sf_pdfinfo():
    try:
        p = _pdf_path(request.args)
        return jsonify({'status': 'ok', 'pages': pages.pdf_page_count(p)})
    except sf.Denied as e:
        return _denied(e)
    except procrun.TaskFailed as e:
        return jsonify({'status': 'error', 'error': "Couldn't read this PDF: " + e.reason}), 422


@studio_files_bp.route('/api/studio-files/pdfpage')
@login_required
def sf_pdfpage():
    a = request.args
    try:
        p = _pdf_path(a)
        got = pages.render_pdf_page(p, a.get('n', 1, type=int) or 1, a.get('w', 900, type=int) or 900)
    except sf.Denied as e:
        return _denied(e)
    except procrun.TaskFailed as e:
        return jsonify({'status': 'error', 'error': "Couldn't read this PDF: " + e.reason}), 422
    resp = Response(got['data'], mimetype=got['mime'])
    resp.headers['X-Content-Type-Options'] = 'nosniff'
    resp.headers['Cache-Control'] = 'private, max-age=3600'
    resp.headers['X-Pdf-Pages'] = str(got['pages'])
    return resp


@studio_files_bp.route('/api/studio-files/open', methods=['POST'])
@login_required
def sf_open():
    bad = _same_origin_json()
    if bad:
        return bad
    b = request.get_json(silent=True) or {}
    try:
        scope, refused = _scope(b)
        if refused:
            return refused
        return jsonify({'status': 'ok', **sf.open_default(b.get('root', ''), b.get('path', ''), scope)})
    except sf.Denied as e:
        return _denied(e)
    except OSError as e:
        return api_error(e, "Couldn't open the file", key="error")


@studio_files_bp.route('/api/studio-files/reveal', methods=['POST'])
@login_required
def sf_reveal():
    bad = _same_origin_json()
    if bad:
        return bad
    b = request.get_json(silent=True) or {}
    try:
        scope, refused = _scope(b)
        if refused:
            return refused
        return jsonify({'status': 'ok', **sf.reveal(b.get('root', ''), b.get('path', ''), scope)})
    except sf.Denied as e:
        return _denied(e)
    except OSError as e:
        return api_error(e, "Couldn't show the file", key="error")


@studio_files_bp.route('/api/studio-files/request-change', methods=['POST'])
@login_required
def sf_request_change():
    bad = _same_origin_json()
    if bad:
        return bad
    b = request.get_json(silent=True) or {}
    try:
        out = sf.request_change(b.get('op', ''), b.get('root', ''), b.get('path', ''),
                                new_name=b.get('new_name', ''),
                                dest_root=b.get('dest_root', ''),
                                dest_rel=b.get('dest_path', ''))
    except sf.Denied as e:
        return _denied(e)
    appr = out.get('approval') or {}
    return jsonify({'status': out.get('status'), 'approval_id': appr.get('approval_id'),
                    'title': appr.get('title')})
