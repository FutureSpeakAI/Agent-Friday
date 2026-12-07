"""
FRIDAY Desktop v4.4 — Phase B OS Backend (slim entry point).

The 18k-line monolith was decomposed into:
  • core.py            — Flask app, shared state/globals, auth, settings, vault keys
  • services/*.py       — business logic (model_router, agent/tools, news, calendar,
                          wiki, code, creations, voice, notifications, …)
  • routes/*.py         — one Flask Blueprint per domain (chat, voice, news, …)

This file just wires them together: register blueprints, start the background
daemons, and run the dev server. Powered by FutureSpeak.AI
"""
import os
import sys
import threading
import logging
import time as _diag_time

_DIAG_T0 = _diag_time.monotonic()        # a diagnostic start's timeline counts from here

# A Friday Bundle restore cut off by a crash or a power cut is finished (its
# folders were swapped) or rolled back (they were not) before anything else
# here imports a module that writes to the data folder (services/friday_bundle).
# A start that finds a restore running, or a journal it cannot use with the
# folder missing, stops: starting would make a fresh, empty Friday where the
# owner's folder belongs.
if __name__ == '__main__':
    try:
        from agent_friday.services import friday_bundle as _fb_boot
        _rr = _fb_boot.recover_interrupted_restore()
    except Exception as _rr_err:
        print(f"  Restore: the check for an interrupted restore failed ({_rr_err}); not starting.")
        sys.exit(3)
    if _rr:
        print("  Restore: an interrupted restore was %s (%s)"
              % ({"forward": "finished", "back": "rolled back", "swept": "cleaned up"}.get(_rr.get("rolled"), "left as it was"),
                 _rr.get("bundle_id") or _rr.get("why") or ""))
        if _rr.get("stop"):
            print("  Restore: Friday is not starting on this data folder yet.")
            sys.exit(3)

# A diagnostic start (`friday diagnose`, or chosen on the Doctor page for the
# next start; services/diagnostic_start.py): safe mode for this start, a start
# timeline counted from the top of this file, and a Doctor report. Decided here,
# before the migration check and before safe mode is first asked about.
_diag = None
if __name__ == '__main__':
    try:
        from agent_friday.services import diagnostic_start as _diag
        if _diag.claim_next_start():
            _diag.set_origin(_DIAG_T0)
            _diag.start_watch()
            print("  DIAGNOSTIC START: safe mode for this start; a Doctor report follows "
                  "once the page is serving.")
        else:
            _diag = None
    except Exception:
        _diag = None

# The data folder is brought to this Friday's schema (services/migrations.py),
# after any interrupted restore is settled and before anything else uses it. A
# migration that fails puts its files back and this start is safe mode: Friday
# never runs on a half-migrated folder.
if __name__ == '__main__':
    try:
        from agent_friday.services import migrations as _mig_boot
        _mr = _mig_boot.run_pending()
    except Exception as _mr_err:
        _mr = {"ok": False, "safe_mode": True,
               "why": "the migration check failed (%s)" % type(_mr_err).__name__}
        try:                             # a check that cannot run is a failed upgrade too
            from agent_friday.services import safe_mode as _sm_mig
            _sm_mig.set_next_start(True, reason=_sm_mig.MIGRATION_FAILED)
        except Exception:
            pass
    if _mr:
        print("  Migrations: %s" % (("schema %s -> %s" % (_mr.get("from"), _mr.get("to")))
                                   if _mr.get("ok") else _mr.get("why")))
        if _mr.get("stop"):
            print("  Migrations: Friday is not starting on this data folder yet.")
            raise SystemExit(3)
        if _mr.get("safe_mode"):
            os.environ["FRIDAY_SAFE_START"] = "1"           # this start only
            print("  Migrations: starting in safe mode.")
    if _diag is not None:
        _diag.note_migrations(_mr)
        _diag.mark("migrations", ran=bool(_mr))

# Native thread pools are sized when their library first loads, so the caps
# go in before anything heavy is imported (services/thread_caps.py).
try:
    from agent_friday.services import thread_caps as _thread_caps
    _thread_caps.apply()
except Exception:
    pass

# No console windows from child processes. Friday shells out constantly — git,
# powershell, ffmpeg, nvidia-smi, the credential helpers, the MCP clients — and
# on Windows each one flashes a console unless told otherwise, and dozens of
# subprocess calls in this tree pass no `creationflags` at all. This sets the
# default once, before `core` imports anything that can spawn, rather than
# editing every call site and missing the next one.
try:
    from agent_friday.services.no_console import install as _install_no_console
    _install_no_console()
except Exception:
    pass

# Crash forensics, armed before anything heavy is imported.
#
# A native crash (an access violation in python313.dll, a Rust abort in
# hf_xet.pyd) surfaces as a WerFault console window on the desktop, and WER
# names a fault offset in a DLL and nothing about which of Friday's several
# dozen Python processes it was, or what it was doing
# (see services/crash_forensics.py).
#
# Both halves must run before `core` imports: faulthandler so a crash during
# the heavy import chain is still caught, and HF_HUB_DISABLE_XET because
# huggingface_hub reads it at import time and core pulls it in transitively
# (transformers, sentence-transformers, faster-whisper, kokoro, nemo).
#
# Wrapped, because a diagnostic that can stop the app from booting is worse
# than the silence it replaces.
try:
    from agent_friday.services import crash_forensics as _crash
    _crash.disable_hf_xet()
    _crash.install()
except Exception:
    pass

# Zero telemetry (local voice spec §6): huggingface_hub reads these at import
# time. Telemetry pings are off for the whole process. HF_HUB_OFFLINE is NOT
# set process-wide, because first-run model fetches the owner starts
# (faster-whisper checkpoints, the embedder) go through the hub; the voice
# stack's own files are vendored and pinned (services/voice_artifacts.py) and
# its worker processes run offline (services/voice_workers.py).
os.environ.setdefault("HF_HUB_DISABLE_TELEMETRY", "1")
os.environ.setdefault("DO_NOT_TRACK", "1")

import agent_friday.core as core

_log = logging.getLogger("friday.server")
from agent_friday.core import app, sock, _TESTING

# Explicit imports from the defining modules — the star-import cascade is
# gone. Anything else addressed as `server.<name>` (tests, user scripts) is
# resolved by the module __getattr__ facade at the bottom of this file.
from agent_friday.core import (
    CHAT_HISTORY_FILE,
    CREATIONS_DIR,
    FRIDAY_DIR,
    FRIDAY_PASSWORD,
    WIKI_DIR,
    _HAS_BEHAVIORAL_MONITOR,
    _load_settings,
    get_behavioral_monitor,
)  # noqa: E501
from agent_friday.services.agent import (
    _get_vault_key,
    _mcp_boot,
    _migrate_vault_plaintext,
    _start_kill_hotkey,
)  # noqa: E501
from agent_friday.services.model_router import (
    _generate_wiki_indexes,
    _load_recent_session_summary_on_startup,
)  # noqa: E501
from agent_friday.services.news_engine import (
    _news_archiver_loop,
)  # noqa: E501
from agent_friday.services.notifications import (
    _network_monitor_loop,
    _notification_trigger_loop,
)  # noqa: E501
from agent_friday.services.scheduler import start_scheduler
from agent_friday.services.predictive_workspaces import (
    _predictive_prewarm_loop,
    _prewarm_predicted_boot,
)  # noqa: E501
from agent_friday.services.voice_engine import (
    _notif_engine,
)  # noqa: E501

# ── Blueprints — auto-discovered from routes/*.py ─────────────────────────
# Adding a new route file is now a single-file operation: create
# routes/my_feature.py with a Blueprint named *_bp and it registers itself
# automatically on the next server start.  No manual import needed here.
import importlib as _importlib
from pathlib import Path as _Path
from flask import Blueprint as _Blueprint

# Explicit route-module manifest — the source of truth for the FROZEN (.exe)
# build. In a normal source run, pkgutil auto-discovers the routes/ directory
# (so a new route file is zero-touch), but a PyInstaller onefile has no loose
# .py files to enumerate — the modules live in the packed archive — so filesystem
# and TOC enumeration both come back empty and the entire API 404's. This list
# is the frozen fallback. tests/unit/test_blueprint_discovery.py fails if it
# drifts from the actual routes/ directory, so it can't silently go stale.
ROUTE_MODULES = [
    'actions', 'agent_workspaces', 'activity', 'api_v1', 'ai_history_import', 'first_synthesis', 'arbiter', 'artifacts', 'avatar', 'codebases', 'publish', 'ambient',
    'briefing_sections',
    'browser', 'budget_policy', 'calendar', 'channels', 'chat', 'cloud_voice_routes', 'code', 'compute',
    'connect_services', 'connectors', 'contacts', 'content_pipeline', 'context', 'conversations', 'control', 'core_memory', 'core_routes', 'desktop',
    'costs', 'creations', 'creative_pipeline', 'crew', 'crew_rooms', 'defederation', 'doctor', 'documents', 'domains', 'dreaming', 'ext_security', 'federation',
    'finance_health', 'futurespeak', 'goals', 'gmail_send', 'google', 'google_accounts', 'hooks', 'import_staging', 'inbox_cleanup', 'insights',
    'instructions', 'intelligence', 'jobs', 'lanes', 'liquid_views', 'knowledge_graph', 'laya_learning', 'laya_settings', 'learning', 'ledger', 'library', 'liveness', 'local_address', 'locks', 'media', 'meetings', 'memory_forget', 'memory_proposals',
    'memtrace', 'messages', 'models_screen', 'news', 'notifications', 'orchestrator', 'owner_security', 'ownership', 'persona', 'phone',
    'platform', 'podcasts', 'privacy_consent', 'privacy_map', 'projects', 'remote_image', 'research', 'residency', 'scheduler', 'seat_gate',
    'setup_chat', 'sites', 'skills', 'soul', 'sovereignty_setup', 'startup_report', 'studio_files', 'tasks', 'tasks_inbox', 'todos', 'traces',
    'work_plan', 'updates', 'user_model', 'voice', 'voice_context', 'wiki', 'work_log', 'workflows',
    'workspace_bundles', 'workspace_studio', 'workspace_undo',
]

# ── Blueprint criticality ─────────────────────────────────────────────────
# Which route modules the app genuinely cannot run without. Deliberately
# SHORT. A blanket 'any failure is fatal' rule would let one optional module
# with a missing optional dependency brick a stranger's whole install - worse
# than the silence it replaces. Everything not listed here is OPTIONAL: it may
# fail, but it must announce itself (see _enforce_blueprint_policy).
#
# NOTE: 'jobs' (the career pipeline) is deliberately OPTIONAL despite being
# actively used, because its deps live outside the installed package and a
# pip-install user legitimately cannot have them. It must be LOUD, not fatal.
REQUIRED_ROUTE_MODULES = frozenset({
    'core_routes',   # /api/health, /api/models - the app is dead without it
    'chat',          # the primary interaction surface
})

# Human-readable names for degradation messages. A user should never be shown
# 'routes/jobs.py failed to import'; they should be told the career pipeline
# is unavailable.
ROUTE_LABELS = {
    'jobs': 'Career pipeline',
    'chat': 'Chat',
    'core_routes': 'Core API',
    'voice': 'Voice',
    'calendar': 'Calendar',
    'news': 'News',
    'creations': 'Creations',
    'creative_pipeline': 'Creative pipeline',
    'content_pipeline': 'Content pipeline',
    'scheduler': 'Scheduler',
    'notifications': 'Notifications',
    'phone': 'Phone',
}

# Populated by _discover_and_register_blueprints; consumed by the policy
# enforcer, /api/startup-report and tests/api/test_blueprint_discovery.py.
BLUEPRINT_REPORT: dict = {'registered': [], 'skipped': [], 'blueprint_count': 0}


def network_bind_warning(bind_host: str) -> list:
    """The box printed at start-up when FRIDAY_BIND_HOST is not loopback.

    That switch is a developer option, not a way to use Friday from a phone or a
    laptop: there is no pairing, no per-device rights and no way to remove one
    device, and anyone signed in acts as the owner for everything except a press
    on an approval card, which counts only on this PC's own screen. The supported
    design for other devices is a separate paired gateway, not this bind."""
    width = 62
    rows = [
        "UNSAFE: FRIDAY_BIND_HOST is a developer-only switch",
        "",
        "FRIDAY_BIND_HOST=%s" % str(bind_host)[:43],
        "puts Friday on the network. It is NOT a supported way to",
        "use Friday from a phone or laptop, and it is not safe on a",
        "network other people use:",
        "  - every signed-in device can read your conversations,",
        "    mail, files and vault, and acts as you;",
        "  - one shared password, no pairing, no way to remove a",
        "    single device;",
        "  - pressing Approve on a card (send, pay, run a command,",
        "    website plans) counts only on THIS PC's screen; a tap",
        "    from another device approves nothing. Typed, spoken",
        "    and text-message replies follow their own rules.",
        "",
        "Unset FRIDAY_BIND_HOST to go back to this PC only.",
    ]
    out = ["  ╔" + "═" * width + "╗"]
    for r in rows:
        out.append("  ║  " + r.ljust(width - 2)[:width - 2] + "║")
    out.append("  ╚" + "═" * width + "╝")
    return out


def _route_leaf(dotted: str) -> str:
    """'agent_friday.routes.jobs' -> 'jobs'."""
    return dotted.rsplit('.', 1)[-1]


def _discover_and_register_blueprints(flask_app):
    # Enumerate route modules over the PACKAGE, not a filesystem glob of
    # Path(__file__).parent/"routes": that broke two ways — (1) the repo-root
    # server.py shim exec()s this file so __file__ points at the shim, and (2) a
    # PyInstaller-frozen build has no loose route files on disk. Either way the
    # old glob registered ZERO blueprints and the whole API 404'd. We use
    # pkgutil for source (auto-discovers new files) and fall back to the explicit
    # ROUTE_MODULES manifest when nothing is found (the frozen .exe path).
    import pkgutil
    import agent_friday.routes as _routes_pkg
    _prefix = _routes_pkg.__name__ + "."
    _names: set = set()
    try:
        for _mi in pkgutil.iter_modules(_routes_pkg.__path__, _prefix):
            _leaf = _mi.name.rsplit(".", 1)[-1]
            if not _leaf.startswith("_"):
                _names.add(_mi.name)
    except Exception:
        pass
    if not _names:
        _names = {_prefix + _n for _n in ROUTE_MODULES}
    _registered: list = []
    _failed: list = []
    for _name in sorted(_names):
        try:
            _mod = _importlib.import_module(_name)
        except Exception as _e:
            _failed.append((_name, str(_e)))
            _log.warning("failed to import %s: %s", _name, _e)
            continue
        for _val in vars(_mod).values():
            if isinstance(_val, _Blueprint) and _val not in _registered:
                flask_app.register_blueprint(_val)
                _registered.append(_val)
    if _failed:
        _log.warning("Blueprint auto-discovery: %d registered, %d skipped",
                     len(_registered), len(_failed))
    # Record the outcome instead of only logging it. A WARNING alone can hide a
    # missing capability for weeks of restarts. Degradation must cost
    # something visible, so the result becomes enforceable, servable and
    # testable rather than a line in a file nobody opens.
    global BLUEPRINT_REPORT
    _failed_leaves = {_route_leaf(_n) for _n, _ in _failed}
    BLUEPRINT_REPORT = {
        'registered': sorted(_route_leaf(_n) for _n in _names
                             if _route_leaf(_n) not in _failed_leaves),
        'skipped': [{'module': _route_leaf(_n), 'error': _err}
                    for _n, _err in _failed],
        'blueprint_count': len(_registered),
    }
    return _registered

_discover_and_register_blueprints(app)


def _register_warm_caches():
    """Declare the slow reads worth having ready before anyone asks.

    Measured: build_catalog() is 18.9 s for 598 models, and a GET
    /api/models that calls it synchronously times out the model picker, which
    then cannot be used to change seats. Warmed here, persisted across restarts
    by services/warm_cache, refreshed behind the request.

    Registration is cheap and synchronous; WARMING is a background thread, so
    this cannot delay the server binding its port. That distinction is the
    whole ask: "running in the background so it doesn't stop the UI from
    launching".

    Add slow workspace reads here as they are measured. Deliberately NOT a
    blanket sweep of every endpoint: a cache over something already fast buys
    nothing and costs a staleness bug.
    """
    try:
        from agent_friday.services import warm_cache
    except Exception as _e:
        _log.warning("warm cache unavailable: %s", _e)
        return
    try:
        from agent_friday.services.model_catalog import build_catalog
        warm_cache.register("model_catalog", build_catalog, ttl_s=900.0)
    except Exception as _e:
        _log.warning("model catalog not registered for warming: %s", _e)
    if not _TESTING:
        warm_cache.start_warming()


_register_warm_caches()


def _register_decision_backends():
    """Make the Laya backends SELECTABLE, and warm one only if it was selected.

    Two separate things, kept separate on purpose.

    REGISTERING is cheap and unconditional. `laya_backend` imports `laya` -
    and therefore torch and transformers - lazily inside `_load_now`, so
    importing this module costs nothing and pulls no ML stack. A machine with
    no torch installed reaches the `except` below, logs once, and runs exactly
    as it does today.

    WARMING costs ~45 s of CPU and ~800 MB resident, so it happens only when
    something actually asked for Laya - as the deciding backend or as the
    shadow, or for the optional chat preparation pilot. Loading a model nobody
    selected would be a tax on every start.

    Neither of these changes a verdict. `decisions.DEFAULT_BACKEND` stays
    `keyword`, and an unrecognised name in settings already falls back to it
    loudly, so a Laya that fails to register degrades to today's behaviour
    rather than to an open gate.
    """
    try:
        from agent_friday.services import laya_backend
        laya_backend.register()
    except Exception as _e:
        _log.info("laya decision backends unavailable (%s) - "
                  "decisions stay on the keyword scan", _e)
        return
    if _TESTING:
        return
    try:
        from agent_friday.services import decisions
        wanted = {decisions.active_backend(), decisions.shadow_backend()}
        # Where the gate starts, so every later change has a known origin.
        _gate = {"decision_backend": decisions.active_backend(),
                 "decision_shadow": decisions.shadow_backend() or "",
                 "outward_reads": str((_load_settings() or {}).get("outward_reads") or "")}
        decisions.record_gate_event("boot", to=_gate,
                                    to_mode=decisions._mode_name(_gate))
        from agent_friday.governance import action_gate as _ag
        decisions.record_policy_if_changed(_ag._outward_reads_policy())
        pilot_enabled = (_load_settings() or {}).get("laya_pilot_enabled") is True
        if wanted & {"laya", "laya-union"} or pilot_enabled:
            laya_backend.start_warming()
    except Exception as _e:
        _log.warning("could not decide whether to warm laya: %s", _e)


def _start_ml_preload():
    """Import the shared ML stack once, first, on its own thread.

    Laya's warm-up, the privacy classifier's embedder, Kokoro and the prewarm
    all import transformers during boot. They now share one import lock
    (services/ml_imports), and this preload does the first, expensive import
    before any of them, so the lazily built namespace is finished by the time
    they arrive. Its outcome is in /api/health (privacy_classifier.ml_preload).
    """
    if _TESTING:
        return
    def _run():
        from agent_friday.services import ml_imports
        ml_imports.preload()
    threading.Thread(target=_run, daemon=True, name="ml-preload").start()


_start_ml_preload()
_register_decision_backends()


# ── Back-compat facade (PEP 562) ──────────────────────────────────
# The star-import cascade used to make every app symbol addressable as
# `server.<name>`; the test suite and user scripts rely on that. Resolve
# missing attributes against the layer modules in the cascade's original
# shadowing order (highest layer wins, core last).
_FACADE_MODULES = (
    "agent_friday.services.notifications", "agent_friday.services.ambient_awareness",
    "agent_friday.services.futurespeak", "agent_friday.services.misc_engine",
    "agent_friday.services.predictive_workspaces", "agent_friday.services.voice_engine",
    "agent_friday.services.agent", "agent_friday.services.creations", "agent_friday.services.news_engine",
    "agent_friday.services.code_engine", "agent_friday.services.model_router",
    "agent_friday.services.calendar_engine", "agent_friday.services.wiki_engine", "agent_friday.core",
)


def __getattr__(name):
    import importlib
    for _mod_name in _FACADE_MODULES:
        _m = sys.modules.get(_mod_name)
        if _m is None:
            try:
                _m = importlib.import_module(_mod_name)
            except Exception:
                continue
        if hasattr(_m, name):
            return getattr(_m, name)
    raise AttributeError(f"module 'server' has no attribute {name!r}")


def _residency_boot():
    """Plan the machine, bind the plan to capability_routing, boot the GPU.

    Every step is individually tolerant. The ordering matters:

    1. **Bind before booting.** The binding is what dispatch reads; the boot
       is what makes VRAM match it. Binding first means that even if the GPU
       work fails, the seats still point somewhere real.
    2. **Gate-checked binding.** `seat_binding` refuses to seat a local model
       that is not dual-green, so a plan can never hand dispatch a model it
       will refuse at runtime.
    3. **`embedding` is never bound** — D5 gates that on a re-index path that
       does not exist, and the mismatch fails silently as memory loss.
    """
    try:
        from agent_friday import core as _core
        from agent_friday.services import hardware_profile as _hwp
        from agent_friday.services import residency_catalog as _rc
        from agent_friday.services import residency_arbiter as _ra
        from agent_friday.services import seat_binding as _sb
    except Exception as e:                       # pragma: no cover - import guard
        print(f"  Residency: unavailable ({e})")
        return

    try:
        profile = _hwp.get()
        entries = _rc.installed_entries(profile)
        arb = _ra.Arbiter(profile=profile, entries=entries)
        settings = _core._load_settings() or {}
        # Plan AROUND what the user chose, rather than planning without them
        # and then overwriting their choice. Where a choice cannot be seated the plan
        # records a refusal with its reason (visible in /api/residency/status),
        # which is the honest outcome; silently seating something else leaves
        # a plan and a dispatcher that disagree.
        plan = arb.compute_plan(_sb.overrides_from_settings(settings))
        print("  Residency: %s" % _hwp.summary(profile))
        import copy as _copy
        before = _copy.deepcopy(settings)
        prop = _sb.apply(plan, settings)
        if prop.get("changes") and _core._is_degraded_settings(before):
            # Seats bound over a failed read's values (perhaps the factory
            # defaults) are not the owner's; the next boot binds again.
            print("  Residency: settings.json could not be read; "
                  "the binding is not saved")
        elif prop.get("changes"):
            # Only what the binding changed: the loaded dict may carry the
            # offline overlay, and that is not the binding's to persist.
            _core._save_settings(_core._settings_delta(before, settings))
        print("  Residency seats:\n%s" % _sb.describe(prop))
    except Exception as e:
        print(f"  Residency: planning/binding failed ({e})")
        # LOGGED too, like a failed boot below: this return leaves no Arbiter,
        # so no local seat is ever launched (12-04 .. 12-05, '0+cpu').
        logging.getLogger("friday.residency").warning(
            "residency planning failed, no Arbiter and no local seat: %s", e)
        return

    try:
        _ra.ARBITER = arb                        # process-wide handle
        arb.boot()
        print("  Residency: booted to plan (%s)" % arb.state)
    except Exception as e:
        # A failed boot leaves the seats bound and the machine usable; the
        # arbiter reports DEGRADED rather than the server refusing to start.
        print(f"  Residency: boot failed, seats still bound ({e})")
        # LOGGED as well as printed. Everything above goes to stdout, which the
        # tray sends to DEVNULL, so a boot that failed would otherwise leave
        # no trace anybody could find while every local call quietly went to
        # Ollama instead of the pinned seat.
        logging.getLogger("friday.residency").warning(
            "residency boot failed, seats still bound: %s", e)

    # WHERE DO LOCAL CALLS ACTUALLY GO. Not where the plan says; where the
    # sockets are. A seat that never came up is indistinguishable at the call
    # site from one that is working, so the answer is written down once, at
    # boot, naming the endpoint and the model answering on it.
    try:
        from agent_friday.services.local_call import log_dispatch_table
        # LLM seats only. `stt`, `tts` and `image` are a cpu-service and a
        # ComfyUI process; they are not reachable at an OpenAI-style endpoint
        # by design, so probing them would report three permanent failures and
        # teach everyone to ignore the line.
        _llm = {"llama-server", "ollama"}
        seats = [s for s in ((arb.plan or {}).get("seats") or {}).values()
                 if isinstance(s, dict) and s.get("model_id")
                 and s.get("backend") in _llm]
        wanted = [s["model_id"] for s in seats]
        # Only pinned/resident seats are supposed to be up at boot. A leased
        # seat is absent until something leases it, which is not a fault.
        expect_up = {s["model_id"] for s in seats
                     if s.get("status") in ("pinned", "resident")}
        rows = log_dispatch_table(wanted, expect_up=expect_up)
        # MODELS, not seats. `log_dispatch_table` dedupes by name, and roles
        # share models heavily (a dozen plan roles can use four distinct
        # local models). Calling the deduped count "seats" makes a normal
        # seat map look like it has halved.
        reachable = sum(1 for r in rows if r["route"] in ("seat", "daemon"))
        blind = [r["model"] for r in rows
                 if r["route"] == "unreachable" and r["model"] in expect_up]
        print("  Residency dispatch: %d/%d local model(s) reachable across "
              "%d LLM seat(s)%s"
              % (reachable, len(rows), len(seats),
                 (", UNREACHABLE: " + ", ".join(sorted(blind))) if blind else ""))
    except Exception as e:
        logging.getLogger("friday.residency").warning(
            "could not audit local dispatch: %s", e)


if _diag is not None:
    _diag.mark("imports")

# ── Background daemons (skipped under FRIDAY_TESTING=1) ───────────
if not _TESTING:
    # Stop everything (services/global_stop) survives a restart: read it FIRST, before
    # anything below can start work (reconcile, publishing, the scheduler). A state that
    # cannot be read boots stopped: Resume is one press away.
    try:
        from agent_friday.services import global_stop as _global_stop
        if _global_stop.load_on_boot().get("stopped"):
            print("  Stop everything: STILL STOPPED from before the restart; press Resume to let work run")
    except Exception as _gs_err:
        import agent_friday.core as _core_gs
        _core_gs.GLOBAL_STOP.set()
        print(f"  Stop everything: state not read ({_gs_err}); starting STOPPED")
    # Safe mode (services/safe_mode.py): extensions and the cloud off, so Friday
    # can be repaired. Decided once for this process; each part below asks.
    from agent_friday.services import safe_mode as _safe
    if _safe.active():
        _safe.install_network_guard()
        if _safe.state().get("how") == "failed_starts":
            # entered because starts kept failing: it stays until the owner
            # leaves it, so one good safe start does not slip back out
            _safe.set_next_start(True)
        print("  SAFE MODE (%s): extensions and the cloud are off, schedules are "
              "paused, outward actions are held. Doctor: http://localhost:<port>/doctor. %s"
              % (_safe.state().get("why"),
                 "Leave it there with a press, then restart."
                 if _safe.marker_reason() == _safe.MIGRATION_FAILED
                 else "Leave it there or with `friday safe-mode off`, then restart."))


    # Plaintext .env / secrets.yaml an older release left beside the app: their
    # keys go into the credential store, the file is kept encrypted, the
    # plaintext is removed (services/legacy_key_files). Before the load below, so
    # an imported key is live on this boot. Never raises.
    try:
        from agent_friday.services.legacy_key_files import migrate as _migrate_legacy_keys
        _migrate_legacy_keys()
    except Exception:
        pass
    # Provider keys in start.bat / launch_now.bat / friday_startup.bat go into the
    # credential store; the lines are blanked in place (services/launch_script_keys).
    try:
        from agent_friday.services.launch_script_keys import migrate as _migrate_launch_keys
        _migrate_launch_keys()
    except Exception:
        pass
    # Windows: Low-integrity processes (the code sandbox, read-only commands) are
    # kept out of Friday's state folder by a mandatory label; her output folders in
    # it stay readable (services/code_sandbox.fence_from_low). In the background:
    # labelling walks the folder. A failure is logged; the command rules still hold.
    def _fence_state_folder():
        try:
            from agent_friday.services import code_sandbox as _sbx
            from agent_friday.services import path_policy as _pp
            _state = _Path(FRIDAY_DIR)
            _open = [d for d in _pp.output_dirs() if _pp._within(d, _state.resolve(strict=False))]
            if _sbx.fence_from_low(_state, _open):
                print("  [sandbox] Friday's state folder is closed to Low-integrity processes")
        except Exception as _fe:
            print(f"  [sandbox] could not label Friday's state folder: {_fe}")
    threading.Thread(target=_fence_state_folder, name="fence-state", daemon=True).start()

    if _diag is not None:
        _diag.mark("safe_mode", active=bool(_safe.active()))
    # Decrypt any onboarding-stored provider API keys into the environment so
    # provider availability + the SDK clients see them (no plaintext in settings).
    try:
        from agent_friday.services.credential_store import bootstrap_provider_env_detail
        _pk_detail = bootstrap_provider_env_detail()
        # Constants core computed at import (GEMINI_API_KEY) take a key that
        # moved out of start.bat and is now in the store.
        try:
            from agent_friday.services.launch_script_keys import refresh_core_constants
            refresh_core_constants()
        except Exception:
            pass
        # Gate on candidates existing at all, not on the count that
        # succeeded: printing only a nonzero success count means a run where
        # every stored key fails to decrypt prints NOTHING, the least visible
        # way this can fail.
        if _pk_detail["candidates"]:
            _msg = (f"  Provider keys: {_pk_detail['loaded']}/"
                    f"{_pk_detail['candidates']} decrypted from encrypted store")
            if _pk_detail["unreadable"]:
                _msg += (f" -- UNREADABLE: {', '.join(_pk_detail['unreadable'])} "
                         f"(reconnect via Settings)")
            print(_msg)
    except Exception as _pk_err:
        print(f"  Provider keys: skipped ({_pk_err})")
    # Published pages (services/publish_hosting): after a restart the static
    # server and its tunnel come back only when something is published and the
    # owner's switch is on. Nothing is started for an empty folder.
    try:
        from agent_friday.services import publish_hosting as _ph
        from agent_friday.services import publish_web as _pw
        if _safe.allows("publish_hosting") and _pw.list_published() and _ph.enabled():
            _ph.ensure_started()
    except Exception as _ph_err:
        print(f"  Published pages: hosting not started ({_ph_err})")

    # The action ledger (services/action_ledger.py): bring any receipts still
    # in the legacy receipt files (one per part of Friday) into the one chain, then
    # check every line once, so a break found now is on Activity and holds
    # outward actions from the first one.
    def _ledger_boot():
        try:
            from agent_friday.services import action_ledger as _al
            # check what is there before anything is written to it
            _al.verify(force=True, migrate=False)
            _al.migrate_legacy()
            rep = _al.verify(force=True)
            if not rep.get("ok"):
                print(f"  Action ledger: {rep.get('open_problem_count')} break(s) to review in Activity; outward actions held")
        except Exception as _al_err:
            print(f"  Action ledger: could not be checked at start ({_al_err})")
        # A22: entries past the retention period (Settings, 2 years by
        # default) move into the encrypted archive, never deleted; then once a day.
        while True:
            try:
                _out = _al.archive_old()
                if _out.get("archived"):
                    print(f"  Action ledger: {_out.get('records')} older entries archived (through {_out.get('through')})")
            except Exception as _ar_err:
                print(f"  Action ledger: archive step skipped ({_ar_err})")
            __import__("time").sleep(86400)
    threading.Thread(target=_ledger_boot, daemon=True, name="action-ledger-boot").start()

    # Scheduled Friday Bundles and the restore rehearsal (services/backup_schedule.py,
    # §27.4): off until the owner turns them on; checked every 15 minutes. Kept in
    # safe mode (a backup is part of repairing Friday).
    def _backup_schedule_loop():
        from agent_friday.services import backup_schedule as _bs
        from agent_friday.services import doctor_weekly as _dw0   # hears off-the-record ends
        _dw0.install_hooks()
        __import__("time").sleep(120)
        while True:
            try:
                _bs.tick()
            except Exception as _bs_err:
                print(f"  Scheduled bundles: skipped ({_bs_err})")
            try:
                # the weekly Doctor ask (A3): a quiet card at most once a week; it sends nothing
                from agent_friday.services import doctor_weekly as _dw
                _dw.tick()
            except Exception:
                pass
            try:
                # the first backup offer (§34.4-9): a quiet card until scheduled bundles are on
                from agent_friday.services import first_backup as _fb
                _fb.tick()
            except Exception:
                pass
            __import__("time").sleep(900)
    threading.Thread(target=_backup_schedule_loop, daemon=True, name="backup-schedule").start()

    # Adopt whatever was running when the previous process died.
    #
    # Storage survived a restart; execution never did — a research commission
    # sat frozen at `grinding` while the app that started it had restarted
    # around it. Structured work resumes at its recorded stage; free-form work
    # is reported interrupted into the conversation that asked for it. Never
    # silence: a job that stopped has to say it stopped.
    try:
        from agent_friday.services import reconcile as _reconcile
        if _safe.allows("reconcile_resume"):
            threading.Thread(target=_reconcile.run_at_boot, daemon=True,
                             name="boot-reconcile").start()
    except Exception as _rc_err:
        print(f"  Reconciliation: unavailable ({_rc_err})")

    # Models the installer's picker chose: fetched here, with progress, resume
    # and checksum verification, never by the installer itself. A no-op when
    # there is no first-run request.
    try:
        from agent_friday.services import first_run_models as _frm
        if _safe.allows("first_run_models"):
            threading.Thread(target=_frm.run_at_boot, daemon=True,
                             name="first-run-models-boot").start()
    except Exception as _frm_err:
        print(f"  First-run models: unavailable ({_frm_err})")

    # North-star A17: an install from before the daily spending cap shipped on
    # kept its own cap; it gets one card explaining the new cap, once, with a
    # press to set it (services/spending_caps).
    try:
        from agent_friday.services import spending_caps as _sc
        threading.Thread(target=_sc.push_daily_cap_card_if_pending, daemon=True,
                         name="daily-cap-card").start()
    except Exception as _sc_err:
        print(f"  Daily spending cap card: unavailable ({_sc_err})")
    # The key store's root key is wrapped with Windows DPAPI by default; an older unwrapped one is moved here, once,
    # with a receipt (services/keystore.migrate_default_wrap). Never raises: a failure leaves the file as it was.
    try:
        from agent_friday.services import keystore as _ks
        _ks_result = _ks.migrate_default_wrap()
        if _ks_result == "migrated":
            print("  Key store: the root key is now protected by your Windows account.")
    except Exception as _ks_err:
        print(f"  Key store wrap: unavailable ({type(_ks_err).__name__})")
    # A21: an install that finished setup before the key store passphrase became the default
    # is offered it once, on a card (services/keystore_offer). Never forced.
    try:
        from agent_friday.services import keystore_offer as _ko
        threading.Thread(target=_ko.push_card_if_pending, daemon=True,
                         name="keystore-offer-card").start()
    except Exception as _ko_err:
        print(f"  Key store offer: unavailable ({type(_ko_err).__name__})")

    threading.Thread(target=_start_kill_hotkey, daemon=True).start()
    # Closed-loop learning: nightly SkillOpt auto-research at 3:30 AM Central is
    # disabled for general release; re-enable once there are 50+ skills.
    # register_daily_job("skillopt-nightly", 3, 30, _skillopt_nightly)

    # Internal scheduler (Part A) — generalizes the old daily-only loop to
    # interval/daily/weekly triggers with a user-editable registry, run history,
    # and retries. Registers built-ins, seeds/reconciles schedules.json, and
    # starts the 60s tick thread (replaces _register_default_daily_jobs +
    # _daily_scheduler_loop).
    #
    # Content pipeline publisher (docs/design/implemented/content-pipeline-spec.md §6.2): register
    # the content_publisher/content_analytics builtin tasks BEFORE the scheduler
    # seeds schedules.json so they materialize on first run. Tolerant while the
    # publisher module lands — a missing/broken module never blocks boot.
    try:
        from agent_friday.services import publisher as _content_publisher
        if _safe.allows("publisher"):
            _content_publisher.start()
    except Exception as _cp_err:
        print(f"  Content publisher: skipped ({_cp_err})")
    # Task journal (docs/design/active/task-visibility.md TV8): rebuild the
    # task cache from disk and mark whatever the previous process left
    # running as interrupted — BEFORE the scheduler can spawn new work, so a
    # chain step whose task died is seen as such rather than re-queued blind.
    try:
        from agent_friday.services.agent import _restore_tasks_from_journal
        _tj_summary = _restore_tasks_from_journal()
        _n_int = len(_tj_summary.get("interrupted") or [])
        print(f"  Task journal: {_tj_summary.get('loaded', 0)} task record(s) restored"
              + (f", {_n_int} marked interrupted" if _n_int else ""))
    except Exception as _tj_err:
        print(f"  Task journal: restore skipped ({_tj_err})")
    # Goals (north star §17, BD-12): a milestone the previous process left
    # mid-run follows what its task became above — checked if it finished,
    # waited on if it was safely resumed, held for the owner otherwise. Never
    # re-dispatched. AFTER the task journal, BEFORE the scheduler's first tick.
    # Like the task-resume reconcile above, it waits while safe mode is on.
    if _safe.allows("reconcile_resume"):
        try:
            from agent_friday.services import goals as _goals_boot
            _g_summary = _goals_boot.reconcile_on_boot()
            _g_n = len(_g_summary.get("settled") or [])
            if _g_n or _g_summary.get("unreadable"):
                print(f"  Goals: {_g_n} interrupted milestone(s) settled"
                      + (f", {len(_g_summary['unreadable'])} unreadable goal file(s)"
                         if _g_summary.get("unreadable") else ""))
        except Exception as _g_err:
            print(f"  Goals: reconcile skipped ({_g_err})")
    if _safe.allows("scheduler"):
        start_scheduler()
    try:
        from agent_friday.services import call_watch as _call_watch
        if _safe.allows("call_watch"):
            _call_watch.start()
    except Exception as _cw_err:
        print(f"  Call watch: not started ({_cw_err})")

    if _notif_engine and _safe.allows("notifications_loop"):
        threading.Thread(target=_notification_trigger_loop, daemon=True).start()

    # THE EMBEDDER IS LOADED AT BOOT, NOT ON THE USER'S FIRST SENTENCE.
    #
    # `sensitivity_classifier._load_embedder` imports sentence-transformers and
    # builds the exemplar matrix the first time anything asks for an egress
    # classification. Every chat turn asks, through
    # `routing.model_router.needs_vault_access`, so the FIRST turn after a
    # restart would pay for a torch import inline, on the request thread,
    # while the user watches an empty chat box: a turn sitting in
    # `<frozen importlib._bootstrap>` under `sentence_transformers/__init__.py`,
    # with cold turns measured at 104 to 166 seconds against 46 for a warm one.
    #
    # Nothing about that work needs to happen then. It is the same import
    # either way; doing it here means it overlaps the rest of boot and is
    # finished before anyone types. Daemon and best-effort: a machine without
    # sentence-transformers logs its warning here instead of mid-turn, which is
    # also the better place for it.
    # Boot loads it only from the local cache. A model that is not on disk is
    # left for the first feature that needs it, which downloads it with a
    # visible notice (services/embedder_cache.py); startup downloads nothing.
    def _warm_sensitivity_embedder():
        try:
            import time as _time
            from agent_friday.services import embedder_cache as _ec
            if _ec.boot_status() != "cached":
                print("  Sensitivity embedder: " + _ec.STATUS["detail"])
                return
            from agent_friday.services import sensitivity_classifier as _sc
            _t = _time.time()
            if _sc._load_embedder() is not None:
                print("  Sensitivity embedder: ready (%.1fs)"
                      % (_time.time() - _t))
        except Exception as _we:
            print(f"  Sensitivity embedder: unavailable ({_we})")

    threading.Thread(target=_warm_sensitivity_embedder, daemon=True,
                     name="warm-embedder").start()

    # Which requests were already carried out (services/idempotency_index):
    # read once in the background, so the first outward action after boot
    # does not pay for reading the ledger. Best-effort; a lookup builds it
    # otherwise, and one that cannot run refuses nothing.
    try:
        from agent_friday.services import idempotency_index as _idem_index
        _idem_index.warm_in_background()
    except Exception as _ii_e:
        print(f"  Idempotency index: not warmed ({_ii_e})")

    # Persistent news archive: grow the per-day article store on the RSS cadence.
    if _safe.allows("news"):
        threading.Thread(target=_news_archiver_loop, daemon=True).start()

    # Podcast render worker: finishes episodes left mid-render by a restart and
    # renders queued ones when the idle gate allows (services/podcast_engine.py).
    try:
        from agent_friday.services import podcast_engine as _podcast_engine
        if _safe.allows("podcasts"):
            _podcast_engine.start_worker()
    except Exception as _pw_e:
        print(f"  Podcasts: render worker not started ({_pw_e})")

    # Local voice readiness: keeps the stored capability snapshot fresh (a GPU or
    # driver change, a week gone by) and runs wanted measurements as an idle
    # background job through the local scheduler, never during a call
    # (services/local_voice_readiness.py).
    try:
        from agent_friday.services import local_voice_readiness as _lvr
        threading.Thread(target=_lvr.loop, daemon=True, name="local-voice-readiness").start()
    except Exception as _lvr_e:
        print(f"  Local voice readiness: not started ({_lvr_e})")

    # Media library index: built in the background at boot and kept fresh with a
    # cheap periodic change check, so the Library is never an empty grid over a
    # full creations folder (services/media_index.py).
    try:
        from agent_friday.services import media_index as _media_index
        if _safe.allows("media_index"):
            _media_index.start_background()
    except Exception as _mi_e:
        print(f"  Media: library indexer not started ({_mi_e})")

    # The Library: purge what was deleted, find changes while idle and take up the folders that were being
    # read when Friday last stopped (services/library/runtime.py).
    try:
        from agent_friday.services.library import runtime as _library_runtime
        if _safe.allows("library_runtime"):
            _library_runtime.start_background()
    except Exception as _lib_e:
        print(f"  Library: background reading not started ({_lib_e})")

    # Offline-first resilience: probe connectivity every 30s, auto-switch to
    # local inference when offline, flush the queue + refresh feeds when back.
    if _safe.allows("network_monitor"):
        threading.Thread(target=_network_monitor_loop, daemon=True).start()

    # MCP connectors: launch configured MCP servers and register their tools.
    _mcp_boot()

    # Predictive workspaces: pre-warm the workspaces this moment usually wants,
    # then keep them warm as the time-of-day shifts.
    if _safe.allows("predictive_prewarm"):
        threading.Thread(target=_prewarm_predicted_boot, daemon=True).start()
        threading.Thread(target=_predictive_prewarm_loop, daemon=True).start()

    # Ambient connector-health monitoring: watch every connector (Google +
    # MCP) and push a notification on a connected->down edge.
    from agent_friday.services.connectors import connector_health_monitor_loop
    if _safe.allows("connectors"):
        threading.Thread(target=connector_health_monitor_loop, daemon=True).start()

    # Credential sweep: read every credential Friday holds and say what is
    # wrong, hourly and locally.
    #
    # Stranded credentials are not found by anybody noticing a symptom; they
    # turn up when something enumerates a whole class at once. An
    # undecryptable key presents as "no API key set", an MCP token as a broken
    # MCP server, a disabled Google API as working. This is the standing
    # version of that enumeration.
    from agent_friday.services.credential_sweep import sweep_loop
    if _safe.allows("credential_sweep"):
        threading.Thread(target=sweep_loop, daemon=True).start()

    # Residency: compute the placement plan, bind it into capability_routing,
    # and bring the GPU to that plan (decision Q9).
    #
    # Until this existed the whole residency layer governed nothing: the plan
    # sat in golden files while the live server ran gemma4:12b at a 262144
    # context, 71% of it on the CPU — exactly the placement the layer exists to
    # prevent. Seats were reconciled by hand, which is how `reasoning` came to
    # point at a deleted model.
    #
    # Runs on a daemon thread and is FAIL-SOFT by construction: a residency
    # problem must never stop Friday from starting. Opt out with
    # FRIDAY_NO_ARBITER=1.
    if os.environ.get("FRIDAY_NO_ARBITER") != "1" and _safe.allows("model_seats"):
        threading.Thread(target=_residency_boot, daemon=True).start()

    # Machine monitor (docs/design/implemented/headroom.md §4.3): read-only telemetry --
    # GPU utilisation/power/clocks, RAM available, free space on the SYSTEM
    # volume, foreign VRAM occupancy. Samples at boot, then 60s at rest / 5s
    # under a held lease. Boots independently of the Arbiter (it still wants
    # a machine reading under FRIDAY_NO_ARBITER=1) and is itself inert under
    # FRIDAY_TESTING=1 (start_loop()'s own guard, matching every other
    # background loop here).
    try:
        from agent_friday.services import machine_monitor as _mm
        if _safe.allows("machine_monitor"):
            _mm.start_loop()
    except Exception as _mm_err:
        print(f"  Machine monitor: unavailable ({_mm_err})")

    # The situation snapshot's CPU figure (services/situation): the change in
    # cpu_times every few seconds, so a question about load never waits.
    try:
        from agent_friday.services import situation as _situation
        _situation.start_cpu_sampler()
    except Exception as _sit_err:
        print(f"  Situation CPU sampler: unavailable ({_sit_err})")


def _resolve_bind_port():
    """Resolve the port to bind, tolerating an already-in-use port.

    Honours FRIDAY_PORT (default 3000). If that port is busy, scan the next
    few ports for a free one so a second launch (or a leftover process) does
    not crash with a raw traceback. Returns (port, requested, fell_back).
    """
    import socket as _socket
    from agent_friday.paths import configured_server_port
    requested = configured_server_port()

    def _free(p):
        # NOTE: do NOT set SO_REUSEADDR here. On Windows SO_REUSEADDR lets a
        # socket bind a port another socket is actively using, which would make
        # this probe report a busy port as free. A plain bind fails cleanly with
        # EADDRINUSE when the port is taken — exactly what we want to detect.
        with _socket.socket(_socket.AF_INET, _socket.SOCK_STREAM) as s:
            try:
                s.bind(('127.0.0.1', p))
                return True
            except OSError:
                return False

    if _free(requested):
        return requested, requested, False
    for candidate in range(requested + 1, requested + 11):
        if _free(candidate):
            return candidate, requested, True
    # Nothing free in the scan window — return the requested port and let the
    # caller surface a clean message after the bind fails.
    return requested, requested, True


def _fail_loud_and_exit(msg):
    """Log to friday.log, print, and (on Windows) raise a visible message
    box, then exit(1). Shared by the single-instance-lock failure and the
    bind-failure paths below — a losing process must never die quietly."""
    print(f"\n  {msg}")
    try:
        import logging as _lg
        _lg.getLogger("friday.server").error(msg)
    except Exception:
        pass
    if sys.platform == "win32":
        try:
            import ctypes
            ctypes.windll.user32.MessageBoxW(None, msg, "Agent Friday failed to start", 0x10)
        except Exception:
            pass
    sys.exit(1)


# ── Blueprint failure policy ──────────────────────────────────────────────
# Deliberately placed HERE, after _fail_loud_and_exit is defined: the
# discovery call near the top of this module runs long before that name
# exists, so the enforcement cannot live inside the discovery function
# without reintroducing a module-level use-before-definition (which takes
# the whole server down at import time).
def _enforce_blueprint_policy():
    """Make a failed blueprint cost something visible.

    REQUIRED module fails -> refuse to start (a server missing its core API
    is broken, not degraded). OPTIONAL module fails -> start, but say so in
    three places a human or a machine will actually look: the log, a
    notification worded for a person, and ~/.friday/startup-report.json.
    """
    _skipped = BLUEPRINT_REPORT.get('skipped') or []
    _report_path = FRIDAY_DIR / 'startup-report.json'

    if not _TESTING:
        try:
            import datetime as _dt
            import json as _json
            FRIDAY_DIR.mkdir(parents=True, exist_ok=True)
            _report_path.write_text(_json.dumps({
                'written_at': _dt.datetime.now().isoformat(timespec='seconds'),
                'pid': os.getpid(),
                'blueprints': BLUEPRINT_REPORT,
            }, indent=2), encoding='utf-8')
        except Exception:
            pass

    if not _skipped:
        return

    _required = [_s for _s in _skipped
                 if _s['module'] in REQUIRED_ROUTE_MODULES]
    if _required and not _TESTING:
        _detail = ', '.join(f"{_s['module']} ({_s['error']})"
                            for _s in _required)
        _fail_loud_and_exit(
            'Agent Friday cannot start: required API module(s) failed to '
            f'load: {_detail}. This is not a degraded server, it is a broken '
            f'one. See {_report_path} and ~/.friday/server_stderr.log.')

    for _s in _skipped:
        _label = ROUTE_LABELS.get(_s['module'], _s['module'])
        _log.warning('CAPABILITY OFFLINE: %s - routes/%s.py failed to '
                     'import: %s', _label, _s['module'], _s['error'])

    if not _TESTING:
        try:
            import agent_friday.notifications_engine as _notif
            _lost = ', '.join(ROUTE_LABELS.get(_s['module'], _s['module'])
                              for _s in _skipped)
            _notif.push(
                title=f'{_lost} unavailable',
                body=('This feature did not load at startup and will not '
                      'respond until it is fixed. Details: '
                      f'{_report_path}'),
                priority='high', source='startup', kind='degradation',
                dedupe_key='blueprint-offline:' + ','.join(
                    sorted(_s['module'] for _s in _skipped)),
                meta={'skipped': _skipped},
            )
        except Exception:
            pass


_enforce_blueprint_policy()


def warm_voice_after_boot(base_url, delay_s=25.0, opener=None):
    """Pay the local voice model load at boot, not at the first sentence.

    Measured: a cold Kokoro load can take 91s and a warm one 0.19s, and
    without this the cold one is paid on the first spoken turn. From the
    outside, a minute and a half of nothing after pressing the mic is
    indistinguishable from voice being broken.

    It asks the server's own ``/api/voice/warm`` instead of reaching into the
    engine, so the decision about whether there is anything to warm — cloud
    voice selected, models absent, already loaded — stays in the one place
    that already makes it. Loopback is auth-trusted, so this needs no
    credentials.

    It runs AFTER boot, not during it. Importing Kokoro pulls in torch and
    transformers, and doing that while the rest of startup is importing them
    too is precisely the race that used to leave local voice dead until a
    restart. Warming is best effort: every failure here costs only the cold
    load it was trying to avoid.

    Returns the thread so a caller can join it; never raises.
    """
    import threading as _th

    def _run():
        import time as _t
        import urllib.request as _ur
        _t.sleep(delay_s)
        try:
            req = _ur.Request(base_url.rstrip("/") + "/api/voice/warm",
                              method="POST", data=b"{}",
                              headers={"Content-Type": "application/json"})
            _open = opener or _ur.urlopen
            with _open(req, timeout=10) as r:
                import json as _j
                snap = _j.load(r)
            state = snap.get("state")
            if state == "skipped":
                print("  Voice warm: %s" % snap.get("reason", "nothing to warm"))
            else:
                print("  Voice warm: loading the local voice engine in the "
                      "background so the first spoken turn does not pay for it")
        except Exception as e:
            print("  Voice warm: skipped (%s)" % e)

    t = _th.Thread(target=_run, name="voice-warm-boot", daemon=True)
    t.start()
    return t


def _acquire_single_instance_lock():
    """OS-level exclusive lock, held for this process's entire lifetime —
    the authoritative guard against a second production server ever running
    (without it, two server processes born the same second leave the loser
    sitting alive at ~4MB/0% CPU with NOTHING logged, because it never gets
    far enough to log anything). Checked here, before any heavy startup work
    (wiki indexing,
    vault setup, model loading) — so a losing process fails in milliseconds,
    not after minutes of silent, invisible partial init.

    Released automatically by the OS the instant this process exits, for
    ANY reason — clean shutdown, crash, or a hard kill — so there is no
    stale-lock cleanup to get wrong.

    Returns the open file handle (caller MUST keep a reference alive for
    the process's lifetime — closing it releases the lock) or None if
    another live process already holds it.
    """
    lock_path = FRIDAY_DIR / "friday_server.lock"
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    # a+b starts at EOF, not byte 0 — an explicit seek(0) before locking is
    # required, or two handles opened against a non-empty file lock
    # DIFFERENT byte positions (both "succeed", no conflict detected at all).
    fh = open(lock_path, "a+b")
    try:
        fh.seek(0)
        if sys.platform == "win32":
            import msvcrt
            msvcrt.locking(fh.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl
            fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        fh.close()
        return None
    # Diagnostic metadata (PID, start time) goes in a SEPARATE, unlocked
    # file — Windows file locking is mandatory, not advisory, so writing
    # this into the locked region itself would make it unreadable by
    # anything but the holder, defeating its purpose (an external "who's
    # holding the lock?" check, including this same function's own
    # failure-diagnostic path in __main__ below).
    try:
        from datetime import datetime as _dt
        pid_path = FRIDAY_DIR / "friday_server.pid"
        pid_path.write_text(f"{os.getpid()}\n{_dt.now().isoformat()}\n", encoding="utf-8")
    except Exception:
        pass
    return fh


# ═══════════════════════════════════════════════════════════════
#  MAIN
# ═══════════════════════════════════════════════════════════════
if __name__ == '__main__':
    # Make stdout/stderr encoding-safe for piped/redirected Windows consoles.
    for _stream in (sys.stdout, sys.stderr):
        try:
            _stream.reconfigure(encoding='utf-8', errors='replace')
        except Exception:
            pass
    # print() and stray tracebacks pass the same secret redactor as the log lines.
    try:
        from agent_friday.services import log_redaction as _log_redaction
        _log_redaction.install_streams()
    except Exception as _e:  # noqa: BLE001 - say it once; the server still starts
        try:
            sys.stderr.write("[FRIDAY] stdout/stderr redaction could not be installed (%s)\n"
                             % type(_e).__name__)
        except Exception:
            pass

    # A running Friday never carries the test suite's flag: it switches the vault's idle lock off (#1215 critic).
    from agent_friday.services.vault_lock import testing_flag_refusal as _testing_flag_refusal
    _testing_refused = _testing_flag_refusal()
    if _testing_refused:
        sys.stderr.write("[FRIDAY] Not starting: %s\n" % _testing_refused)
        sys.exit(2)

    # Single-instance guard — FIRST, before anything else can hang or race.
    _instance_lock_fh = _acquire_single_instance_lock()
    if _diag is not None:
        _diag.mark("instance_lock")
    if _instance_lock_fh is None:
        _lock_path = FRIDAY_DIR / "friday_server.lock"
        _pid_path = FRIDAY_DIR / "friday_server.pid"
        _holder_pid = "unknown"
        try:
            _holder_pid = _pid_path.read_text(encoding="utf-8").splitlines()[0]
        except Exception:
            pass
        _guard_msg = (
            f"Agent Friday could not start: another server process "
            f"(PID {_holder_pid}) already holds the single-instance lock "
            f"at {_lock_path}. Quit it from the tray icon, or end its "
            f"process, then relaunch."
        )
        try:
            import urllib.request as _ur
            _probe_port = os.environ.get('FRIDAY_PORT', '3000')
            with _ur.urlopen(f"http://127.0.0.1:{_probe_port}/api/health", timeout=3):
                _guard_msg += (" That server IS responding to health checks right "
                              "now — it looks healthy, not hung.")
        except Exception:
            _guard_msg += (" That server is NOT responding to health checks right "
                           "now — it may be hung; ending its process is likely safe.")
        _fail_loud_and_exit(_guard_msg)

    _port, _requested, _fell_back = _resolve_bind_port()
    # Publish the port we ACTUALLY bound so loopback URLs built elsewhere —
    # notably the Google OAuth redirect_uri — follow the fallback instead of
    # staying pinned to 3000 and failing with redirect_uri_mismatch.
    core.set_server_port(_port)
    # The tray reads this file to find the server after a fallback.
    from agent_friday.paths import write_server_port as _write_server_port
    _write_server_port(_port)
    _url = f"http://localhost:{_port}"
    print()
    print("  ╔══════════════════════════════════════════════╗")
    print("  ║   FRIDAY Desktop v5.0 — Super Agent         ║")
    print("  ╠══════════════════════════════════════════════╣")
    print(f"  ║  {_url:<42}║")
    print("  ║  Flask + Gemini API + Three.js Holographic   ║")
    print("  ║  Dock · Floating Windows · Persistent Chat   ║")
    print("  ║  Press Ctrl+C to stop                        ║")
    print("  ╚══════════════════════════════════════════════╝")
    if _fell_back:
        print(f"  Note: port {_requested} was busy — using {_port} instead.")
        print(f"        Set FRIDAY_PORT to pick a specific port.")
    print()
    print(f"  Wiki:      {WIKI_DIR}")
    print(f"  Friday:    {FRIDAY_DIR}")
    print(f"  Creations: {CREATIONS_DIR}")
    print(f"  Chat Log:  {CHAT_HISTORY_FILE}")
    print()

    # Pre-generate wiki directory indexes for index-first navigation.
    try:
        _generate_wiki_indexes()
        print("  Wiki indexes: generated")
    except Exception as _wi_err:
        print(f"  Wiki indexes: skipped ({_wi_err})")

    # Derive the vault key (if FRIDAY_VAULT_PASSPHRASE is set) and encrypt plaintext.
    # Failure here is a security event — log at ERROR and print a prominent banner.
    import logging as _vlog_mod
    _vlog = _vlog_mod.getLogger(__name__)
    try:
        # BEFORE _get_vault_key(), which caches the key it derives: relocate the
        # passphrase out of app/start.bat first, so the rest of this boot resolves
        # it from its durable home. Additive and idempotent — it copies, verifies
        # the copy, and only then removes the plaintext line. Every interruption
        # point leaves the passphrase readable; see vault_passphrase.migrate().
        from agent_friday.services import vault_passphrase as _vp
        _moved = _vp.migrate()
        if _moved["action"] == "migrated":
            print(f"  Vault passphrase: moved out of start.bat -> {', '.join(_moved['wrote'])}")
        elif _moved["action"] == "finish":
            print("  Vault passphrase: finished an interrupted move out of start.bat")
        elif _moved["action"] == "conflict":
            _vlog.warning("[vault] %s", _moved["detail"])
            print(f"  Vault passphrase: {_moved['detail']}")
        elif _moved["action"] == "blocked":
            _vlog.warning("[vault] %s", _moved["detail"])
            print(f"  Vault passphrase: NOT relocated - {_moved['detail']}")

        _get_vault_key()
        _migrate_vault_plaintext()
    except Exception as _vk_err:
        _vlog.error(
            "CRITICAL: Vault encryption setup FAILED: %s. "
            "Sensitive data is NOT encrypted at rest.",
            _vk_err,
        )
        print()
        print("  ╔════════════════════════════════════════════════════════════╗")
        print("  ║  SECURITY WARNING: VAULT ENCRYPTION FAILED                ║")
        print(f"  ║  Error: {str(_vk_err)[:52]:<52}║")
        print("  ║  Sensitive vault data is stored as PLAINTEXT at rest.     ║")
        print("  ║  Set FRIDAY_VAULT_PASSPHRASE or run: friday vault-setup   ║")
        print("  ╚════════════════════════════════════════════════════════════╝")
        print()

    # Privacy-layer attestation. The sensitivity classifier declares four layers;
    # two of them are optional imports that used to fail silently, so the frozen
    # build ran two layers while its docstring promised four. Report what is
    # ACTUALLY loaded, every boot, and make a shortfall impossible to miss.
    try:
        from agent_friday.services.privacy_layers import report_at_startup, describe
        _pl = report_at_startup(_vlog)
        print(f"  Privacy layers: {describe()}")
        if _pl["missing"]:
            print()
            print("  ╔════════════════════════════════════════════════════════════╗")
            print("  ║  NOTICE: SENSITIVITY CLASSIFIER IS RUNNING DEGRADED       ║")
            for _name in _pl["missing"]:
                print(f"  ║  inactive: {_name:<47}║")
            print("  ║  Egress decisions use the remaining layers only.          ║")
            print("  ║  See requirements.txt and docs/security for the layers.   ║")
            print("  ╚════════════════════════════════════════════════════════════╝")
            print()
    except Exception as _pl_err:
        _vlog.error("privacy-layer self-check FAILED: %s", _pl_err)
        print(f"  Privacy layers: UNKNOWN (self-check failed: {_pl_err})")

    # Session memory: surface the most recent end-of-day summary + prime the
    # emotional arc so cross-session continuity and tone adaptation are ready
    # from the first turn.
    try:
        _load_recent_session_summary_on_startup()
    except Exception as _sm_err:
        print(f"  Session memory: skipped ({_sm_err})")

    # Count this start as a session (services/personality_state.begin_session).
    try:
        from agent_friday.services import personality_state
        _ps = personality_state.begin_session()
        if _ps:
            print(f"  Personality: session {_ps['session_count']}, maturity {_ps['maturity']:.0%}")
    except Exception as _ps_err:
        print(f"  Personality: skipped ({_ps_err})")

    # Behavioral anomaly monitor — initialise the singleton before first request.
    if _HAS_BEHAVIORAL_MONITOR:
        try:
            _bm = get_behavioral_monitor()
            _bm_hist = _bm.get_history_summary()
            print(f"  Behavioral monitor: ready ({_bm_hist.get('count', 0)} prior traces)")
        except Exception as _bm_boot_err:
            print(f"  Behavioral monitor: skipped ({_bm_boot_err})")

    # Default bind: loopback only (127.0.0.1).  Non-loopback binds expose the
    # server to the network; TLS is required for any such configuration.
    bind_host = os.environ.get("FRIDAY_BIND_HOST", "127.0.0.1")
    _LOOPBACK_HOSTS = {"127.0.0.1", "::1", "localhost"}
    _ssl_context = None
    if bind_host not in _LOOPBACK_HOSTS:
        print()
        for _line in network_bind_warning(bind_host):
            print(_line)
        print()
        # Refuse to start a network-exposed
        # server with no remote auth key. The request-time guard already denies
        # keyless remote requests (fail-closed), but refusing to boot at all is
        # belt-and-suspenders — the operator finds out NOW, not via 403s later.
        if not (os.environ.get("FRIDAY_REMOTE_KEY", "") or os.environ.get("FRIDAY_PASSWORD", "")):
            if os.environ.get("FRIDAY_ALLOW_KEYLESS_BIND", "").lower() in ("1", "true", "yes"):
                print("  WARNING: FRIDAY_ALLOW_KEYLESS_BIND=1 — network bind with NO auth key.")
                print("           Every remote request will be REJECTED until a key is set.")
            else:
                print()
                print("  ╔══════════════════════════════════════════════════════════════╗")
                print("  ║  REFUSING TO START: network bind without an auth key         ║")
                print("  ║                                                              ║")
                print(f"  ║  FRIDAY_BIND_HOST={bind_host:<43}║")
                print("  ║  exposes the server beyond this machine, but neither         ║")
                print("  ║  FRIDAY_REMOTE_KEY nor FRIDAY_PASSWORD is set.               ║")
                print("  ║                                                              ║")
                print("  ║  Set FRIDAY_REMOTE_KEY to a strong unique value, or bind     ║")
                print("  ║  to 127.0.0.1 (the default). To start anyway (all remote     ║")
                print("  ║  requests still denied): FRIDAY_ALLOW_KEYLESS_BIND=1         ║")
                print("  ╚══════════════════════════════════════════════════════════════╝")
                sys.exit(1)
        _tls_cert = os.environ.get("FRIDAY_TLS_CERT", "")
        _tls_key_path = os.environ.get("FRIDAY_TLS_KEY", "")
        if _tls_cert and _tls_key_path:
            import ssl as _ssl
            _ssl_context = _ssl.SSLContext(_ssl.PROTOCOL_TLS_SERVER)
            _ssl_context.load_cert_chain(_tls_cert, _tls_key_path)
            print(f"  TLS: enabled ({_tls_cert})")
        elif os.environ.get("FRIDAY_SKIP_TLS_WARN", "") not in ("1", "true"):
            print()
            print("  ╔══════════════════════════════════════════════════════════════╗")
            print("  ║  SECURITY WARNING: Network bind without TLS                 ║")
            print("  ║                                                              ║")
            print(f"  ║  FRIDAY_BIND_HOST={bind_host:<43}║")
            print("  ║  No TLS certificate is configured.  All traffic —           ║")
            print("  ║  conversations, vault data, API tokens — travels             ║")
            print("  ║  in PLAINTEXT over the network.                              ║")
            print("  ║                                                              ║")
            print("  ║  To enable TLS:                                              ║")
            print("  ║    FRIDAY_TLS_CERT=/path/to/cert.pem                        ║")
            print("  ║    FRIDAY_TLS_KEY=/path/to/key.pem                          ║")
            print("  ║  To suppress this warning: FRIDAY_SKIP_TLS_WARN=1           ║")
            print("  ╚══════════════════════════════════════════════════════════════╝")
            print()
            if os.environ.get("FRIDAY_REQUIRE_TLS", "").lower() in ("1", "true", "yes"):
                print("  FRIDAY_REQUIRE_TLS=1 — refusing to start without TLS.")
                sys.exit(1)

    # Egress-gate startup self-test. Seal a
    # known-SENSITIVE probe once; if the gate cannot withhold it, cloud routing
    # is disabled (model_router._seal_or_block refuses every cloud send) until
    # the gate is fixed — the failure mode is caught at boot, not at first leak.
    try:
        from agent_friday.services.egress_gate import startup_self_test as _gate_self_test
        _gate_res = _gate_self_test()
        if _gate_res.get("unrestricted_cloud"):
            print()
            print("  ╔══════════════════════════════════════════════════════════════╗")
            print("  ║  NOTICE: UNRESTRICTED CLOUD MODE (recorded consent)          ║")
            print("  ║  Every privacy safeguard is OFF for cloud sends by your      ║")
            print("  ║  choice. The egress self-test did not run: nothing routes    ║")
            print("  ║  through the gate in this mode. Settings → Privacy changes it.║")
            print("  ╚══════════════════════════════════════════════════════════════╝")
            print()
        elif _gate_res.get("ok"):
            print("  Egress gate: self-test passed (sensitive probe withheld)")
        else:
            print()
            print("  ╔══════════════════════════════════════════════════════════════╗")
            print("  ║  SECURITY WARNING: EGRESS GATE SELF-TEST FAILED              ║")
            print(f"  ║  {str(_gate_res.get('error', 'unknown'))[:58]:<60}║")
            print("  ║  Cloud model routing is DISABLED until the gate is fixed.    ║")
            print("  ║  Local models (Ollama) continue to work normally.            ║")
            print("  ╚══════════════════════════════════════════════════════════════╝")
            print()
    except Exception as _gate_err:
        print(f"  Egress gate: self-test errored ({_gate_err}) — cloud sends stay fail-closed per call")

    # Voice model sanity check (H8): a stale/renamed Live model id surfaces as a
    # connect failure that reads like an auth error but isn't. Warn once at boot
    # so it's diagnosable; the same status shows in Settings → Voice.
    try:
        from agent_friday.services.voice_engine import validate_live_model as _vlm
        _mv = _vlm()
        if not _mv.get("ok") and _mv.get("status") in ("unknown", "retired"):
            print(f"  Voice: {_mv.get('detail', 'configured voice model may be invalid')}")
    except Exception:
        pass

    # Warm the slow machine readings so the first menu open does not pay them.
    # Measured: the model picker's first open after a restart can cost
    # 18s, 14.3s of which was `_tts_engines()` importing torch to learn whether
    # Kokoro loads. Warming runs on background threads and is never waited on --
    # boot must not get slower in order to make a menu fast, which would only
    # move the same stall somewhere less visible.
    try:
        from agent_friday.services import machine_probe as _mp
        from agent_friday.services import model_catalog as _mc
        _mc.register_warmers()
        _warmed = _mp.warm_all()
        if _warmed:
            print("  Warming %d machine reading(s) in the background: %s"
                  % (len(_warmed), ", ".join(_warmed)))
    except Exception as _we:
        print(f"  (machine readings will warm on first use: {_we})")

    # Hang watchdog: arm before app.run() so a hang during request serving
    # (the silent-hang scenario) gets caught. auto_restart_after_dump self-exits
    # after a dump so the tray relaunches; default off, so a dump alone
    # never changes behavior unless the user opts in.
    try:
        _hw_cfg = (_load_settings().get('hang_watchdog') or {})
        if _hw_cfg.get('enabled', True):
            from agent_friday.services import hang_watchdog as _hw

            def _on_hang_dump(_dump_path):
                print(f"\n  HANG WATCHDOG: thread stacks dumped to {_dump_path}")
                if (_load_settings().get('hang_watchdog') or {}).get(
                        'auto_restart_after_dump', False):
                    print("  hang_watchdog.auto_restart_after_dump is on — exiting "
                          "so the tray relaunches.")
                    os._exit(1)

            _hw.start(
                heartbeat_interval_s=_hw_cfg.get('heartbeat_interval_s', 15),
                stall_threshold_s=_hw_cfg.get('stall_threshold_s', 90),
                on_dump=_on_hang_dump,
            )
            print(f"  Hang watchdog: armed (stall threshold "
                  f"{_hw_cfg.get('stall_threshold_s', 90)}s)")
    except Exception as _hw_err:
        print(f"  Hang watchdog: skipped ({_hw_err})")

    # Laya's safe writes: a settings file edited down while Friday was stopped turns the owner's record down
    # now, before any turn reads the setting (services/guarded_settings.boot_narrow).
    try:
        from agent_friday.core import _load_settings as _ls_boot
        from agent_friday.services import guarded_settings as _gs_boot
        _gs_boot.boot_narrow(_ls_boot() or {})
    except Exception as _gs_err:
        print(f"  Safe writes record: boot check skipped ({_gs_err})")

    # BOOT INVARIANT (services/boot_guard.py).
    #
    # Two consecutive starts that never reached "serving" mean the last change
    # broke the boot, so the last PROVEN-bootable state of the self-editable
    # surfaces is restored before trying again. Proven means it actually booted
    # once — not that a config was flagged good.
    #
    # A thread promotes the current state to known-good a few seconds after
    # app.run() begins accepting, which is the earliest honest moment: the
    # process is up and serving rather than merely past import.
    try:
        from agent_friday.services import boot_guard as _bg
        if _bg.safe_mode():
            print("  Boot guard: SAFE MODE — self-modification disabled, "
                  "nothing will be auto-restored")
        elif _bg.failing_to_boot():
            # Read the count BEFORE restoring: restore_known_good() clears it so
            # the next start is a clean chance, and reading after printed 0.
            _fails = _bg.status().get("consecutive_failed_boots")
            _res = _bg.restore_known_good()
            if _res.get("skipped"):
                print("  Boot guard: %s failed starts — NOT rolling back again. %s"
                      % (_fails, _res["skipped"]))
            elif _res.get("ok"):
                print("  Boot guard: %s failed starts — rolled back to the last "
                      "proven-bootable state (%s)"
                      % (_fails,
                         ", ".join(_res.get("restored") or []) or "nothing to restore"))
                # Said out loud because it is the difference between a mechanism
                # and a claim: this process imported its modules before the
                # rollback ran, so a source rollback lands on the next start.
                print("  Boot guard: %s" % _res.get("takes_effect", ""))
                print("  Boot guard: the state that was replaced is kept at %s"
                      % _res.get("kept_for_inspection"))
            else:
                print("  Boot guard: %s failed starts — could NOT roll back: %s"
                      % (_fails, _res.get("error")))
        _bg.mark_boot_started()

        def _confirm_boot():
            # A bare timer, then mark_boot_succeeded() unconditionally, would
            # be a fixed delay racing app.run(), not a check that anything
            # was ever served: a slow-starting or silently-broken process
            # (every route 500s, startup work still running past 20s) would
            # be marked known-good anyway, contradicting this module's own
            # stated bar: "a state that has actually completed a startup and
            # then served a request." So this makes a real, local, self-directed request to
            # its own /api/health (boot_guard.confirm_boot_health, with
            # retry/backoff) and only proceeds on a genuine 2xx -- loopback
            # is always auth-trusted (core.check_auth), so this needs no
            # credentials. confirm_boot_health() (not just wait_for_health())
            # so the GATE itself -- mark_boot_succeeded()/snapshot_known_good()
            # only running on a real 2xx -- is what this thread calls, not an
            # inlined if/else a probe against wait_for_health() alone cannot
            # see.
            import time as _t
            _t.sleep(20)
            try:
                _served = _bg.confirm_boot_health(
                    f"http://127.0.0.1:{_port}/api/health")
            except Exception as _e:
                print(f"  Boot guard: could not record a good boot ({_e})")
                return
            if not _served:
                print("  Boot guard: 20s+ elapsed and this process never "
                      "answered its own /api/health -- NOT marking this "
                      "boot known-good. A future failed-start count will "
                      "reflect this if the process is also not serving "
                      "real traffic.")
                return
            print("  Boot guard: this state has now booted, answered its "
                  "own health check, and is the known-good fallback")
        import threading as _th
        _th.Thread(target=_confirm_boot, daemon=True).start()
    except Exception as _bg_err:
        print(f"  Boot guard: unavailable ({_bg_err})")

    # Friday's address on this PC (https://agent.<name>, services/local_address):
    # its own loopback listeners if the person turned them on in Settings, then
    # a background check of which address reaches THIS process, which is what
    # the tab links and the tray use. Never prompts and never changes Windows.
    try:
        from agent_friday.services import local_address as _la
        from agent_friday.services import safe_mode as _safe_la
        if _safe_la.allows("local_address"):
            _la.boot(_port)
    except Exception as _la_err:
        print(f"  Local address: skipped ({_la_err})")
    # The desk key (services/desk_press): a per-launch secret Friday's page fetches
    # from 127.0.0.1 only, so a press on an approval card can prove it was made on
    # this PC's screen. Always loopback, whatever FRIDAY_BIND_HOST says.
    try:
        from agent_friday.services import desk_press as _dp
        _dp_port = _dp.start(_port, tls=bool(_ssl_context))
        if _dp_port:
            print(f"  Desk key: served on 127.0.0.1:{_dp_port} only (presses from other devices never count)")
        else:
            print("  Desk key: UNAVAILABLE - no press on an approval card can be confirmed until Friday restarts")
    except Exception as _dp_err:
        print(f"  Desk key: UNAVAILABLE ({_dp_err}) - approval presses cannot be confirmed")
    # The TV gateway (tv_gateway): a separate TLS door for paired devices, off
    # until the owner turns it on; never port 3000, never loopback-trusted.
    try:
        from agent_friday.tv_gateway import app as _tvg
        _tvg_info = _tvg.boot()
        if _tvg_info:
            print(f"  TV gateway: {_tvg_info['host']}:{_tvg_info['port']} (paired devices only)")
    except Exception as _tvg_err:
        print(f"  TV gateway: not started ({_tvg_err})")
    # Say out loud, once, any store Friday cannot open or cannot vouch for
    # (services/integrity_report): log, /api/health and one Needs-you card.
    try:
        from agent_friday.services import integrity_report as _ir
        _ir.check_after_boot()
    except Exception as _ir_err:
        print(f"  Data integrity: check unavailable ({_ir_err})")
    # Friday's own safeguards, re-checked a little after start and every few
    # hours (services/self_verify); a problem is said the same way.
    try:
        from agent_friday.services import self_verify as _sv
        _sv.start_periodic()
    except Exception as _sv_err:
        print(f"  Safeguard checks: not started ({_sv_err})")
    if _diag is not None:
        _diag.mark("boot_checks")
    # Migration receipts were written to the data folder at the top of start;
    # they go into the action ledger now, off the start path.
    try:
        import threading as _mig_th
        from agent_friday.services import migrations as _mig_rc
        _mig_th.Thread(target=_mig_rc.flush_receipts, name="migration-receipts", daemon=True).start()
    except Exception as _mig_rc_err:
        print(f"  Migration receipts: not ledgered yet ({_mig_rc_err})")
    # Indexes an upgrade or a restore asked to be rebuilt (services/derived_rebuild):
    # a little after the start, one at a time, never in safe mode.
    try:
        from agent_friday.services import derived_rebuild as _drb
        _drb.start_after_boot()
    except Exception as _drb_err:
        print(f"  Index rebuilds: not started ({_drb_err})")
    # Deliberately after the boot-guard thread and before app.run(): the warm
    # waits on its own, so this only registers the intention.
    try:
        from agent_friday.services import safe_mode as _safe_vw
        if _safe_vw.allows("voice_warm"):
            warm_voice_after_boot(
                "%s://127.0.0.1:%s" % ("https" if _ssl_context else "http", _port))
    except Exception as _warm_err:
        print(f"  Voice warm: unavailable ({_warm_err})")

    # The accept loop must never depend on creating a thread: serve from a
    # fixed pre-started worker pool (services/pooled_server.py), and probe our
    # own port so a listener that stops answering is healed, not silent.
    try:
        from agent_friday.services import hang_watchdog as _hw2
        from agent_friday.services import pooled_server as _ps
        _hw2.AcceptProbe(
            _port, tls=bool(_ssl_context), progress_fn=_ps.completed_count,
        ).start()
    except Exception as _probe_err:
        print(f"  Accept probe: skipped ({_probe_err})")
    try:
        from agent_friday.services import pooled_server as _pooled
        _pooled.serve(bind_host, _port, app, ssl_context=_ssl_context,
                      on_bound=(lambda: _diag.mark("serving")) if _diag is not None else None)
    except OSError as _bind_err:
        if _diag is not None:
            _diag.run_report(_mr)          # the port was not bound: report now, before exiting
        # The single-instance lock above catches almost all of this now, but
        # stays as a backstop for a race the lock can't see — e.g. something
        # else entirely holding the TCP port. Diagnose the occupant, log
        # loudly, and on Windows raise a visible message box; never die quietly.
        _msg = (f"Agent Friday could not start on port {_port}: {_bind_err}.")
        try:
            import urllib.request as _ur, json as _j
            with _ur.urlopen(f"http://127.0.0.1:{_port}/api/health", timeout=3) as _r:
                _h = _j.load(_r)
            _since = _h.get("server_start", "?")
            _msg = (f"Agent Friday could not start: port {_port} is still held by "
                    f"an OLDER Agent Friday server (running since {_since}). "
                    f"Quit it from the tray icon — or kill the python process "
                    f"listening on port {_port} — then relaunch.")
        except Exception:
            _msg += (" Another program may be using the port. Free it or set "
                     "FRIDAY_PORT to a different one.")
        _fail_loud_and_exit(_msg)
