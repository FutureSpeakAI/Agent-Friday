"""Can a COLD seat run on this machine right now, and if not, why -- in memory, not "not installed".

A cold seat (Qwen 4 35B A3B, Bonsai 2.5) is on disk with its engine but has no running server until the
Arbiter leases it for a deep turn. The seat picker used to ask only `local_seats.installed()`, which lists
running servers and daemon models, so every cold seat read as "not installed on this machine" (Stephen
12-09: Qwen 4 on disk, picker says not installed).

Two questions, kept apart so each answer is honest:

* `cold_seats()`  -- which store models are on disk WITH the engine that serves them. These are installed.
* `shortfall()`   -- for one of them, does its MEASURED footprint fit now? Only a measured footprint
  (`memory.gpu_mib_measured` / `host_mib_measured` on the shortlist row) is judged; an unmeasured model
  is not refused on a guess (the Arbiter's own admit() still guards the load).

Host memory counts what is free now PLUS what the main model gives back when it steps aside for the deep
turn (D2: the GPU brain seat parks; a CPU-placed sidekick, `-ngl 0`, stays). The card is judged on its
size less the desktop's reserve, since the lease clears Friday's own seats off it.
"""
from __future__ import annotations

import logging
import os

log = logging.getLogger(__name__)

#: Free host memory kept beyond the measured peak, so a deep turn never leaves Windows paging.
HOST_HEADROOM_MIB = 1536


def cold_seats() -> dict:
    """model_id -> record, for every store model whose weights AND engine are on this machine."""
    try:
        from agent_friday.services import model_store
        recs = model_store.available()
    except Exception:
        return {}
    out = {}
    for mid, rec in recs.items():
        eng = (rec or {}).get("engine")
        if eng and not os.path.isfile(str(eng)):
            continue          # weights without the runtime that loads them cannot be seated
        out[mid] = rec
    return out


def measured(model_id: str) -> dict | None:
    """The shortlist row's measured footprint, or None when it was never measured."""
    try:
        from agent_friday.services import model_shortlist
        mem = (model_shortlist.get(model_id) or {}).get("memory") or {}
        label = (model_shortlist.get(model_id) or {}).get("label")
    except Exception:
        return None
    gpu, host = mem.get("gpu_mib_measured"), mem.get("host_mib_measured")
    if not gpu and not host:
        return None
    return {"gpu_mib": int(gpu or 0), "host_mib": int(host or 0), "measured_at": mem.get("measured_at"),
            "label": label}


def _host_free_mib() -> int | None:
    try:
        import psutil
        return int(psutil.virtual_memory().available / 2 ** 20)
    except Exception:
        return None


def _main_seat_gives_back_mib() -> int:
    """Host memory held by Friday's GPU-placed llama-server seats, which park for a deep turn."""
    try:
        import psutil
    except Exception:
        return 0
    total = 0
    for p in psutil.process_iter(["name", "cmdline", "memory_info"]):
        try:
            if (p.info["name"] or "").lower() != "llama-server.exe" and (p.info["name"] or "") != "llama-server":
                continue
            cmd = [str(c) for c in (p.info["cmdline"] or [])]
            if ".friday" not in " ".join(cmd).lower():
                continue          # not one of Friday's seats
            if "-ngl" in cmd and cmd[cmd.index("-ngl") + 1:][:1] == ["0"]:
                continue          # CPU-placed sidekick: it stays up through a deep turn
            total += int(p.info["memory_info"].rss / 2 ** 20)
        except Exception:
            continue
    return total


def _card_usable_mib() -> tuple[int | None, str | None]:
    try:
        from agent_friday.services import hardware_profile as hp
        prof = hp.get()
        gpu = (prof.get("gpus") or [None])[0]
        if not gpu:
            return None, None
        reserve = hp.display_reserve_floor_mib(hp._os_family(), gpu)
        return int(gpu["vram_total_mib"]) - int(reserve or 0), gpu.get("name")
    except Exception:
        return None, None


def _gb(mib: int) -> str:
    return "%.1f GB" % (mib / 1024.0)


def shortfall(model_id: str, label: str | None = None) -> dict | None:
    """None when the model fits (or was never measured); else what is short, with one sentence for the user."""
    m = measured(model_id)
    if not m:
        return None
    name = label or m.get("label") or model_id
    usable, card = _card_usable_mib()
    if usable is not None and m["gpu_mib"] > usable:
        return {"resource": "vram", "need_mib": m["gpu_mib"], "have_mib": usable,
                "detail": ("%s is installed, but it needs about %s of graphics memory and %s has %s it can "
                           "use, so it cannot run on this card. Pick another deep-thinking model. Nothing was "
                           "changed." % (name, _gb(m["gpu_mib"]), card or "this card", _gb(usable)))}
    free = _host_free_mib()
    if free is None or not m["host_mib"]:
        return None
    back = _main_seat_gives_back_mib()
    need = m["host_mib"] + HOST_HEADROOM_MIB
    have = free + back
    if need <= have:
        return None
    return {"resource": "ram", "need_mib": need, "have_mib": have, "free_mib": free, "gives_back_mib": back,
            "detail": ("%s is installed, but it doesn't fit in memory right now: it needs about %s free while it "
                       "thinks, and about %s is free (%s now, plus %s the main model gives back when it steps "
                       "aside). Close some apps to free about %s (a browser or another AI app), then pick it "
                       "again, or use another deep-thinking model. Nothing was changed."
                       % (name, _gb(need), _gb(have), _gb(free), _gb(back), _gb(need - have)))}
