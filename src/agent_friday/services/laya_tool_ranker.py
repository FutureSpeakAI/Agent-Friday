"""Laya ranks the tools (MODEL_TIERS S4): EMB+EX, the ranker measured on the 208 quick commands on 12-03.

A tool's score is the larger of two cosines on the shared MiniLM (services/minilm):
  * the request against the tool's own "name: description", and
  * the request against the closest of that tool's example requests.
The examples are the synthetic requests shipped in resources/laya_tool_examples.json, plus the owner's
own GOLD choices from Laya's sealed personal store: a correction ("no, I meant X"), an answered
"did you mean" (askback) or a confirmed shadow. Nothing weaker counts, nothing is read while the vault
is locked, and a forgotten or expired row stops counting at the next refresh.

The margin (top-1 minus top-2) is how sure she is. At SURE or more her top tool is the pick; below it
her top k go to the backup the owner chose (MODEL_TIERS §0a). Measured 12-03: recall@12 96.2%, and at
margin >= 0.15 her pick is right on 98.6% of the 34% of commands she is that sure of.

FAILING OPEN. Every path that cannot rank returns None, "no opinion": the caller keeps its own ranking
(services/tool_selector). Her example index is built once per encoder in the background and cached on
disk, so a turn never waits for it; until it is ready, she has no opinion. Under FRIDAY_TESTING no
background thread starts (the house rule for background loops); tests call build_now().

Logs carry tool names and numbers, never the owner's words.
"""
from __future__ import annotations

import hashlib
import json
import logging
import os
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Dict, List, Optional

_log = logging.getLogger("friday.laya_tool_ranker")

SURE = 0.15
DEFAULT_K = 12
GOLD_KINDS = ("correction", "askback", "confirmed")
OWNER_REFRESH_S = 60.0
_RESOURCE = Path(__file__).resolve().parents[1] / "resources" / "laya_tool_examples.json"
_BATCH = 256


@dataclass
class Ranking:
    order: List[str]
    scores: List[float]
    margin: float


_lock = threading.RLock()
_S: dict = {}


def reset_for_tests(encoder: Optional[Callable] = None, examples: Optional[Dict[str, List[str]]] = None,
                    cache_dir: Optional[Path] = None, encoder_id: Optional[str] = None,
                    autostart: Optional[bool] = None) -> None:
    """Forget every index. Tests pass a stand-in encoder, examples and cache folder; None is the real thing.
    `autostart` (default: off under FRIDAY_TESTING) lets rank() start the background build itself."""
    if autostart is None:
        autostart = not os.environ.get("FRIDAY_TESTING")
    with _lock:
        _S.clear()
        _S.update(encoder=encoder, examples=examples, cache_dir=cache_dir, encoder_id=encoder_id, autostart=autostart,
                  ready=False, failed=False, thread=None, ex_vecs=None, ex_owner=None, ex_offsets=None,
                  desc={}, owner=None, owner_at=0.0, owner_thread=None)


reset_for_tests()


# ── the encoder ──────────────────────────────────────────────────────────────

def _model():
    from agent_friday.services import minilm
    return minilm.model("laya tool ranking")


def _encode(texts: List[str]):
    import numpy as np
    enc = _S.get("encoder")
    if enc is not None:
        return np.asarray(enc(list(texts)), dtype="float32")
    from agent_friday.services.inference_executor import run as _infer
    m = _model()
    out = _infer(m.encode, list(texts), normalize_embeddings=True, show_progress_bar=False)
    return np.asarray(out, dtype="float32").reshape(len(texts), -1)


def _encoder_id() -> str:
    if _S.get("encoder_id"):
        return _S["encoder_id"]
    if _S.get("encoder") is not None:
        return "injected-%x" % id(_S["encoder"])
    from agent_friday.services import minilm
    m = _model()
    ident = "%s/%s" % (getattr(m, "backend", "torch"), minilm.MODEL)
    if getattr(m, "backend", "") == "onnx":
        from agent_friday.services import laya2_encoder
        ident += "/" + laya2_encoder.MODEL_SHA256[:16]
    return ident


def _query_vector(query: str):
    import numpy as np
    if _S.get("encoder") is None:
        try:   # the turn's shared vector, when someone has computed it (services/turn_vector)
            from agent_friday.services import turn_vector
            v = turn_vector.compute(query)
            if v is not None:
                return np.asarray(v, dtype="float32")
        except Exception:
            pass
    return _encode([query])[0]


# ── the shipped examples ─────────────────────────────────────────────────────

def shipped_examples() -> dict:
    return json.loads(_RESOURCE.read_text(encoding="utf-8"))


def _examples() -> Dict[str, List[str]]:
    if _S.get("examples") is not None:
        return _S["examples"]
    return shipped_examples()["examples"]


def _cache_dir() -> Optional[Path]:
    if _S.get("cache_dir") is not None:
        return Path(_S["cache_dir"])
    try:
        from agent_friday.paths import runtime_dir
        return Path(runtime_dir()) / "cache"
    except Exception:
        return None


def build_now() -> bool:
    """Build (or load) the example index on this thread. False when she cannot rank on this machine."""
    import numpy as np
    try:
        ex = _examples()
        names = sorted(n for n, v in ex.items() if v)
        texts = [t for n in names for t in ex[n]]
        offsets, at = {}, 0
        for n in names:
            offsets[n] = (at, at + len(ex[n]))
            at += len(ex[n])
        blob = json.dumps({n: ex[n] for n in names}, sort_keys=True, ensure_ascii=False).encode("utf-8")
        key = hashlib.sha256(blob + b"\0" + _encoder_id().encode("utf-8")).hexdigest()[:20]
        folder = _cache_dir()
        path = folder / ("laya_tool_examples.%s.npz" % key) if folder else None
        vecs = None
        if path is not None and path.exists():
            try:
                with np.load(path) as z:
                    vecs = z["vecs"].astype("float32")
                if vecs.shape[0] != len(texts):
                    vecs = None
            except Exception:
                vecs = None
        if vecs is None:
            t0 = time.time()
            parts = [_encode(texts[i:i + _BATCH]) for i in range(0, len(texts), _BATCH)]
            vecs = np.concatenate(parts, axis=0) if parts else np.zeros((0, 1), dtype="float32")
            if path is not None:
                try:
                    path.parent.mkdir(parents=True, exist_ok=True)
                    tmp = path.with_suffix(".tmp.npz")
                    np.savez_compressed(tmp, vecs=vecs.astype("float16"))
                    tmp.replace(path)
                except Exception as e:
                    _log.info("laya tool examples not cached (%s)", type(e).__name__)
            _log.info("laya tool examples embedded: %d for %d tools in %.1fs", len(texts), len(names),
                      time.time() - t0)
        with _lock:
            _S.update(ex_vecs=vecs, ex_offsets=offsets, ready=True, failed=False)
        refresh_owner_examples()
        return True
    except Exception as e:
        with _lock:
            _S.update(ready=False, failed=True)
        _log.info("laya tool ranking unavailable (%s): the selector keeps its own ranking", type(e).__name__)
        return False


def ready() -> bool:
    return bool(_S.get("ready"))


def _ensure_started() -> None:
    with _lock:
        if not _S.get("autostart") or _S.get("ready") or _S.get("failed"):
            return
        t = _S.get("thread")
        if t is not None and t.is_alive():
            return
        t = threading.Thread(target=build_now, name="laya-tool-examples", daemon=True)
        _S["thread"] = t
        t.start()


# ── the owner's own choices (sealed; services/laya_personal_store) ───────────

def _owner_rows():
    """Every row Laya keeps for the current profile, or None (vault locked, or no profile)."""
    from agent_friday.services import laya_personal, laya_personal_store
    prof = laya_personal.current_profile()
    if prof is None:
        return None
    return laya_personal_store.load_rows(prof)


def refresh_owner_examples() -> None:
    """Re-read the owner's gold tool choices. Rows set aside, weaker kinds and non-tool labels never count."""
    try:
        rows = _owner_rows() or []
    except Exception:
        rows = []
    keep = [(r.get("label"), r.get("text")) for r in rows
            if r.get("kind") in GOLD_KINDS and not r.get("off")
            and isinstance(r.get("label"), str) and r.get("label") and r.get("text")]
    owner = None
    if keep:
        try:
            vecs = _encode([t for _, t in keep])
            owner = {"labels": [lbl for lbl, _ in keep], "vecs": vecs}
        except Exception:
            owner = None
    with _lock:
        _S.update(owner=owner, owner_at=time.monotonic())


def _maybe_refresh_owner() -> None:
    with _lock:
        if not _S.get("autostart"):
            return
        if time.monotonic() - _S.get("owner_at", 0.0) < OWNER_REFRESH_S:
            return
        t = _S.get("owner_thread")
        if t is not None and t.is_alive():
            return
        _S["owner_at"] = time.monotonic()
        t = threading.Thread(target=refresh_owner_examples, name="laya-tool-owner", daemon=True)
        _S["owner_thread"] = t
        t.start()


# ── ranking ──────────────────────────────────────────────────────────────────

def _desc_vectors(names: List[str], tools: list):
    sig = hashlib.sha256("|".join(names).encode("utf-8")).hexdigest()[:16]
    hit = _S["desc"].get(sig)
    if hit is not None:
        return hit
    texts = ["%s: %s" % (t.get("name") or "", (t.get("description") or "").strip()) for t in tools]
    vecs = _encode(texts)
    with _lock:
        if len(_S["desc"]) > 8:
            _S["desc"].clear()
        _S["desc"][sig] = vecs
    return vecs


def rank(tools, query: str) -> Optional[Ranking]:
    """Every tool in `tools`, best first, with her scores and margin; None when she has no opinion."""
    if not tools or not (query or "").strip():
        return None
    if not _S.get("ready"):
        _ensure_started()
        return None
    try:
        import numpy as np
        tools = [t.get("function") or t for t in tools]
        names = [t.get("name") or "" for t in tools]
        q = _query_vector(query)
        score = _desc_vectors(names, tools) @ q
        ex_vecs, offsets = _S["ex_vecs"], _S["ex_offsets"]
        if ex_vecs is not None and len(ex_vecs):
            sims = ex_vecs @ q
            for j, n in enumerate(names):
                span = offsets.get(n)
                if span and span[1] > span[0]:
                    score[j] = max(score[j], float(sims[span[0]:span[1]].max()))
        owner = _S.get("owner")
        if owner:
            osims = owner["vecs"] @ q
            index = {n: j for j, n in enumerate(names)}
            for lbl, s in zip(owner["labels"], osims):
                j = index.get(lbl)
                if j is not None:
                    score[j] = max(score[j], float(s))
        _maybe_refresh_owner()
        order = [int(i) for i in np.argsort(-score, kind="stable")]
        scores = [float(score[i]) for i in order]
        margin = scores[0] - scores[1] if len(scores) > 1 else scores[0]
        _log.debug("laya tools ranked: %d tools, top %s, margin %.3f", len(names), names[order[0]], margin)
        return Ranking(order=[names[i] for i in order], scores=scores, margin=float(margin))
    except Exception as e:
        _log.warning("laya tool ranking failed (%s): no opinion", type(e).__name__)
        return None


def decide(tools, query: str, k: int = DEFAULT_K) -> Optional[dict]:
    """Her decision for a turn: {"pick": tool or None, "margin", "shortlist": her top k}, or None."""
    r = rank(tools, query)
    if r is None:
        return None
    pick = r.order[0] if r.margin >= SURE else None
    _log.info("laya tool decision: %s (margin %.2f, %d tools)", pick or "unsure", r.margin, len(r.order))
    return {"pick": pick, "margin": r.margin, "shortlist": r.order[:max(1, int(k))]}
