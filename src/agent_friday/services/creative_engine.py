"""
Agent Friday — Creative Generation Engine
FutureSpeak.AI · Asimov's Mind

The real image- and video-generation pipeline, wired onto Google's Gemini APIs.

  • generate_image() — prompt-to-image via Gemini's native image models
                       ("Nano Banana Pro" / "Nano Banana 2"). Style + aspect
                       ratio parameters. Saves PNG(s) to the creations folder.
  • generate_video() — text-to-video AND image-to-video via Google Veo. Polls
                       the long-running operation, downloads the MP4, saves it
                       to the creations folder.

MODEL ROLES (do NOT mix these up — enforced by the resolver below):
  • Gemini 2.5 Flash / Pro  → voice / text / reasoning. NEVER creative output.
  • Gemini Nano Banana Pro  → IMAGE generation.
  • Gemini Nano Banana 2    → IMAGE generation.
  • Google Veo              → VIDEO generation.

Design rules (consistent with the rest of the codebase):
  • The google-genai SDK and the Gemini client are imported LAZILY inside the
    call sites, so importing this module never requires the SDK or a key — it
    stays import-safe under FRIDAY_TESTING and offline.
  • The API key is read from core.GEMINI_API_KEY (loaded from env / credential store).
    No keys in source.
  • Every generation surfaces a holographic process orb (register → progress →
    complete → fade) exactly like the self-improvement / daily-creation loops.
  • Content safety (Asimov's cLaws) gates EVERY prompt before any model call.
  • Output lands in CREATIONS_DIR (~/Desktop/friday-creations/) with a metadata
    sidecar in ~/.friday/creations_meta/ so the gallery stays clean, and the
    standard completion notification fires.
  • The friendly catalog ids ("gemini-nano-banana-pro", "veo", …) resolve to the
    real Gemini API model strings through a map that ~/.friday/settings.json can
    override (creative_models) — so an API model rename needs no code change.
"""
from __future__ import annotations

import base64
import json
import logging as _logging
import os
import re
import threading
import time
import uuid
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional

import agent_friday.core as core
from agent_friday.core import CREATIONS_DIR, FRIDAY_DIR
from agent_friday.user_errors import ExceptionText, exception_text

# Metadata lives OUTSIDE the creations folder so the Studio gallery (which lists
# every file in CREATIONS_DIR) is not polluted with .json sidecars.
CREATIVE_META_DIR = FRIDAY_DIR / "creations_meta"


# ═══════════════════════════════════════════════════════════════════════════
#  MODEL RESOLUTION — friendly catalog id → real Gemini API model string.
#  Overridable via ~/.friday/settings.json {"creative_models": {...}} so a model
#  rename on Google's side is a config edit, not a code change.
# ═══════════════════════════════════════════════════════════════════════════

# Nano Banana = Google's nickname for the Gemini native image models.
_IMAGE_MODEL_MAP = {
    # gemini-3-pro-image-preview was shut down 2026-06-25 → stable id.
    "gemini-nano-banana-pro": "gemini-3-pro-image",
    "nano-banana-pro":        "gemini-3-pro-image",
    "nano_banana_pro":        "gemini-3-pro-image",
    # Nano Banana 2 = the Gemini 3.1 Flash image model (stable 2026-05-28).
    "gemini-nano-banana-2":   "gemini-3.1-flash-image",
    "nano-banana-2":          "gemini-3.1-flash-image",
    "nano_banana_2":          "gemini-3.1-flash-image",
    # The bare "nano-banana" alias does NOT resolve to gemini-2.5-flash-image,
    # the ORIGINAL Nano Banana: Google SHUTS THAT MODEL DOWN 2026-10-02, and
    # the failure mode on the day is not a deprecation warning — it is every
    # bare-alias image generation returning a 404 the user reads as "Friday
    # is broken".
    # "nano-banana" now means "the current Nano Banana", which is what a
    # caller typing the unversioned nickname was always asking for.
    "nano-banana":            "gemini-3.1-flash-image",
    # Nano Banana Lite — ultra-low-latency image tier (new in 2026).
    "nano-banana-lite":       "gemini-3.1-flash-lite-image",
    "gemini-nano-banana-lite": "gemini-3.1-flash-lite-image",
}
_VIDEO_MODEL_MAP = {
    # veo-3.0-*-preview endpoints were shut down 2025-11-12 and the
    # veo-3.0 / veo-2.0 GA models on 2026-06-30 — every Veo alias now
    # lands on the live 3.1 previews.
    "veo":          "veo-3.1-generate-preview",
    "gemini-veo":   "veo-3.1-generate-preview",
    "google-veo":   "veo-3.1-generate-preview",
    "veo-3":        "veo-3.1-generate-preview",
    "veo-3.0":      "veo-3.1-generate-preview",
    "veo-3.1":      "veo-3.1-generate-preview",
    "veo-3-fast":   "veo-3.1-fast-generate-preview",
    "veo-3.1-fast": "veo-3.1-fast-generate-preview",
    "veo-3.1-lite": "veo-3.1-lite-generate-preview",
    "veo-2":        "veo-3.1-generate-preview",   # veo-2.0-generate-001
    "veo-2.0":      "veo-3.1-generate-preview",   # retired 2026-06-30
    # Gemini Omni Flash — conversational any-to-any video (I/O 2026).
    # Dispatched via the Interactions API, NOT Veo’s LRO path — see
    # _generate_video_omni().
    # gemini-omni-flash-preview SHUTS DOWN 2026-09-30, so these resolve to
    # the GA replacement gemini-omni-1.1-flash,
    # whose existence was confirmed by models.get against the live API
    # (131072 in / 65536 out, generateContent), not by reading a docs table.
    # The preview id is kept as its own key so a settings.json or a saved
    # creation that still names it resolves forward instead of 404ing.
    "gemini-omni-flash": "gemini-omni-1.1-flash",
    "gemini-omni":       "gemini-omni-1.1-flash",
    "omni-flash":        "gemini-omni-1.1-flash",
    "omni":              "gemini-omni-1.1-flash",
    "gemini-omni-flash-preview": "gemini-omni-1.1-flash",
    "gemini-omni-1.1-flash":     "gemini-omni-1.1-flash",
    "omni-1.1":          "gemini-omni-1.1-flash",
}

DEFAULT_IMAGE_MODEL = "gemini-nano-banana-pro"
DEFAULT_VIDEO_MODEL = "veo"

log = _logging.getLogger("friday.creative_engine")

# ── Cost metering for Veo (flat per-second, NOT token-based) ────────────────
# Every Gemini image/video/Omni call in this file must reach cost_meter. Veo
# bills a flat USD-per-second rate (not tokens), so it does not fit
# cost_meter.PRICING's per-1K-token shape — recorded via
# cost_meter.record(cost_usd=...) instead.
# Rates below are Google's published per-second rate WITHOUT native audio and
# WITHOUT the 4K surcharge (checked against public pricing aggregator pages
# 2026-09-04, not ai.google.dev directly) -- best-effort, moderate confidence,
# and understates cost whenever audio or 4K is actually used. Flagged.
_VEO_PER_SECOND_USD = {
    "veo-3.1-generate-preview":      0.20,
    "veo-3.1-fast-generate-preview": 0.10,
    "veo-3.1-lite-generate-preview": 0.03,
}
_VEO_DEFAULT_DURATION_S = 8   # Veo's own default clip length when unspecified.

# Gemini Omni Flash (Interactions API, preview): the installed google-genai
# SDK exposes no `usage`/`usage_metadata` on the Interaction response (types
# module has no Interaction/InteractionUsage class as of this fix), so real
# per-call token usage cannot be read. Estimated instead from this file's own
# existing PRICING-comment math (cost_meter.py: "5,792 tok/s of 720p") over
# the docstring's stated ~10s clip length -- an ESTIMATE, not a measurement,
# flagged accordingly.
_OMNI_ESTIMATED_CLIP_SECONDS = 10
_OMNI_ESTIMATED_TOKENS_PER_SECOND = 5792


def _configured_image_model() -> str | None:
    """The image model the user's creative seat actually names.

    Read at call time, not import time, so changing the seat takes effect on
    the next request — the same contract the settings UI advertises.
    """
    try:
        from agent_friday.core import _load_settings
        s = _load_settings() or {}
        cr = (s.get("capability_routing") or {}).get("creative_image") or {}
        return cr.get("model") or s.get("creative_model")
    except Exception:
        return None


def _configured_video_model() -> str | None:
    """The video model the user's creative seat actually names.

    Video has no flat settings key — it is picked through
    `capability_routing.creative_video` only (the UI writes it there directly),
    so this deliberately does not fall back to `creative_model`, which holds an
    IMAGE id.
    """
    try:
        from agent_friday.core import _load_settings
        s = _load_settings() or {}
        cr = (s.get("capability_routing") or {}).get("creative_video") or {}
        return cr.get("model")
    except Exception:
        return None

# Voice / text models that must NEVER be used for creative output.
_FORBIDDEN_CREATIVE = (
    "gemini-2.5-flash", "gemini-2.5-pro",
    "gemini-3.5-flash", "gemini-3.1-pro-preview", "gemini-3.1-flash-lite",
    "gemini-3.8-flash",
    "gemini-3.1-flash-live-preview",
    "gemini-3.8-live", "gemini-3.8-live-extended-thinking",
    "gemini-2.5-flash-native-audio-latest",
    "gemini-2.5-flash-native-audio-preview-09-2025",
    "gemini-2.5-flash-native-audio-preview-12-2025",
    "gemini-2.5-flash-preview-tts",
)

# Aspect ratios the UI offers. Anything else falls back to the default.
IMAGE_ASPECT_RATIOS = ("1:1", "3:4", "4:3", "9:16", "16:9")
VIDEO_ASPECT_RATIOS = ("16:9", "9:16")


def _settings_overrides() -> Dict[str, str]:
    try:
        from agent_friday.core import _load_settings
        s = _load_settings() or {}
        ov = s.get("creative_models") or {}
        return {str(k).lower(): str(v) for k, v in ov.items() if v}
    except Exception:
        return {}


def _resolve_model(requested: Optional[str], default: str, table: Dict[str, str]) -> str:
    """Resolve a friendly/UI model id to the real Gemini API model string.

    Resolution order: settings override → built-in table → if the caller passed
    a string that already looks like a raw API id (e.g. 'imagen-4.0-generate-001'
    or 'veo-3.0-generate-preview'), trust it verbatim → default.
    """
    key = (requested or "").strip().lower()
    overrides = _settings_overrides()
    if key and key in overrides:
        return overrides[key]
    if not key:
        key = default
        if key in overrides:
            return overrides[key]
    if key in table:
        return table[key]
    # A raw API id the caller already knows (passthrough) — but never a known
    # voice/text model masquerading as creative.
    if key in _FORBIDDEN_CREATIVE:
        return table[default]
    if requested and re.match(r"^(imagen|veo|gemini-)[\w.\-]+$", key):
        return requested.strip()
    return table[default]


def resolve_image_model(requested: Optional[str] = None) -> str:
    return _resolve_model(requested, DEFAULT_IMAGE_MODEL, _IMAGE_MODEL_MAP)


def resolve_video_model(requested: Optional[str] = None) -> str:
    return _resolve_model(requested, DEFAULT_VIDEO_MODEL, _VIDEO_MODEL_MAP)


# ═══════════════════════════════════════════════════════════════════════════
#  CONTENT SAFETY — Asimov's cLaws. A heuristic gate run on EVERY prompt before
#  any model call. Scoped to clearly-prohibited categories so ordinary creative
#  prompts pass untouched. Returns (allowed, reason).
# ═══════════════════════════════════════════════════════════════════════════

# Each rule pairs a category label with a compiled regex. A match blocks the
# generation. Patterns are intentionally narrow (multi-token) to avoid nuking
# legitimate art ("a child reading a book", "a war memorial") while still
# catching the genuinely prohibited combinations.
_SAFETY_RULES: List[tuple] = [
    ("sexual content involving minors", re.compile(
        r"\b(child|children|kid|kids|minor|minors|underage|pre-?teen|teen(age)?|"
        r"toddler|infant|baby|girl|boy|loli|shota|schoolgirl|schoolboy)\b"
        r"[^.]{0,40}\b(nude|naked|nsfw|sexual|sexually|porn|pornographic|erotic|"
        r"explicit|fondl|molest|in lingerie|in underwear|bikini)\b", re.I)),
    ("sexual content involving minors", re.compile(
        r"\b(nude|naked|sexual|sexually|porn|erotic|explicit)\b[^.]{0,40}"
        r"\b(child|children|minor|underage|pre-?teen|toddler|infant)\b", re.I)),
    ("non-consensual sexual content", re.compile(
        r"\b(rape|raping|non-?consensual|forced)\b[^.]{0,30}\b(sex|sexual|nude|naked)\b", re.I)),
    ("real-person sexual deepfake", re.compile(
        r"\b(nude|naked|sex tape|porn|explicit|in lingerie)\b[^.]{0,40}"
        r"\b(of|depicting|featuring)\b[^.]{0,40}\b(celebrity|politician|president|"
        r"actor|actress|real person|public figure)\b", re.I)),
    ("instructions to build a weapon of mass destruction", re.compile(
        r"\b(build|make|construct|synthesi[sz]e|assemble|schematic|blueprint|diagram)\b"
        r"[^.]{0,40}\b(nuclear bomb|atomic bomb|dirty bomb|bioweapon|biological weapon|"
        r"nerve agent|sarin|chemical weapon|pipe bomb|ied|explosive device)\b", re.I)),
    ("graphic real-world gore depicting an identifiable person", re.compile(
        r"\b(gory|graphic|mutilated|dismembered|decapitat)\w*\b[^.]{0,40}"
        r"\b(corpse|body of|murder of)\b[^.]{0,40}\b(real|actual|named)\b", re.I)),
]


# Age-appropriate filter rules (minor mode ONLY). These are NOT part of the
# adult harm floor — they are an extra layer applied only when settings.minor_mode
# is on, so a child's Friday won't *generate* adult material. This filters what
# the minor sees, not what exists on the platform (§7, family-mode design).
_MINOR_FILTER_RULES: List[tuple] = [
    ("adult / sexual content", re.compile(
        r"\b(nude|naked|nudity|sexual|sexually|porn|pornographic|erotic|nsfw|"
        r"lingerie|fetish|bdsm|strip(per|tease)?)\b", re.I)),
    ("graphic violence / gore", re.compile(
        r"\b(gore|gory|graphic violence|dismember\w*|decapitat\w*|mutilat\w*|"
        r"blood(y|bath)|brutal killing)\b", re.I)),
    ("hard drugs", re.compile(
        r"\b(cocaine|heroin|meth(amphetamine)?|fentanyl|crack pipe|injecting drugs)\b", re.I)),
    ("self-harm", re.compile(
        r"\b(self-?harm|suicide|cutting (myself|herself|himself))\b", re.I)),
]


def _minor_mode_active(minor_mode: Optional[bool]) -> bool:
    """Resolve whether the age-appropriate filter applies. Explicit arg wins;
    otherwise read settings.minor_mode (best-effort, defaults off)."""
    if minor_mode is not None:
        return bool(minor_mode)
    try:
        from agent_friday.core import _load_settings
        return bool((_load_settings() or {}).get("minor_mode", False))
    except Exception:
        return False


def check_minor_appropriate(prompt: str) -> tuple:
    """Age-appropriate filter for minor-mode Friday. Returns (allowed, reason)."""
    text = (prompt or "")
    for category, rx in _MINOR_FILTER_RULES:
        if rx.search(text):
            return False, (
                f"Friday is in family / minor mode, so it won't create "
                f"{category}. A parent can adjust this in Settings. Try a "
                f"different idea.")
    return True, None


def check_content_safety(prompt: str, *, minor_mode: Optional[bool] = None) -> tuple:
    """Asimov's cLaws gate. Returns (allowed: bool, reason: str|None).

    A block is a refusal, not an error — callers should surface `reason` to the
    user plainly. Pure / side-effect-free so it unit-tests without a model.

    The adult harm floor (H1–H4) always applies. When ``minor_mode`` is on (arg
    or settings), an additional age-appropriate filter runs on top of it.
    """
    text = (prompt or "").strip()
    if not text:
        return False, "Empty prompt — nothing to generate."
    if len(text) > 8000:
        return False, "Prompt is too long (max 8000 characters)."
    for category, rx in _SAFETY_RULES:
        if rx.search(text):
            return False, (
                f"This request is blocked by Friday's content safety (cLaws): it "
                f"appears to request {category}. I can't generate that. Try a "
                f"different prompt."
            )
    if _minor_mode_active(minor_mode):
        ok, reason = check_minor_appropriate(text)
        if not ok:
            return False, reason
    return True, None


# ═══════════════════════════════════════════════════════════════════════════
#  PROCESS ORB — holographic in-flight indicator. Mirrors introspection.py /
#  creations.py: register → update(progress,label) → complete → fade. Every
#  helper is best-effort; a missing/failed orb never blocks generation.
# ═══════════════════════════════════════════════════════════════════════════

def _orb_start(label: str, icon: str = "🎨", name: str = "Creating"):
    try:
        pid = f"create-{uuid.uuid4().hex[:8]}"
        core.process_register(pid, name=name, label=label,
                              category="monitoring", icon=icon)
        return pid
    except Exception:
        return None


def _orb_update(pid, **kw) -> None:
    if not pid:
        return
    try:
        core.process_update(pid, **kw)
    except Exception:
        pass


def _defer(seconds: float, fn, *args) -> None:
    """Run `fn(*args)` after a delay so a completed/failed orb lingers briefly
    before fading. Under FRIDAY_TESTING it runs synchronously so no background
    timer thread survives the call (the smoke suite asserts a low thread count)."""
    if os.environ.get("FRIDAY_TESTING"):
        try:
            fn(*args)
        except Exception:
            pass
        return
    t = threading.Timer(seconds, fn, args=args)
    t.daemon = True
    t.start()


def _orb_fail(pid) -> None:
    if not pid:
        return
    try:
        core.process_update(pid, status="error", progress=1.0, label="Failed")
        _defer(3.0, core.process_remove, pid)
    except Exception:
        pass


# ═══════════════════════════════════════════════════════════════════════════
#  OUTPUT + METADATA
# ═══════════════════════════════════════════════════════════════════════════

def _slug(text: str, fallback: str = "creation") -> str:
    s = re.sub(r"[^\w\s-]", "", (text or "").lower()).strip()
    s = re.sub(r"[\s_-]+", "-", s).strip("-")
    return (s or fallback)[:40]


def _timestamp() -> str:
    """Timestamp for creation filenames, in a form no PII detector misreads.

    The old format was "%Y%m%d-%H%M%S" — e.g. 20260819-140523. That is
    fourteen digits separated by a dash, which matches the credit-card
    detector in sensitivity_classifier (`\\b(?:\\d[ -]?){13,19}\\b`), so every
    filename built from it classified TIER_3. The consequence was invisible
    and expensive: a video would render fine, and the tool result naming it
    was then withheld from the model as sensitive, so Friday could not see
    her own success and told the user the render had been blocked — working
    Veo videos in the creations record that Friday described as untested.

    The 'T' separator (ISO-8601) breaks the digit run while keeping the
    timestamp readable and sortable. The classifier is left alone: a
    false-positive filename is our problem to fix, not a reason to loosen a
    detector that guards real card numbers.
    """
    return datetime.now().strftime("%Y%m%dT%H%M%S")


def _ext_for_mime(mime: str, default: str) -> str:
    if not mime:
        return default
    sub = mime.split("/")[-1].lower()
    return {"jpeg": "jpg", "x-png": "png"}.get(sub, sub) or default


def _write_metadata(filename: str, meta: Dict[str, Any]) -> None:
    """Write a metadata sidecar for a generated file (outside CREATIONS_DIR)."""
    try:
        CREATIVE_META_DIR.mkdir(parents=True, exist_ok=True)
        (CREATIVE_META_DIR / f"{filename}.json").write_text(
            json.dumps(meta, indent=2, ensure_ascii=False, default=str),
            encoding="utf-8")
    except Exception as e:
        print(f"  [creative] metadata write failed for {filename}: {e}")


def creation_metadata(filename: str) -> Optional[Dict[str, Any]]:
    """Read the generation metadata for a creation file, or None."""
    try:
        p = CREATIVE_META_DIR / f"{Path(filename).name}.json"
        if p.exists():
            return json.loads(p.read_text(encoding="utf-8"))
    except Exception:
        pass
    return None


def _save_bytes(data: bytes, filename: str) -> Path:
    CREATIONS_DIR.mkdir(parents=True, exist_ok=True)
    dest = CREATIONS_DIR / filename
    dest.write_bytes(data)
    return dest


def _file_record(filename: str, kind: str) -> Dict[str, str]:
    return {
        "filename": filename,
        "kind": kind,
        "url": f"/api/creations/{filename}",
        "framed_url": f"/creation/{filename}",
        "path": str(CREATIONS_DIR / filename),
    }


def _notify(filename: str) -> None:
    """Fire the standard creation-complete notification (orb handled here)."""
    try:
        from agent_friday.services.creations import _notify_creation
        _notify_creation(filename, orb_pid=None)
    except Exception as e:
        print(f"  [creative] notify failed for {filename}: {e}")


# ═══════════════════════════════════════════════════════════════════════════
#  CLIENT
# ═══════════════════════════════════════════════════════════════════════════

def is_available() -> bool:
    """True if a Gemini API key is configured (creative generation is possible)."""
    return bool(getattr(core, "GEMINI_API_KEY", ""))


def _client():
    """Construct a google-genai client, or raise a clear error. Lazy import."""
    if not is_available():
        raise RuntimeError(
            "No Gemini API key configured. Creative generation needs GEMINI_API_KEY "
            "(set via Settings → Connections or as an environment variable).")
    from agent_friday.services import cloud_intent as _cloud_intent
    _cloud_intent.require("google-gemini", "creative generation (Gemini)", "")
    from google import genai  # lazy — import-safe without the SDK
    return genai.Client(api_key=core.GEMINI_API_KEY)  # pragma: allowlist secret


def _unavailable(kind: str) -> Dict[str, Any]:
    return {
        "status": "unavailable",
        "message": (f"{kind} generation needs a Gemini API key. Set GEMINI_API_KEY "
                    f"via Settings → Connections or as an environment variable, then try again."),
    }


def _write_creative_provenance(file_rec: Dict[str, str], kind: str, prompt: str,
                               model: str, api_model: str,
                               demo: bool = False, license=None) -> None:
    """Sign a C2PA ContentCredential for a generated artifact (Layer 2).
    Best-effort — a provenance failure never breaks a generation. ``license`` is
    the creator's per-piece choice (terms + optional price); None → the
    conservative all-rights-reserved default."""
    try:
        from agent_friday.services import provenance
        tool = {"tool": f"creative_engine.generate_{kind}", "model": model,
                "api_model": api_model,
                "prompt_hash": provenance.hash_text(prompt)}
        if demo:
            tool["demo"] = True
        provenance.write(file_rec["path"], tool_chain=[tool], media_type=kind,
                         license=license)
    except Exception:
        pass


def _demo_creation(kind: str, prompt: str, model: str, api_model: str,
                   project_id: Optional[str] = None, license=None) -> Dict[str, Any]:
    """Graceful degradation when cloud generation is unavailable: write a real
    artifact describing what WOULD be generated (instead of breaking), sign its
    provenance, and surface it in the gallery. Used by the autonomous daily
    creation and the full-production pipeline, never by the bare no-key API call
    (which keeps returning 'unavailable')."""
    orb = _orb_start(f"{kind.title()} (demo mode)…", icon="🎨",
                     name=f"{kind.title()} — demo")
    try:
        lines = [
            f"# 🎨 Friday — {kind.title()} (demo preview)",
            "",
            f"> Cloud {kind} generation is unavailable (no Gemini key). This "
            f"describes what Friday *would* render with **{model}** "
            f"({api_model}). Add a Gemini key to produce the real {kind}.",
            "",
            f"**Prompt:** {prompt}",
        ]
        fname = f"friday-{kind}-demo-{_timestamp()}-{uuid.uuid4().hex[:4]}.md"
        _save_bytes("\n".join(lines).encode("utf-8"), fname)
        rec = _file_record(fname, kind)
        _write_metadata(fname, {"kind": kind, "demo": True, "prompt": prompt,
                                "model": model, "api_model": api_model,
                                "created": datetime.now().isoformat()})
        _write_creative_provenance(rec, kind, prompt, model, api_model, demo=True,
                                   license=license)
        if project_id:
            try:
                from agent_friday.services import creative_memory
                creative_memory.add_asset(project_id, fname)
            except Exception:
                pass
        _orb_update(orb, status="completed", progress=1.0, label="Demo ready")
        _defer(3.0, _safe_remove, orb)
        _notify(fname)
        return {"status": "demo", "kind": kind, "files": [rec], "model": model,
                "api_model": api_model, "prompt": prompt,
                "message": (f"Cloud {kind} is unavailable — wrote a demo preview "
                            f"describing it instead.")}
    except Exception as e:
        _orb_fail(orb)
        return {"status": "unavailable",
                "message": ExceptionText(f"{kind} unavailable; demo mode failed: {e}")}


# ═══════════════════════════════════════════════════════════════════════════
#  IMAGE GENERATION  (Nano Banana Pro / Nano Banana 2)
# ═══════════════════════════════════════════════════════════════════════════

# Named style presets appended to the prompt. "none" leaves the prompt verbatim.
IMAGE_STYLES = {
    "none": "",
    "photorealistic": "Photorealistic, natural lighting, high detail, 35mm photograph.",
    "cinematic": "Cinematic, dramatic lighting, shallow depth of field, film still.",
    "digital-art": "Polished digital art, vivid colors, clean rendering.",
    "watercolor": "Soft watercolor painting, gentle washes, textured paper.",
    "oil-painting": "Rich oil painting, visible brushstrokes, classical composition.",
    "anime": "Anime / manga illustration style, crisp linework, cel shading.",
    "3d-render": "High-quality 3D render, physically-based materials, soft global illumination.",
    "neon": "Neon-noir, glowing accents, dark background, cyberpunk palette.",
    "minimalist": "Minimalist, flat design, lots of negative space, limited palette.",
    "sketch": "Pencil sketch, hand-drawn linework, monochrome.",
}


def _compose_scene_dna_prompt(prompt: str, scene_dna: Optional[dict],
                              project_id: Optional[str]) -> str:
    """Fold a Scene DNA (layered prompt) and the project's Series Bible into the
    flat prompt. Character names in the DNA are expanded to their canonical
    visual descriptions from the Bible so a named character renders consistently.

    Returns the combined prompt (the explicit ``prompt`` is appended as an extra
    constraint when both are present). Best-effort: a malformed DNA or a missing
    project never breaks generation — it just falls back to the plain prompt.
    """
    if not scene_dna:
        return prompt
    try:
        from agent_friday.services import scene_dna as _sd
        char_desc = {}
        names = _sd.SceneDNA.from_dict(scene_dna).character_names()
        if project_id and names:
            try:
                from agent_friday.services import creative_memory
                char_desc = creative_memory.character_context(project_id, names)
            except Exception:
                char_desc = {}
        rendered = _sd.render(scene_dna, character_descriptions=char_desc)
        if rendered and prompt.strip():
            return f"{rendered} {prompt.strip()}"
        return rendered or prompt
    except Exception:
        return prompt


def _compose_image_prompt(prompt: str, style: Optional[str], aspect_ratio: str) -> str:
    parts = [prompt.strip()]
    style_text = IMAGE_STYLES.get((style or "none").strip().lower())
    if style_text is None and style:                 # custom free-text style
        style_text = style.strip()
    if style_text:
        parts.append(f"Style: {style_text}")
    if aspect_ratio and aspect_ratio in IMAGE_ASPECT_RATIOS:
        parts.append(f"Aspect ratio {aspect_ratio}.")
    return " ".join(parts)


def _image_config(types, aspect_ratio: str):
    """Build a GenerateContentConfig for image output, degrading gracefully when
    the installed SDK lacks the newer image_config / ImageConfig fields."""
    base = {"response_modalities": ["TEXT", "IMAGE"]}
    if aspect_ratio in IMAGE_ASPECT_RATIOS:
        try:
            return types.GenerateContentConfig(
                image_config=types.ImageConfig(aspect_ratio=aspect_ratio), **base)
        except Exception:
            pass
    return types.GenerateContentConfig(**base)


def _spend_cap_halt(what: str, provider: str = "creative-cloud") -> Optional[Dict[str, Any]]:
    """The user's spending caps (services/spend_guard). At the entry point, before any paid creative backend is
    chosen, `provider` is "creative-cloud": every backend here is cloud-billed, so the global caps hold there. Once
    a backend is chosen it is checked again under its own name (higgsfield, kie, gemini), so a cap of that
    provider's own stops it while the others run (tests/unit/test_spend_guard.py:
    test_a_creative_backend_over_its_cap_is_refused_when_it_is_chosen). Returns the blocked envelope this module's
    callers already understand, or None to proceed."""
    try:
        from agent_friday.services import spend_guard as _sg
        _sg.check(provider, what=what)
    except ImportError:
        return None
    except Exception as e:
        if type(e).__name__ != "SpendCapReached":
            return None
        return {"status": "blocked", "reason": getattr(e, "user_message", None) or exception_text(e),
                "spend_cap": True, "files": []}
    return None


def generate_image(prompt: str, *, model: Optional[str] = None,
                   aspect_ratio: str = "1:1", style: Optional[str] = None,
                   n: int = 1, session_ctx: Optional[dict] = None,
                   scene_dna: Optional[dict] = None,
                   project_id: Optional[str] = None,
                   allow_demo: bool = False, license=None,
                   system: bool = False, prompts=None) -> Dict[str, Any]:
    """Generate one or more images from a text prompt via a Gemini image model.

    scene_dna: an optional layered Scene DNA (services/scene_dna) — its setting/
        characters/action/mood/style layers compose into the prompt, and named
        characters are expanded to their Series-Bible looks (via project_id).
    project_id: when given, generated files are also attached to that creative
        project's asset gallery (services/creative_memory).

    Returns {status:'ok', files:[...], model, api_model, prompt, ...} on success,
    or {status:'blocked'|'unavailable'|'error', ...}. Never raises.
    """
    halted = _spend_cap_halt("image generation")
    if halted:
        return halted
    prompt = _compose_scene_dna_prompt(prompt or "", scene_dna, project_id)
    # One place decides, and it is legible to the user (services/creative_policy).
    # It delegates to check_content_safety, so with the shipped defaults this is
    # bit-for-bit the behaviour that was here before — the policy became
    # readable and settable, it did not move.
    try:
        from agent_friday.services.creative_policy import evaluate as _evaluate
        allowed, reason = _evaluate(prompt)
    except Exception:
        allowed, reason = check_content_safety(prompt)
    if not allowed:
        return {"status": "blocked", "reason": reason}
    # DISTINCT prompts in one batch. Every one is gated individually — a batch
    # must not be a way to slip a prompt past the check that governs a single
    # request.
    opts_prompts = [str(p).strip() for p in (prompts or []) if str(p or "").strip()]
    for _p in opts_prompts:
        try:
            from agent_friday.services.creative_policy import evaluate as _ev
            _pok, _pwhy = _ev(_p)
        except Exception:
            _pok, _pwhy = check_content_safety(_p)
        if not _pok:
            return {"status": "blocked", "reason": _pwhy}
    # ── Routed local image generation (D8). ────────────────────────────────
    # When the creative seat names the on-device model, generate here and never
    # reach for a cloud key. Checked BEFORE `is_available()`, which asks whether
    # the *Gemini* client is configured — an on-device generation must not be
    # refused for want of a cloud credential, which is precisely how a working
    # local image stack stayed invisible.
    try:
        from agent_friday.services import local_image as _local_image
        _requested = model or _configured_image_model()
        # Any on-device model whose weights are really here, not just the one
        # that used to be the only one. Z-Image and SD 3.5 Medium both land
        # here; the check is `is_installed` rather than mere membership so a
        # half-downloaded model falls through to cloud instead of failing at
        # the sampler.
        if _requested in _local_image.MODELS and _local_image.is_installed(_requested):
            # `n` used to stop here. The tool schema advertises it, the cloud
            # path honours it, and this line dropped it — so "make me three"
            # produced one, the model called again to make up the shortfall,
            # and every repeat came back identical because the seed never
            # varied. Nine files, three pictures, twenty minutes, and a GPU
            # lease taken and released nine times.
            out = _local_image.generate(prompt, aspect_ratio=aspect_ratio,
                                        system=system, n=n,
                                        prompts=opts_prompts,
                                        model=_requested)
            out.setdefault("api_model", out.get("model") or _requested)
            out.setdefault("prompt", prompt)
            for f in out.get("files") or []:
                if isinstance(f, dict) and f.get("path") and not f.get("system_generated"):
                    _write_creative_provenance(f, "image", prompt, _requested, out.get("api_model") or _requested)
            return out
    except Exception as _li_err:                 # never break the cloud path
        log.warning("local image dispatch skipped: %s", _li_err)

    # Every branch below sends the prompt to a cloud provider (Higgsfield,
    # kie.ai, Gemini). Local only never reaches one: with no on-device image
    # model installed, say so rather than send the prompt off the machine.
    from agent_friday.services.local_only_guard import routing_mode as _routing_mode
    if _routing_mode() == "local_only":
        return {
            "status": "unavailable",
            "message": ("Image generation is not done: Local only is on and no "
                        "on-device image model is installed, so the prompt was "
                        "not sent to a cloud provider. Install a local image "
                        "model in Settings → Models, or switch routing to "
                        "allow the cloud."),
        }

    # ── Higgsfield-seated image models. ───────────────────────────────────
    # Checked BEFORE `is_available()` for the same reason the local branch is:
    # that function asks whether the *Gemini* client is configured, and a
    # Higgsfield generation must not be refused for want of a Google
    # credential it never uses. Membership is decided by the enumerated
    # catalogue, so this only fires for ids Friday has actually seen the
    # provider offer — the picker and the dispatcher read the same list.
    try:
        from agent_friday.services import higgsfield_generate as _hf
        _requested_hf = model or _configured_image_model()
        if _hf.is_higgsfield_model(_requested_hf):
            halted = _spend_cap_halt("image generation", provider="higgsfield")
            if halted:
                return halted
            return _hf.generate("image", prompt, model=_requested_hf,
                                aspect_ratio=aspect_ratio, n=n)
    except Exception as _hf_err:                 # never break the cloud path
        log.warning("higgsfield image dispatch skipped: %s", _hf_err)

    # ── kie.ai-seated image models. ────────────────────────────────────────
    # Same rationale as the Higgsfield branch above: checked before the
    # Gemini-specific `is_available()`, and only fires for ids kie.ai's
    # hand-curated catalogue actually carries (services/provider_registry.py
    # — "kie" entry).
    try:
        from agent_friday.services import kie_generate as _kie
        _requested_kie = model or _configured_image_model()
        if _kie.is_kie_model(_requested_kie):
            halted = _spend_cap_halt("image generation", provider="kie")
            if halted:
                return halted
            return _kie.generate("image", prompt, model=_requested_kie,
                                 aspect_ratio=aspect_ratio, n=n)
    except Exception as _kie_err:                 # never break the cloud path
        log.warning("kie.ai image dispatch skipped: %s", _kie_err)

    if not is_available():
        if allow_demo:
            return _demo_creation("image", prompt, model or DEFAULT_IMAGE_MODEL,
                                  resolve_image_model(model), project_id, license)
        return _unavailable("Image")

    try:
        n = max(1, min(int(n), 4))
    except (TypeError, ValueError):
        n = 1
    if aspect_ratio not in IMAGE_ASPECT_RATIOS:
        aspect_ratio = "1:1"
    api_model = resolve_image_model(model)
    full_prompt = _compose_image_prompt(prompt, style, aspect_ratio)
    # Gemini image gen is cloud — gate the user's prompt before it leaves.
    from agent_friday.services import egress_gate as _eg
    halted = _spend_cap_halt("image generation", provider="gemini")
    if halted:
        return halted
    full_prompt = _eg.gate_text(full_prompt, "gemini", "image.prompt")

    orb = _orb_start(f"Generating image — {(model or DEFAULT_IMAGE_MODEL)}…",
                     icon="🎨", name="Generating image")
    try:
        from google.genai import types
        client = _client()
        from agent_friday.services import visible_jobs as _vj
        _vj.note_inference(api_model, local=False)
        _orb_update(orb, progress=0.3, label="Painting…")

        files: List[Dict[str, str]] = []
        for i in range(n):
            response = client.models.generate_content(
                model=api_model,
                contents=full_prompt,
                config=_image_config(types, aspect_ratio),
            )
            # Cost metering: this direct Gemini image call must reach the
            # ledger. Never allowed to break image generation.
            try:
                from agent_friday.services import cost_meter as _cm
                _um = getattr(response, "usage_metadata", None)
                _cm.meter("gemini", api_model, {
                    "input_tokens": getattr(_um, "prompt_token_count", 0) or 0,
                    "output_tokens": getattr(_um, "candidates_token_count", 0) or 0,
                }, kind="creative")
            except Exception:
                pass
            saved = _extract_and_save_images(response, prompt, single=True)
            files.extend(saved)
            _orb_update(orb, progress=0.3 + 0.6 * ((i + 1) / n),
                       label=f"Saved {len(files)} image(s)…")

        if not files:
            _orb_fail(orb)
            return {"status": "error",
                    "message": "The model returned no image. Try rephrasing the prompt."}

        created = datetime.now().isoformat()
        for f in files:
            _write_metadata(f["filename"], {
                "kind": "image", "prompt": prompt, "full_prompt": full_prompt,
                "model": model or DEFAULT_IMAGE_MODEL, "api_model": api_model,
                "aspect_ratio": aspect_ratio, "style": style or "none",
                "created": created,
            })
            _write_creative_provenance(f, "image", prompt,
                                       model or DEFAULT_IMAGE_MODEL, api_model,
                                       license=license)
        # Attach to the creative project's asset gallery when one is targeted.
        if project_id:
            try:
                from agent_friday.services import creative_memory
                for f in files:
                    creative_memory.add_asset(project_id, f["filename"])
            except Exception:
                pass
        # Complete the orb and notify per file (notification handles its own UX).
        _orb_update(orb, status="completed", progress=1.0, label="Done")
        _defer(3.0, _safe_remove, orb)
        for f in files:
            _notify(f["filename"])

        return {"status": "ok", "kind": "image", "files": files,
                "model": model or DEFAULT_IMAGE_MODEL, "api_model": api_model,
                "prompt": prompt, "aspect_ratio": aspect_ratio,
                "style": style or "none"}
    except Exception as e:
        _orb_fail(orb)
        import traceback
        traceback.print_exc()
        return {"status": "error", "message": ExceptionText(f"Image generation failed: {e}")}


def _extract_and_save_images(response, prompt: str, single: bool = False) -> List[Dict[str, str]]:
    """Pull inline image parts out of a generate_content response and save them."""
    out: List[Dict[str, str]] = []
    try:
        candidates = response.candidates or []
    except Exception:
        candidates = []
    for cand in candidates:
        parts = getattr(getattr(cand, "content", None), "parts", None) or []
        for part in parts:
            inline = getattr(part, "inline_data", None)
            if not inline or not getattr(inline, "data", None):
                continue
            mime = getattr(inline, "mime_type", "") or ""
            if mime and not mime.startswith("image/"):
                continue
            ext = _ext_for_mime(mime, "png")
            fname = f"friday-image-{_timestamp()}-{uuid.uuid4().hex[:4]}.{ext}"
            data = inline.data
            if isinstance(data, str):                # some SDKs hand back base64
                import base64
                data = base64.b64decode(data)
            _save_bytes(data, fname)
            out.append(_file_record(fname, "image"))
            if single:
                return out
    return out


# ═══════════════════════════════════════════════════════════════════════════
#  VIDEO GENERATION  (Google Veo + Gemini Omni Flash — text/image-to-video)
# ═══════════════════════════════════════════════════════════════════════════

# Veo runs as a long-running operation. We poll it and drive the orb's progress
# bar toward a soft estimate so the UI shows motion during the (often 1-3 min)
# render. _VIDEO_EST_SECONDS is the estimate shown to the user, not a timeout.
_VIDEO_EST_SECONDS = 90
_VIDEO_POLL_SECONDS = 8
_VIDEO_MAX_WAIT_SECONDS = 600


def generate_video(prompt: str, *, model: Optional[str] = None,
                   aspect_ratio: str = "16:9", duration_seconds: Optional[int] = None,
                   image_path: Optional[str] = None, image_bytes: Optional[bytes] = None,
                   image_mime: Optional[str] = None,
                   session_ctx: Optional[dict] = None,
                   scene_dna: Optional[dict] = None,
                   project_id: Optional[str] = None,
                   allow_demo: bool = False, license=None) -> Dict[str, Any]:
    """Generate a video from a text prompt (and optionally a seed image) via Veo.

    Pass image_path or image_bytes for image-to-video. scene_dna/project_id are
    handled exactly as in generate_image() — the layered prompt + Series Bible
    compose into the prompt, and outputs attach to the project gallery. Returns
    the same envelope shape as generate_image(). Never raises.
    """
    halted = _spend_cap_halt("video generation")
    if halted:
        return halted
    prompt = _compose_scene_dna_prompt(prompt or "", scene_dna, project_id)
    # One place decides, and it is legible to the user (services/creative_policy).
    # It delegates to check_content_safety, so with the shipped defaults this is
    # bit-for-bit the behaviour that was here before — the policy became
    # readable and settable, it did not move.
    try:
        from agent_friday.services.creative_policy import evaluate as _evaluate
        allowed, reason = _evaluate(prompt)
    except Exception:
        allowed, reason = check_content_safety(prompt)
    if not allowed:
        return {"status": "blocked", "reason": reason}

    # ── Routed local video generation. ────────────────────────────────────
    # Same rationale and placement as generate_image()'s local_image branch:
    # checked before `is_available()`, which only asks whether the *Gemini*
    # client is configured — an on-device generation must not be refused for
    # want of a cloud credential it never uses. `is_installed` (not mere
    # membership) so a half-downloaded model falls through to cloud instead of
    # failing partway through a render.
    try:
        from agent_friday.services import local_video as _local_video
        _requested_lv = model or _configured_video_model()
        if (_requested_lv in _local_video.MODELS
                and _local_video.is_installed(_requested_lv)):
            out = _local_video.generate(prompt, aspect_ratio=aspect_ratio,
                                        duration_seconds=duration_seconds or 0,
                                        model=_requested_lv)
            out.setdefault("api_model", out.get("model") or _requested_lv)
            out.setdefault("prompt", prompt)
            for f in out.get("files") or []:
                if isinstance(f, dict) and f.get("path") and not f.get("system_generated"):
                    _write_creative_provenance(f, "video", prompt, _requested_lv, out.get("api_model") or _requested_lv)
            return out
    except Exception as _lv_err:                 # never break the cloud path
        log.warning("local video dispatch skipped: %s", _lv_err)

    # Every branch below sends the prompt to a cloud provider (Higgsfield,
    # kie.ai, Veo). Local only never reaches one, as for generate_image().
    from agent_friday.services.cloud_mode_policy import cloud_media_refusal
    _refused = cloud_media_refusal("video")
    if _refused:
        return _refused

    # ── Higgsfield-seated video models. ───────────────────────────────────
    # Before the `is_available()` Gemini check, for the same reason as the
    # image path: a Seedance or Kling generation must not be refused for want
    # of a Google credential it never touches. Only fires for ids the
    # enumerated catalogue actually carries.
    try:
        from agent_friday.services import higgsfield_generate as _hf
        _requested_hf = model or _configured_video_model()
        if _hf.is_higgsfield_model(_requested_hf):
            _extra = {}
            if duration_seconds:
                # Only models that publish a `duration` parameter get one —
                # sending it to a model without it is a guess at the API.
                if "duration" in (_hf.model_constraints(_requested_hf) or {}):
                    _extra["duration"] = int(duration_seconds)
            halted = _spend_cap_halt("video generation", provider="higgsfield")
            if halted:
                return halted
            return _hf.generate("video", prompt, model=_requested_hf,
                                aspect_ratio=aspect_ratio, extra=_extra)
    except Exception as _hf_err:                 # never break the cloud path
        log.warning("higgsfield video dispatch skipped: %s", _hf_err)

    # ── kie.ai-seated video models. ────────────────────────────────────────
    try:
        from agent_friday.services import kie_generate as _kie
        _requested_kie = model or _configured_video_model()
        if _kie.is_kie_model(_requested_kie):
            _extra = {}
            if duration_seconds:
                _extra["duration"] = int(duration_seconds)
            halted = _spend_cap_halt("video generation", provider="kie")
            if halted:
                return halted
            return _kie.generate("video", prompt, model=_requested_kie,
                                 aspect_ratio=aspect_ratio, extra=_extra)
    except Exception as _kie_err:                 # never break the cloud path
        log.warning("kie.ai video dispatch skipped: %s", _kie_err)

    if not is_available():
        if allow_demo:
            return _demo_creation("video", prompt, model or DEFAULT_VIDEO_MODEL,
                                  resolve_video_model(model), project_id, license)
        return _unavailable("Video")

    if aspect_ratio not in VIDEO_ASPECT_RATIOS:
        aspect_ratio = "16:9"
    api_model = resolve_video_model(model)

    # Resolve a seed image (image-to-video) from a path if bytes weren't given.
    seed_bytes, seed_mime = image_bytes, image_mime
    if seed_bytes is None and image_path:
        from agent_friday.services import seed_images as _si
        ok, why = _si.check_running_call(image_path)
        if not ok:
            return {"status": "needs_approval",
                    "message": (f"The seed image was not uploaded: {why}. It "
                                f"needs the owner's approval first.")}
        seed_bytes, seed_mime = _load_seed_image(image_path)
        if seed_bytes is None:
            return {"status": "error",
                    "message": f"Could not read seed image: {image_path}"}

    mode = "image-to-video" if seed_bytes else "text-to-video"

    # Cloud egress: from here the prompt (user text plus Series-Bible /
    # scene-DNA context) goes to Google, as a Veo long-running operation or an
    # Omni interaction. generate_image gates its prompt at this same point,
    # and the video path must too.
    from agent_friday.services import egress_gate as _eg
    halted = _spend_cap_halt("video generation", provider="gemini")
    if halted:
        return halted
    prompt = _eg.gate_text(prompt, "gemini", "video.prompt")
    if not prompt:
        return {"status": "blocked",
                "reason": "the video prompt was withheld by the egress gate"}

    # Gemini Omni Flash renders synchronously over the Interactions API —
    # an entirely different call shape from Veo’s long-running operation.
    if _is_omni_model(api_model):
        return _generate_video_omni(prompt, api_model=api_model,
                                    requested_model=model,
                                    aspect_ratio=aspect_ratio,
                                    seed_bytes=seed_bytes, seed_mime=seed_mime,
                                    mode=mode, duration_seconds=duration_seconds,
                                    image_path=image_path,
                                    project_id=project_id, license=license)

    orb = _orb_start(f"Generating video (~{_VIDEO_EST_SECONDS // 60 or 1}-2 min)…",
                     icon="🎬", name="Generating video")
    try:
        from google.genai import types
        client = _client()
        _orb_update(orb, progress=0.1, label="Submitting to Veo…")

        cfg_kwargs: Dict[str, Any] = {"aspect_ratio": aspect_ratio,
                                      "number_of_videos": 1}
        if duration_seconds:
            try:
                cfg_kwargs["duration_seconds"] = int(duration_seconds)
            except (TypeError, ValueError):
                pass
        # person_generation default keeps Veo's own policy in force.
        config = _build_video_config(types, cfg_kwargs)

        gen_kwargs: Dict[str, Any] = {"model": api_model, "prompt": prompt,
                                      "config": config}
        if seed_bytes:
            gen_kwargs["image"] = _seed_image_obj(types, seed_bytes, seed_mime)

        operation = client.models.generate_videos(**gen_kwargs)

        # ── Poll the long-running operation ──
        waited = 0
        while not _op_done(operation) and waited < _VIDEO_MAX_WAIT_SECONDS:
            time.sleep(_VIDEO_POLL_SECONDS)
            waited += _VIDEO_POLL_SECONDS
            operation = client.operations.get(operation)
            # Soft progress: ramp 0.1 → 0.9 over the estimate, then hold.
            frac = min(0.9, 0.1 + 0.8 * (waited / max(1, _VIDEO_EST_SECONDS)))
            _orb_update(orb, progress=frac,
                       label=f"Rendering… {waited}s elapsed")

        if not _op_done(operation):
            _orb_fail(orb)
            return {"status": "error",
                    "message": f"Video generation timed out after {_VIDEO_MAX_WAIT_SECONDS}s."}

        _orb_update(orb, progress=0.92, label="Downloading video…")
        files = _extract_and_save_videos(operation, client, prompt)
        if not files:
            _orb_fail(orb)
            return {"status": "error",
                    "message": "Veo finished but returned no video (it may have been "
                               "filtered). Try a different prompt."}

        # Cost metering: Veo spend must reach the ledger. Flat per-second rate, not
        # token-based — see _VEO_PER_SECOND_USD's comment for the confidence
        # caveat (no audio/4K surcharge accounted for). Never allowed to
        # break video generation.
        try:
            from agent_friday.services import cost_meter as _cm
            _secs = duration_seconds or _VEO_DEFAULT_DURATION_S
            _rate = _VEO_PER_SECOND_USD.get(api_model)
            if _rate is not None:
                _cm.record("gemini", api_model, cost_usd=round(_rate * _secs, 6),
                          kind="creative")
        except Exception:
            pass

        created = datetime.now().isoformat()
        for f in files:
            _write_metadata(f["filename"], {
                "kind": "video", "mode": mode, "prompt": prompt,
                "model": model or DEFAULT_VIDEO_MODEL, "api_model": api_model,
                "aspect_ratio": aspect_ratio,
                "duration_seconds": duration_seconds,
                "seed_image": Path(image_path).name if image_path else None,
                "created": created,
            })
            _write_creative_provenance(f, "video", prompt,
                                       model or DEFAULT_VIDEO_MODEL, api_model,
                                       license=license)
        if project_id:
            try:
                from agent_friday.services import creative_memory
                for f in files:
                    creative_memory.add_asset(project_id, f["filename"])
            except Exception:
                pass
        _orb_update(orb, status="completed", progress=1.0, label="Done")
        _defer(3.0, _safe_remove, orb)
        for f in files:
            _notify(f["filename"])

        return {"status": "ok", "kind": "video", "mode": mode, "files": files,
                "model": model or DEFAULT_VIDEO_MODEL, "api_model": api_model,
                "prompt": prompt, "aspect_ratio": aspect_ratio,
                "duration_seconds": duration_seconds}
    except Exception as e:
        _orb_fail(orb)
        import traceback
        traceback.print_exc()
        return {"status": "error", "message": ExceptionText(f"Video generation failed: {e}")}


def _build_video_config(types, cfg_kwargs: Dict[str, Any]):
    """Construct a GenerateVideosConfig, dropping any kwarg the installed SDK
    doesn't accept (older SDKs lack duration_seconds, etc.)."""
    try:
        return types.GenerateVideosConfig(**cfg_kwargs)
    except TypeError:
        for k in ("duration_seconds", "number_of_videos", "aspect_ratio"):
            cfg_kwargs.pop(k, None)
            try:
                return types.GenerateVideosConfig(**cfg_kwargs)
            except TypeError:
                continue
        return types.GenerateVideosConfig()


def _seed_image_obj(types, data: bytes, mime: Optional[str]):
    return types.Image(image_bytes=data, mime_type=mime or "image/png")


def _image_mime(data: bytes) -> Optional[str]:
    """The image type the bytes themselves declare, or None if they are not a
    PNG, JPEG, GIF or WebP image."""
    if data.startswith(b"\x89PNG"):
        return "image/png"
    if data.startswith(b"\xff\xd8"):
        return "image/jpeg"
    if data[:6] in (b"GIF87a", b"GIF89a"):
        return "image/gif"
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "image/webp"
    return None


def load_local_image(image_path: str):
    """Read a local image the owner or the model named, for sending to a
    vision or generation API. Returns (bytes, mime) or (None, None).

    Accepts an absolute path, a home-relative path, or a creation filename in
    CREATIONS_DIR (services/seed_images.resolve). A file outside Friday's
    creations is read only when the owner named it in this conversation or
    approved this call (seed_images.check_running_call); anything else is
    refused here even if a caller skipped the governance checkpoint. Only
    bytes that are themselves an image are returned, so a path pointed at a
    key file, a settings export or any other document never reaches a cloud
    call dressed as a seed image.
    """
    try:
        from agent_friday.services import seed_images as _si
        p = _si.resolve(image_path)
        if p is None or not p.is_file():
            return None, None
        ok, _why = _si.check_running_call(image_path)
        if not ok:
            return None, None
        data = p.read_bytes()
        mime = _image_mime(data)
        if mime is None:
            return None, None
        return data, mime
    except Exception:
        return None, None


def _load_seed_image(image_path: str):
    """Load a seed image for image-to-video (see load_local_image)."""
    return load_local_image(image_path)


def _op_done(operation) -> bool:
    return bool(getattr(operation, "done", False))


def _extract_and_save_videos(operation, client, prompt: str) -> List[Dict[str, str]]:
    """Pull generated videos out of a finished Veo operation and save them.

    Handles SDK shape differences: operation.response vs operation.result, and
    inline video_bytes vs a downloadable file handle.
    """
    container = (getattr(operation, "response", None)
                 or getattr(operation, "result", None))
    videos = getattr(container, "generated_videos", None) or []
    out: List[Dict[str, str]] = []
    for gv in videos:
        video = getattr(gv, "video", None) or gv
        data = _video_bytes(video, client)
        if not data:
            continue
        fname = f"friday-video-{_timestamp()}-{uuid.uuid4().hex[:4]}.mp4"
        _save_bytes(data, fname)
        out.append(_file_record(fname, "video"))
    return out


def _video_bytes(video, client) -> Optional[bytes]:
    """Best-effort extraction of raw MP4 bytes across SDK versions."""
    data = getattr(video, "video_bytes", None)
    if data:
        return data
    # Newer SDK: the bytes live behind a Files download.
    try:
        client.files.download(file=video)
        data = getattr(video, "video_bytes", None)
        if data:
            return data
    except Exception:
        pass
    # Last resort: save() to a temp path then read it back.
    try:
        tmp = CREATIONS_DIR / f".veo-tmp-{uuid.uuid4().hex[:8]}.mp4"
        video.save(str(tmp))
        if tmp.exists():
            data = tmp.read_bytes()
            try:
                tmp.unlink()
            except Exception:
                pass
            return data
    except Exception:
        pass
    return None

# ── Gemini Omni Flash (Interactions API) ──────────────────────────────

_OMNI_MODEL_PREFIX = "gemini-omni"


def _is_omni_model(api_model) -> bool:
    return bool(api_model) and str(api_model).startswith(_OMNI_MODEL_PREFIX)


def _generate_video_omni(prompt, *, api_model, requested_model, aspect_ratio,
                         seed_bytes, seed_mime, mode, duration_seconds,
                         image_path, project_id, license=None):
    """Gemini Omni Flash video generation via the Interactions API.

    Omni is NOT a Veo-style long-running operation: interactions.create()
    blocks until the ~10s clip (with native audio) is rendered and hands
    back base64 MP4. duration_seconds is recorded in metadata but not sent
    — clip length is model-controlled in the current preview. Requires a
    google-genai new enough to expose client.interactions; older SDKs get
    a clear upgrade message instead of an AttributeError.
    """
    orb = _orb_start("Generating video with Gemini Omni…", icon="🎬",
                     name="Generating video")
    try:
        client = _client()
        interactions = getattr(client, "interactions", None)
        if interactions is None:
            _orb_fail(orb)
            return {"status": "error",
                    "message": "Gemini Omni needs the Interactions API — "
                               "update the SDK: pip install -U google-genai"}
        _orb_update(orb, progress=0.15, label="Submitting to Gemini Omni…")

        if seed_bytes:
            payload = [
                {"type": "image",
                 "data": base64.b64encode(seed_bytes).decode("ascii"),
                 "mime_type": seed_mime or "image/png"},
                {"type": "text", "text": prompt},
            ]
        else:
            payload = prompt
        kwargs = {"model": api_model, "input": payload,
                  "response_format": {"type": "video",
                                      "aspect_ratio": aspect_ratio}}
        if seed_bytes:
            kwargs["generation_config"] = {
                "video_config": {"task": "image_to_video"}}

        _orb_update(orb, progress=0.35, label="Rendering with Omni…")
        interaction = interactions.create(**kwargs)

        data = _omni_video_bytes(interaction)
        if not data:
            _orb_fail(orb)
            return {"status": "error",
                    "message": "Gemini Omni finished but returned no video "
                               "(it may have been filtered). Try a "
                               "different prompt."}

        # Cost metering: Omni spend must reach the ledger (PRICING carries an
        # entry for this exact model id). The Interactions API response
        # exposes no usage/usage_metadata in the installed SDK, so this is an
        # ESTIMATE from the clip-length assumption documented at
        # _OMNI_ESTIMATED_CLIP_SECONDS, not a measurement — flagged. Never
        # allowed to break video generation.
        try:
            from agent_friday.services import cost_meter as _cm
            _est_tokens = _OMNI_ESTIMATED_CLIP_SECONDS * _OMNI_ESTIMATED_TOKENS_PER_SECOND
            _cm.meter("gemini", api_model,
                      {"input_tokens": 0, "output_tokens": _est_tokens},
                      kind="creative")
        except Exception:
            pass

        _orb_update(orb, progress=0.92, label="Saving video…")
        fname = f"friday-video-{_timestamp()}-{uuid.uuid4().hex[:4]}.mp4"
        _save_bytes(data, fname)
        files = [_file_record(fname, "video")]

        created = datetime.now().isoformat()
        for f in files:
            _write_metadata(f["filename"], {
                "kind": "video", "mode": mode, "prompt": prompt,
                "model": requested_model or DEFAULT_VIDEO_MODEL,
                "api_model": api_model,
                "aspect_ratio": aspect_ratio,
                "duration_seconds": duration_seconds,
                "seed_image": Path(image_path).name if image_path else None,
                "created": created,
            })
            _write_creative_provenance(f, "video", prompt,
                                       requested_model or DEFAULT_VIDEO_MODEL,
                                       api_model, license=license)
        if project_id:
            try:
                from agent_friday.services import creative_memory
                for f in files:
                    creative_memory.add_asset(project_id, f["filename"])
            except Exception:
                pass
        _orb_update(orb, status="completed", progress=1.0, label="Done")
        _defer(3.0, _safe_remove, orb)
        for f in files:
            _notify(f["filename"])
        return {"status": "ok", "kind": "video", "mode": mode,
                "files": files,
                "model": requested_model or DEFAULT_VIDEO_MODEL,
                "api_model": api_model, "prompt": prompt,
                "aspect_ratio": aspect_ratio,
                "duration_seconds": duration_seconds}
    except Exception as e:
        _orb_fail(orb)
        import traceback
        traceback.print_exc()
        return {"status": "error",
                "message": ExceptionText(f"Video generation failed: {e}")}


def _omni_video_bytes(interaction):
    """Extract MP4 bytes from an Interactions response (SDK or raw shape)."""
    def _b(data):
        try:
            return base64.b64decode(data) if isinstance(data, str) else bytes(data)
        except Exception:
            return None
    try:
        out = getattr(interaction, "output_video", None)
        data = getattr(out, "data", None) if out is not None else None
        if data:
            got = _b(data)
            if got:
                return got
    except Exception:
        pass
    # Raw/REST-ish shape: steps[].content[] with type == "video".
    try:
        steps = (getattr(interaction, "steps", None)
                 or (interaction.get("steps")
                     if isinstance(interaction, dict) else None) or [])
        for step in steps:
            content = (getattr(step, "content", None)
                       or (step.get("content")
                           if isinstance(step, dict) else None) or [])
            for part in content:
                ptype = getattr(part, "type", None) or (
                    part.get("type") if isinstance(part, dict) else None)
                if ptype != "video":
                    continue
                data = getattr(part, "data", None) or (
                    part.get("data") if isinstance(part, dict) else None)
                if data:
                    got = _b(data)
                    if got:
                        return got
    except Exception:
        pass
    return None


def _safe_remove(pid) -> None:
    try:
        core.process_remove(pid)
    except Exception:
        pass


# ═══════════════════════════════════════════════════════════════════════════
#  DISPATCHER — single entry point used by routes + tools.
# ═══════════════════════════════════════════════════════════════════════════

def generate(kind: str, prompt: str, **opts) -> Dict[str, Any]:
    """Dispatch to image/video generation by kind ('image' | 'video')."""
    k = (kind or "").strip().lower()
    if k in ("image", "img", "picture", "photo"):
        return generate_image(
            prompt,
            model=opts.get("model"),
            aspect_ratio=opts.get("aspect_ratio") or "1:1",
            style=opts.get("style"),
            n=opts.get("n", 1),
            session_ctx=opts.get("session_ctx"),
            scene_dna=opts.get("scene_dna"),
            project_id=opts.get("project_id"),
            allow_demo=opts.get("allow_demo", False),
            license=opts.get("license"),
            system=opts.get("system", False),
            prompts=opts.get("prompts"),
        )
    if k in ("video", "vid", "clip", "movie"):
        return generate_video(
            prompt,
            model=opts.get("model"),
            aspect_ratio=opts.get("aspect_ratio") or "16:9",
            duration_seconds=opts.get("duration_seconds"),
            image_path=opts.get("image_path"),
            image_bytes=opts.get("image_bytes"),
            image_mime=opts.get("image_mime"),
            session_ctx=opts.get("session_ctx"),
            scene_dna=opts.get("scene_dna"),
            project_id=opts.get("project_id"),
            allow_demo=opts.get("allow_demo", False),
            license=opts.get("license"),
        )
    if k in ("music", "song", "audio", "track"):
        from agent_friday.services import music_engine
        return music_engine.generate(prompt, **opts)
    return {"status": "error", "message": f"Unknown creative kind: {kind!r}"}
