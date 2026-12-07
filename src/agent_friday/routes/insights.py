import os
import io
import json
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
from collections import deque as _deque
from functools import wraps
from flask import (Flask, Blueprint, jsonify, request, send_from_directory,
                   send_file, session, redirect, url_for, Response, stream_with_context)
import agent_friday.core as core
from agent_friday.core import (
    FRIDAY_DIR,
    HOME,
    JOB_SEARCH_FILE,
    WIKI_PROFESSIONAL_DIR,
    _HAS_BEHAVIORAL_MONITOR,
    _HAS_COGMEM,
    _HAS_DYNRINGS,
    _HAS_INTEGRITY,
    get_behavioral_monitor,
    get_cognitive_memory,
    get_integrity_engine,
    get_privilege_manager,
    login_required,
)  # noqa: E501
from agent_friday.services.agent import (
    TOOL_RINGS,
    _get_governance_key,
)  # noqa: E501
from agent_friday.services.model_router import (
    _get_conversation_memory,
    _get_emotional_arc,
    _get_vault_control,
    _latest_session_summary,
)  # noqa: E501
from agent_friday.routes._errors import api_error, public_result

insights_bp = Blueprint('insights', __name__)



# ═══════════════════════════════════════════════════════════════
#  LIVE DATA ENDPOINTS
# ═══════════════════════════════════════════════════════════════

def _career_root():
    from agent_friday.services import career_ops
    return career_ops.root()


@insights_bp.route('/api/career-ops/status')
def career_status():
    """What the career-ops folder has and what the owner still has to add."""
    from agent_friday.services import career_ops
    return jsonify(career_ops.status())


@insights_bp.route('/api/career-ops/path', methods=['POST'])
@login_required
def career_set_path():
    """Owner sets the career-ops folder; an empty path means the default."""
    from agent_friday.services import career_ops
    data = request.get_json(silent=True) or {}
    try:
        career_ops.set_root(str(data.get('path') or ''))
    except career_ops.CareerError as e:
        return api_error(e, "Couldn't set the career folder", 400, shape="bare")
    return jsonify(career_ops.status())


@insights_bp.route('/api/career-ops/tracker')
def career_tracker():
    from agent_friday.services import career_ops
    wiki_log = WIKI_PROFESSIONAL_DIR / 'application-log.md'
    ops = career_ops.tracker_path()
    if ops.is_file():
        t = career_ops.read_tracker()
        entries = [dict(r, raw=[r.get(k, '') for k in career_ops.FIELDS]) for r in t['rows']]
        return jsonify({'status': 'ok', 'entries': entries, 'total': len(entries),
                        'raw': ops.read_text(encoding='utf-8'), 'source': str(ops)})
    tracker_path = wiki_log if wiki_log.is_file() else None
    if tracker_path:
        content = tracker_path.read_text(encoding='utf-8')
        lines = content.strip().split('\n')
        entries = []
        for line in lines:
            if line.startswith('|') and '---' not in line and not any(h in line.lower() for h in ['company','score','#']):
                cols = [c.strip() for c in line.split('|')[1:-1]]
                if len(cols) >= 3:
                    entries.append({'raw': cols, 'company': cols[0], 'score': cols[1] if len(cols)>1 else '', 'status': cols[2] if len(cols)>2 else ''})
        return jsonify({'status': 'ok', 'entries': entries, 'total': len(entries), 'raw': content, 'source': str(tracker_path)})
    return jsonify({'status': 'no_tracker', 'entries': [], 'total': 0, 'raw': ''})

@insights_bp.route('/api/career-ops/pipeline')
def career_pipeline():
    candidates = [
        _career_root() / 'data' / 'pipeline.md',
        WIKI_PROFESSIONAL_DIR / 'job-search.md',
    ]
    pipe_path = next((p for p in candidates if p.is_file()), None)
    if pipe_path:
        return jsonify({'status': 'ok', 'content': pipe_path.read_text(encoding='utf-8'), 'source': str(pipe_path)})
    return jsonify({'status': 'empty', 'content': ''})

@insights_bp.route('/api/career-ops/reports')
def career_reports():
    reports = []
    seen = set()
    # Native tools save into career-ops; the workspace must show those same
    # records. Older wiki material remains available when no native file exists.
    for folder, source in ((_career_root() / 'reports', 'career-ops'),
                           (WIKI_PROFESSIONAL_DIR, 'wiki')):
        if folder.is_dir():
            for f in sorted(folder.iterdir(), reverse=True):
                if f.is_file() and f.suffix == '.md' and f.name not in seen:
                    reports.append({'name': f.name, 'size': f.stat().st_size, 'source': source})
                    seen.add(f.name)
    if reports:
        return jsonify({'status': 'ok', 'reports': reports, 'total': len(reports)})
    return jsonify({'status': 'no_reports', 'reports': [], 'total': 0})

@insights_bp.route('/api/career-ops/report/<filename>')
def career_report(filename):
    # A bare file name only: on Windows a backslash would walk out of the folder.
    if '\\' in filename or '/' in filename or '..' in filename or ':' in filename:
        return jsonify({'status': 'not_found'}), 400
    candidates = [
        _career_root() / 'reports' / filename,
        WIKI_PROFESSIONAL_DIR / filename,
    ]
    report_path = next((p for p in candidates if p.is_file()), None)
    if report_path:
        return jsonify({'status': 'ok', 'content': report_path.read_text(encoding='utf-8'), 'filename': filename, 'source': str(report_path)})
    return jsonify({'status': 'not_found'})

#: The desktop scene's own bookkeeping (first launch date, pinned scene).
#: It is not personality.json: core._is_existing_install() reads that file as
#: proof that first-run setup finished, and this route runs on every page
#: load, including the very first one.
EVOLUTION_FILE = FRIDAY_DIR / "evolution.json"

#: The desktop scene's structures, in EVOLUTION_PATH order (index.html).
SCENE_NAMES = (
    'GENESIS LATTICE', 'DYSON SPHERE', 'SHANNON NETWORK',
    'GEODESIC CATHEDRAL', 'LOVELACE ASTROLABE', 'VON NEUMANN TESSERACT',
    'DIRAC PROBABILITY', 'MANDELBROT SET', 'TURING MOBIUS',
    'OCEAN OF LIGHT', 'FIBONACCI NERVE', 'TRANSCENDENCE',
    'GIGA EARTH (REZ)', 'EINSTEIN-ROSEN BRIDGE', 'HAWKING RADIATION',
)

#: Other names a structure answers to (EVOLUTION_PATH's aliases): a renamed
#: structure keeps its old name, and a structure its everyday one.
SCENE_ALIASES = {
    'SACRED SPHERE': 'DYSON SPHERE',
    'WORMHOLE': 'EINSTEIN-ROSEN BRIDGE',
    'BLACK HOLE': 'HAWKING RADIATION',
}


def scene_index_for(text):
    """The structure a spoken or typed name means: its name or an alias, with
    or without "the", then any name or alias it contains or is contained in;
    -1 when nothing matches. The page's fridayStructureIndex does the same."""
    norm = lambda s: re.sub(r'[^a-z0-9]+', ' ', str(s or '').lower()).strip()
    t = re.sub(r'^(the|a|an) ', '', norm(text))
    if not t:
        return -1
    names = [[norm(n)] + [norm(a) for a, to in SCENE_ALIASES.items() if to == n] for n in SCENE_NAMES]
    for i, ns in enumerate(names):
        if t in ns:
            return i
    for i, ns in enumerate(names):
        if any(n in t or t in n for n in ns):
            return i
    return -1


def pin_scene(index):
    """Keep `index` (or None, back to the calendar) as the structure shown,
    as the picker does. False when it is not a structure."""
    if index is not None and _scene_index(index) is None:
        return False
    own = _read_json(EVOLUTION_FILE)
    own['preferred_scene_index'] = index
    EVOLUTION_FILE.write_text(json.dumps(own, indent=2), encoding='utf-8')
    return True


def _scene_index(val):
    """A pinned structure index, or None when `val` is not one.

    Booleans are refused even though bool is an int: `true` is not a scene.
    """
    if isinstance(val, bool) or not isinstance(val, int):
        return None
    return val if 0 <= val < len(SCENE_NAMES) else None


def _read_json(path):
    try:
        if path.exists():
            d = json.loads(path.read_text(encoding='utf-8'))
            return d if isinstance(d, dict) else {}
    except Exception:
        pass
    return {}


@insights_bp.route('/api/evolution', methods=['GET', 'POST'])
def get_evolution():
    """Return evolution day count and structure index based on the first launch date.
    POST with {preferred_scene_index: N} to pin a structure (null to clear and return to auto).

    Writes go to evolution.json only. Values an older install kept in
    personality.json (and the scene first-run setup records there) are read
    underneath it, so nothing already chosen is lost."""
    from datetime import date as _date
    pfile = FRIDAY_DIR / "personality.json"
    own = _read_json(EVOLUTION_FILE)
    data = {**_read_json(pfile), **own}

    def _save_own():
        try:
            EVOLUTION_FILE.write_text(json.dumps(own, indent=2), encoding='utf-8')
        except Exception:
            pass

    if request.method == 'POST':
        body = request.get_json(silent=True) or {}
        if 'preferred_scene_index' in body:
            val = body['preferred_scene_index']
            # An index outside the scene list is refused before it is stored:
            # a stored 13 used to make every later page load fail with a 500.
            if val is not None and _scene_index(val) is None:
                return jsonify({'status': 'error',
                                'error': 'preferred_scene_index must be null or a '
                                         'whole number from 0 to %d' % (len(SCENE_NAMES) - 1)}), 400
            # An explicit null is kept, so a pin recorded in personality.json
            # stays cleared. The same writer voice uses (pin_scene).
            try:
                pin_scene(val)
            except Exception:
                pass
            own = _read_json(EVOLUTION_FILE)
        return jsonify({'status': 'ok', 'preferred_scene_index': own.get('preferred_scene_index')})

    today = _date.today()
    first_launch_str = data.get('first_launch')
    if not first_launch_str:
        first_launch_str = today.isoformat()
        own['first_launch'] = first_launch_str
        _save_own()
    try:
        first_launch = _date.fromisoformat(first_launch_str)
    except Exception:
        first_launch = today
    day_count = max(1, (today - first_launch).days + 1)
    names = SCENE_NAMES
    calendar_idx = ((day_count - 1) // 4) % len(names)
    # A pin that is not a valid index (written before POST checked, or by
    # hand) is treated as no pin, so the scene still loads.
    preferred_idx = _scene_index(data.get('preferred_scene_index'))
    idx = preferred_idx if preferred_idx is not None else calendar_idx
    return jsonify({
        'day': day_count,
        'structure': f'DAY {day_count}: {names[idx]}',
        'structure_index': idx,
        'calendar_index': calendar_idx,
        'preferred_scene_index': preferred_idx,
        'first_launch': first_launch_str
    })


@insights_bp.route('/api/jobs')
def get_jobs():
    """Parse job-search.md and return structured data."""
    if not JOB_SEARCH_FILE.exists():
        return jsonify({"status": "no_data", "jobs": [], "raw": ""})

    text = JOB_SEARCH_FILE.read_text(encoding='utf-8')

    roles = []
    current_role = None
    for line in text.split('\n'):
        line = line.strip()
        if line.startswith('### '):
            if current_role:
                roles.append(current_role)
            current_role = {'title': line[4:], 'details': '', 'status': 'identified'}
        elif current_role:
            if 'applied' in line.lower():
                current_role['status'] = 'applied'
            elif 'interview' in line.lower():
                current_role['status'] = 'interview'
            elif 'rejected' in line.lower() or 'closed' in line.lower():
                current_role['status'] = 'closed'
            current_role['details'] += line + '\n'
    if current_role:
        roles.append(current_role)

    return jsonify({"status": "ok", "jobs": roles, "raw": text})


@insights_bp.route('/api/security/behavioral-report')
def get_behavioral_report():
    """Latest behavioral anomaly analysis from the most recent agent loop."""
    if not _HAS_BEHAVIORAL_MONITOR:
        return jsonify({"status": "unavailable",
                        "message": "behavioral_monitor not loaded"}), 200
    try:
        return jsonify({"status": "ok", **get_behavioral_monitor().get_latest_report()})
    except Exception as e:
        return api_error(e, "Couldn't load the behavior report")


@insights_bp.route('/api/security/behavioral-history')
def get_behavioral_history():
    """Rolling 20-session behavioral summary, newest first."""
    if not _HAS_BEHAVIORAL_MONITOR:
        return jsonify({"status": "unavailable", "count": 0, "sessions": []}), 200
    try:
        return jsonify({"status": "ok", **get_behavioral_monitor().get_history_summary()})
    except Exception as e:
        return api_error(e, "Couldn't load the behavior history")


@insights_bp.route('/api/security/risk-score')
def get_behavioral_risk_score():
    """Current composite behavioral risk level."""
    if not _HAS_BEHAVIORAL_MONITOR:
        return jsonify({"status": "unavailable", "composite": 0.0,
                        "risk_level": "none"}), 200
    try:
        return jsonify({"status": "ok", **get_behavioral_monitor().get_risk_score()})
    except Exception as e:
        return api_error(e, "Couldn't load the risk score")


@insights_bp.route('/api/vault/status')
def get_vault_status():
    """Sovereign Vault card for Settings → Privacy.

    `locked` means encrypted blobs exist on disk but no key is available to
    read them; `encryption` reflects the LIVE AES-256-GCM state (a set
    passphrase that fails derivation still reports "None" + error).
    """
    from agent_friday.services import agent as _agent
    key = None
    try:
        key = _agent._get_vault_key()
    except Exception:
        pass
    enc = core._VAULT_ENCRYPTION_STATE
    entry_count = 0
    encrypted_count = 0
    try:
        magic_len = len(_agent._vc.MAGIC) if _agent._HAS_VAULT_CRYPTO else 0
        for p in (FRIDAY_DIR / "vault").iterdir():
            if not p.is_file() or p.name.startswith('.'):
                continue
            entry_count += 1
            if magic_len:
                try:
                    with p.open('rb') as fh:
                        if _agent._vc.is_encrypted(fh.read(magic_len)):
                            encrypted_count += 1
                except OSError:
                    pass
    except OSError:
        pass
    try:
        from agent_friday.services import vault_lock as _vault_lock
        relock = _vault_lock.status()
    except Exception:
        relock = {"locked": False}
    return jsonify({
        "locked": bool(encrypted_count and key is None) or bool(relock.get("locked")),
        "relock": relock,
        "encryption": "AES-256-GCM" if enc.get("enabled") else "None",
        "entry_count": entry_count,
        "encrypted_count": encrypted_count,
        "warning": enc.get("warning", ""),
        "error": enc.get("error", ""),
    })


@insights_bp.route('/api/vault/lock', methods=['POST'])
def lock_vault_now():
    """The owner locks the vault now (NS-26.6-1). Locking only narrows; opening it again is the device-unlock card
    (services/vault_lock)."""
    from agent_friday.services import vault_lock
    vault_lock.lock_now("owner:page")
    return jsonify(vault_lock.status())


@insights_bp.route('/api/vault/passphrase', methods=['POST'])
@login_required
def set_vault_passphrase():
    """Arm the vault passphrase from Settings → Privacy (H4).

    Stores it in the OS keychain (same slot as `friday vault-setup`) and sets
    it live for this session so encryption engages without a restart. The value
    is never written to a file or logged.
    """
    data = request.get_json(silent=True) or {}
    passphrase = (data.get('passphrase') or '').strip()
    if len(passphrase) < 6:
        return jsonify({"status": "error",
                        "message": "Passphrase must be at least 6 characters."}), 400
    # The ONE writer: OS keychain AND a DPAPI-wrapped file, so a host without
    # the optional `keyring` dependency still gets a durable copy.
    from agent_friday.services import vault_passphrase as _vp
    # NEVER A ROTATION FROM HERE. Changing the passphrase that opens the vault
    # re-seals every private file, and this server keeps writing those files
    # while it runs; a rotation under it can leave a file sealed under a
    # passphrase no home holds. store() without rotate refuses a different
    # passphrase with a plain message (vault_passphrase.ROTATE_OFFLINE_ONLY),
    # and a refused value is never armed for this session either.
    keychain = bool(_vp.store(passphrase))
    if not keychain and _vp.LAST_STORE_REFUSAL:
        why = _vp.LAST_STORE_REFUSAL
        return jsonify({"status": "error",
                        "message": why[:1].upper() + why[1:] + "."}), 409
    os.environ["FRIDAY_VAULT_PASSPHRASE"] = passphrase
    try:
        core.FRIDAY_VAULT_PASSPHRASE = passphrase
        # Force key re-derivation on next use so this session encrypts now.
        from agent_friday.services import agent as _agent
        _agent._VAULT_KEY = None
        _agent._VAULT_KEY_READY = False
    except Exception:
        pass
    # Summaries decrypted under the old key leave memory now, not at the
    # next query.
    from agent_friday.services.knowledge_graph import wiki_graph as _wiki_graph
    _wiki_graph.clear_wiki_index_cache()
    return jsonify({"status": "ok", "keychain": keychain,
                    "note": ("Saved to OS keychain." if keychain else
                             "Set for this session (install 'keyring' to persist).")})


@insights_bp.route('/api/vault/reencrypt-stale-keys', methods=['POST'])
@login_required
def reencrypt_stale_provider_keys():
    """Maintenance path for a vault passphrase that changed under a running
    process (see credential_store.reencrypt_stale_provider_keys — most often
    a rehearsal run overwriting the shared OS keychain entry).

    Re-encrypts every stored provider key THIS process can still decrypt
    under whatever a fresh process derives right now, so it survives this
    process's own next restart. Cannot rescue a key whose encrypting
    passphrase is already gone from every running process -- that is
    unrecoverable by the same design that keeps a key from ever being
    extractable through this API in the first place. Must be called on the
    process that is suspected to still hold a working cache; calling it
    after a restart has already happened finds nothing left to recover.

    No key value is ever in the request or the response -- only names and
    outcomes.
    """
    from agent_friday.services import credential_store as cs
    data = request.get_json(silent=True) or {}
    names = data.get("names")
    if names is not None and not isinstance(names, list):
        return jsonify({"error": "'names', if given, must be a list"}), 400
    result = cs.reencrypt_stale_provider_keys(names=names)
    return jsonify({"status": "ok", **result})


# ── GDPR/CCPA data rights (H6) — export / erase, mirroring the friday CLI ──────
from agent_friday.services.data_export import skip_reason  # noqa: E402


@insights_bp.route('/api/data/export')
@login_required
def data_export():
    """Right of access: stream the owner's Friday data as a portable zip.

    The same data export as `friday export`: services/data_export decides
    what is left out, which is every key and credential file (the keystore
    root key among them) and downloaded model files. A backup that includes
    the keys is `friday export --full`, which encrypts it with a passphrase.
    """
    if not FRIDAY_DIR.exists():
        return jsonify({"status": "error", "message": "No Friday data found."}), 404
    import io as _io
    import zipfile
    buf = _io.BytesIO()
    count = 0
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        for path in FRIDAY_DIR.rglob("*"):
            if not path.is_file():
                continue
            rel = path.relative_to(FRIDAY_DIR)
            if skip_reason(rel):
                continue
            try:
                zf.write(path, arcname=str(Path(".friday") / rel))
                count += 1
            except Exception:
                pass
    buf.seek(0)
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    resp = send_file(buf, mimetype="application/zip", as_attachment=True,
                     download_name=f"friday-data-export-{stamp}.zip")
    resp.headers["X-Friday-Export-Files"] = str(count)
    return resp


@insights_bp.route('/api/data/erase', methods=['POST'])
@login_required
def data_erase():
    """Right to erasure: delete ALL local Friday data. Because Friday is
    device-local with no server copy, this is a complete erasure. Guarded by an
    explicit confirmation token so a stray click can't wipe everything."""
    import shutil
    data = request.get_json(silent=True) or {}
    if (data.get('confirm') or '').strip() != "ERASE":
        return jsonify({"status": "error",
                        "message": 'Send {"confirm":"ERASE"} to proceed.'}), 400
    if not FRIDAY_DIR.exists():
        return jsonify({"status": "ok", "erased": False,
                        "message": "No Friday data found."})
    try:
        count = sum(1 for p in FRIDAY_DIR.rglob("*") if p.is_file())
    except Exception:
        count = 0
    try:
        # Kept Idempotency-Keys live in memory too: forget them, or the next keyed request
        # would write them back into the erased folder.
        from agent_friday.services import idempotency as _idem
        _idem.erase()
    except Exception:
        pass
    try:
        shutil.rmtree(FRIDAY_DIR)
    except Exception as e:
        return api_error(e, "Erase failed")
    return jsonify({"status": "ok", "erased": True, "files": count,
                    "message": "All local Friday data erased. Restart for a clean first run."})


@insights_bp.route('/api/memory/stats')
def get_memory_stats():
    """Return enriched memory tier counts.

    Includes the persistent ChromaDB conversation index (size, session count,
    date range) under the `conversations` key — the Source Production System's
    long-horizon memory.
    """
    mem_dir = FRIDAY_DIR / "memory"
    stats = {"working": 0, "episodic": 0, "semantic": 0, "total": 0,
             "episodes": 0, "last_consolidation": None}
    if mem_dir.exists():
        for f in mem_dir.rglob('*.json'):
            stats["total"] += 1
            name = f.stem.lower()
            if 'episode' in name:
                stats["episodic"] += 1
            elif 'semantic' in name or 'concept' in name:
                stats["semantic"] += 1
            else:
                stats["working"] += 1
    # Persistent conversation memory (ChromaDB) — index size + date range.
    try:
        stats["conversations"] = _get_conversation_memory().stats()
    except Exception as _cm_err:
        stats["conversations"] = {"available": False, "error": str(_cm_err)}
    # Accumulated cross-session emotional arc (local sentiment EMA → tone).
    try:
        stats["emotional_arc"] = _get_emotional_arc().state()
    except Exception as _ea_err:
        stats["emotional_arc"] = {"available": False, "error": str(_ea_err)}
    # End-of-day session summaries on disk + the most recent one.
    try:
        _latest_date, _latest_text = _latest_session_summary()
        _sum_dir = FRIDAY_DIR / "memory" / "session_summaries"
        stats["session_summaries"] = {
            "count": len(list(_sum_dir.glob("*.md"))) if _sum_dir.exists() else 0,
            "latest_date": _latest_date,
            "latest_excerpt": (_latest_text or "")[:240],
        }
    except Exception as _ss_err:
        stats["session_summaries"] = {"count": 0, "error": str(_ss_err)}
    return jsonify({"status": "ok", **stats})


# ═══════════════════════════════════════════════════════════════
#  ZERO-TRUST SECURITY ENDPOINTS (Builds 2-4)
# ═══════════════════════════════════════════════════════════════

# ── BUILD 2: Versioned Cognitive Memory ────────────────────────

@insights_bp.route('/api/memory/ledger')
@login_required
def api_memory_ledger():
    """Return the append-only memory ledger with hash-chain entries."""
    if not _HAS_COGMEM:
        return jsonify({"error": "cognitive_memory module not available"}), 501
    since = request.args.get('since', type=float)
    limit = request.args.get('limit', 200, type=int)
    cm = get_cognitive_memory()
    entries = cm.get_ledger(since=since, limit=limit)
    chain = cm.verify_chain()
    return jsonify({
        "status": "ok",
        "entries": entries,
        "chain_valid": chain["valid"],
        "chain_entries": chain["entries"],
        "chain_break_at": chain.get("break_at"),
    })


@insights_bp.route('/api/memory/rollback', methods=['POST'])
@login_required
def api_memory_rollback():
    """Roll back memory writes after a given timestamp."""
    if not _HAS_COGMEM:
        return jsonify({"error": "cognitive_memory module not available"}), 501
    data = request.get_json(silent=True) or {}
    timestamp = data.get('timestamp')
    if timestamp is None:
        return jsonify({"error": "timestamp required"}), 400
    try:
        timestamp = float(timestamp)
    except (TypeError, ValueError):
        return jsonify({"error": "timestamp must be a number"}), 400
    cm = get_cognitive_memory()
    result = cm.memory_rollback(timestamp)
    return jsonify({"status": "ok", **result})


@insights_bp.route('/api/memory/quarantine', methods=['POST'])
@login_required
def api_memory_quarantine():
    """Quarantine memories by source_id or specific key."""
    if not _HAS_COGMEM:
        return jsonify({"error": "cognitive_memory module not available"}), 501
    data = request.get_json(silent=True) or {}
    source_id = data.get('source_id')
    specific_key = data.get('key')
    reason = data.get('reason', 'manual_quarantine')
    if not source_id and not specific_key:
        return jsonify({"error": "source_id or key required"}), 400
    cm = get_cognitive_memory()
    result = cm.memory_quarantine(source_id=source_id, specific_key=specific_key, reason=reason)
    return jsonify({"status": "ok", **result})


@insights_bp.route('/api/memory/health')
@login_required
def api_memory_health():
    """Return cognitive memory health (counts, chain status)."""
    if not _HAS_COGMEM:
        return jsonify({"error": "cognitive_memory module not available"}), 501
    cm = get_cognitive_memory()
    return jsonify({"status": "ok", **cm.health()})


# ── Weekly self-improvement ────────────────────────────────────

@insights_bp.route('/api/self-improvement/latest')
@login_required
def api_self_improvement_latest():
    """Most recent weekly self-improvement report (or null), plus past week ids."""
    from agent_friday.services.introspection import (
        latest_self_improvement_report, list_self_improvement_reports)
    return jsonify({
        "status": "ok",
        "report": latest_self_improvement_report(),
        "weeks": list_self_improvement_reports(),
    })


@insights_bp.route('/api/self-improvement/run', methods=['POST'])
@login_required
def api_self_improvement_run():
    """Kick off a self-improvement report now (manual trigger, any weekday).

    Runs in a background thread and returns immediately — the work surfaces as a
    floating process orb (see generate_self_improvement_report), and the report
    is readable via /api/self-improvement/latest once the orb completes. Uses the
    same reflection + notification path as the scheduled Sunday job.

    Pass {"wait": true} to block until the report is ready and return it inline
    (used by tests and any caller that wants the result synchronously).
    """
    from agent_friday.services.introspection import generate_self_improvement_report
    from agent_friday.services.notifications import _self_reflect, _notify_self_improvement
    data = request.get_json(silent=True) or {}
    try:
        limit = int(data.get('limit', 30))
    except (TypeError, ValueError):
        limit = 30

    def _run():
        report = generate_self_improvement_report(limit=limit, reflect=_self_reflect)
        _notify_self_improvement(report, manual=True)
        return report

    if data.get('wait'):
        return jsonify(public_result({"status": "ok", "report": _run()}, "Couldn't run the self-improvement report"))

    def _bg():
        try:
            _run()
        except Exception as e:
            print(f"  [self-improvement] manual run failed: {e}")
    threading.Thread(target=_bg, name="self-improvement-run", daemon=True).start()
    return jsonify({"status": "started",
                    "message": "Self-review started — watch the orb."})


# ── BUILD 3: Dynamic Privilege Rings ───────────────────────────

@insights_bp.route('/api/governance/privilege-log')
@login_required
def api_governance_privilege_log():
    """Return the privilege elevation/consumption log."""
    if not _HAS_DYNRINGS:
        return jsonify({"error": "dynamic_rings module not available"}), 501
    since = request.args.get('since', type=float)
    limit = request.args.get('limit', 200, type=int)
    pm = get_privilege_manager(
        log_path=FRIDAY_DIR / "vault" / "privilege-log.jsonl",
        governance_key_fn=_get_governance_key,
    )
    entries = pm.get_privilege_log(since=since, limit=limit)
    return jsonify({"status": "ok", "entries": entries, "count": len(entries)})


@insights_bp.route('/api/governance/elevate', methods=['POST'])
@login_required
def api_governance_elevate():
    """Request privilege elevation for a tool (Ring 3 requires user confirm)."""
    if not _HAS_DYNRINGS:
        return jsonify({"error": "dynamic_rings module not available"}), 501
    data = request.get_json(silent=True) or {}
    ring = data.get('ring', 0)
    reason = data.get('reason', '')
    tool = data.get('tool', '')
    task_id = data.get('task_id', 'manual')
    user_confirmed = data.get('user_confirmed', False)
    if not tool:
        return jsonify({"error": "tool name required"}), 400
    pm = get_privilege_manager(
        log_path=FRIDAY_DIR / "vault" / "privilege-log.jsonl",
        governance_key_fn=_get_governance_key,
    )
    entry = pm.governance_elevate(ring, reason, tool,
                                   task_id=task_id,
                                   user_confirmed=user_confirmed)
    return jsonify({"status": "ok", **entry})


# ── BUILD 4: AI Bill of Integrity ──────────────────────────────

@insights_bp.route('/api/integrity')
@login_required
def api_integrity():
    """Generate and return a signed integrity manifest."""
    if not _HAS_INTEGRITY:
        return jsonify({"error": "proof_of_integrity module not available"}), 501
    engine = get_integrity_engine(
        friday_dir=FRIDAY_DIR,
        governance_key_fn=_get_governance_key,
    )
    # Gather live data for the manifest
    tool_manifest = [{"name": t, "ring": r} for t, r in TOOL_RINGS.items()]
    vault_status = {}
    try:
        vac = _get_vault_control()
        if vac:
            vault_status = vac.stats()
    except Exception:
        pass
    manifest = engine.sign_manifest(
        tool_manifest=tool_manifest,
        vault_status=vault_status,
    )
    return jsonify({"status": "ok", "manifest": manifest.to_dict()})


@insights_bp.route('/api/integrity/verify', methods=['POST'])
@login_required
def api_integrity_verify():
    """Verify a submitted integrity manifest."""
    if not _HAS_INTEGRITY:
        return jsonify({"error": "proof_of_integrity module not available"}), 501
    data = request.get_json(silent=True) or {}
    manifest_dict = data.get('manifest')
    if not manifest_dict:
        return jsonify({"error": "manifest object required"}), 400
    engine = get_integrity_engine(
        friday_dir=FRIDAY_DIR,
        governance_key_fn=_get_governance_key,
    )
    result = engine.verify_manifest(manifest_dict)
    return jsonify({"status": "ok", **result})

# NOTE: The behavioral-report / behavioral-history / risk-score routes are
# defined once, above (the canonical, test-covered handlers). A second
# @login_required copy used to live here but was dead code — Flask routes to
# the first-registered rule, so the duplicate never executed. Removed to keep
# one source of truth per endpoint.
