"""
Agent Friday — never go quiet without saying so first.

The maintainer's ruling: "Friday should always warn the user when local
inference will (or might) cause her to go silent for any amount of time so
they can decide if cloud or scheduling for idle time would be better."

The failure mode is not the pause. A 53-second wait for the heavy model is
fine when you asked for depth and know what you are waiting on. The failure is
**unannounced** silence: the machine looks hung, you cannot tell whether it is
working or broken, and you had no chance to say "just use the cloud, I'm in a
hurry". Measured examples on the reference machine, all of which read as a fault:

  * first message of a session: ~13 s of model loading before a single token
  * asking for the heavy seat: 53.5 s cold load, then the brain is gone too
  * an image: ComfyUI cold start, ~93 s warm, ~180 s from cold
  * a batch drain: the whole queue, under one lease, with the card taken

This module answers one question — *"if I do this now, will Friday go quiet,
for how long, and how sure are we?"* — and it answers in the three-way shape
the maintainer approved for heavy work: run it now locally, send it to the
cloud instead, or schedule it for when the machine is idle.

Two rules it holds itself to.

**"Might" is a legitimate answer and must be said as one.** A model may or may
not still be resident; Ollama evicts on its own criteria and we cannot see its
intent. Reporting a possible pause as certain trains people to ignore the
warning; reporting it as nothing is how the silence arrives unannounced. So
every forecast carries a confidence and the reason for it.

**Estimates are labelled by where they came from.** A number measured on this
machine and a number carried in from a constant are different kinds of claim,
and the difference belongs in the warning rather than in a comment here.
"""
from __future__ import annotations

import time
from agent_friday.paths import friday_home

# How long a pause has to be before it is worth interrupting someone about.
# Below this it reads as ordinary latency, and a warning would be noise.
WORTH_WARNING_S = 3.0

# The basis string for a number we have never measured. Kept as a constant
# because confidence is derived from it: a forecast may not claim CERTAIN
# about a duration it admits is a guess.
ROUGH_DEFAULT_BASIS = "a rough default — this model has never been timed here"

CERTAIN = "certain"       # it is not resident; it will load
LIKELY = "likely"         # a transition we know the shape of
POSSIBLE = "possible"     # depends on something we cannot see

# Measured on the reference instance. Used only when nothing better exists,
# and reported as `basis: "recorded"` when they are.
RECORDED_COLD_LOAD_S = {
    "gemma4:e2b": 21.0, "gemma4:e4b": 27.5,
    "gemma4:12b": 20.5, "gemma4:26b": 53.5,
}
RECORDED_IMAGE_START_S = 93.0      # warm; ~180 s from a cold ComfyUI
RECORDED_IMAGE_RENDER_S = 93.0     # 1024x1024, measured on the reference machine


def _plural(seconds: float) -> str:
    s = int(round(seconds))
    if s < 60:
        return "about %d seconds" % max(1, s)
    if s < 3600:
        m = s / 60.0
        return "about %s minute%s" % (("%.1f" % m).rstrip("0").rstrip("."),
                                      "" if 0.9 < m < 1.1 else "s")
    return "about %.1f hours" % (s / 3600.0)


# ─────────────────────────────────────────────────────────────────────────────
#  What is resident right now
# ─────────────────────────────────────────────────────────────────────────────

def _residency():
    """(resident model ids, arbiter or None). Never raises.

    A forecast has to work when the residency layer is absent — that is the
    case where a pause is MOST likely and least predictable, so failing to
    forecast would be exactly backwards.
    """
    try:
        from agent_friday.services.residency_arbiter import get_arbiter
        arb = get_arbiter()
    except Exception:
        arb = None
    resident = set()
    if arb is not None:
        try:
            resident |= set(arb.ollama.resident())
            resident |= set(getattr(arb.llama, "procs", {}))
        except Exception:
            pass
    else:
        try:
            import json
            import urllib.request
            with urllib.request.urlopen(
                    "http://localhost:11434/api/ps", timeout=3) as r:
                for m in json.loads(r.read().decode()).get("models", []):
                    resident.add(m["name"])
        except Exception:
            pass
    return resident, arb


def _served_recently(model_id: str, within_s: float = 900.0):
    """(bool, seconds_ago) — has this model actually answered a turn lately?

    The residency layer only knows about seats it planned. When the user
    switches the chat seat in the UI, the SETTING changes, the residency plan
    does not, and the chosen model appears in no seat and no resident set.
    A forecaster that only consults the plan then announces "not loaded —
    about 30 seconds" before EVERY message, while that same model is in fact
    answering in normal time.

    A model that served a turn a minute ago is not cold, whatever the plan
    says. The cost ledger is the honest record of what actually ran, so it is
    the check of last resort before claiming someone is about to wait.
    """
    import os
    import sqlite3
    path = str(friday_home() / "costs.db")
    if not model_id or not os.path.exists(path):
        return False, None
    try:
        con = sqlite3.connect("file:%s?mode=ro" % path, uri=True, timeout=1.5)
    except Exception:
        return False, None
    try:
        row = con.execute("SELECT MAX(ts) FROM cost_calls WHERE model = ?",
                          (model_id,)).fetchone()
    except Exception:
        return False, None
    finally:
        try:
            con.close()
        except Exception:
            pass
    if not row or not row[0]:
        return False, None
    ago = time.time() - float(row[0])
    return (ago <= within_s), ago


def _load_estimate(model_id: str, arb) -> tuple[float, str]:
    """(seconds, basis) for loading this model cold."""
    if arb is not None:
        for e in (arb.entries or []):
            if e.get("model_id") != model_id:
                continue
            for m in (e.get("measured") or []):
                if m.get("cold_load_s"):
                    return float(m["cold_load_s"]), "measured on this machine"
            if e.get("est_load_s"):
                return float(e["est_load_s"]), "estimated from artifact size"
    if model_id in RECORDED_COLD_LOAD_S:
        return RECORDED_COLD_LOAD_S[model_id], "recorded from an earlier run"
    # Before falling back to a flat guess, ask the daemon how big the thing
    # actually is. A 6.6 GB model and a 1.8 GB model do not take the same time
    # to wake, and treating them the same is what made the local timeout too
    # thin for the larger seats — the turn died mid-load and the cloud answered.
    try:
        import json as _json
        import urllib.request as _u
        with _u.urlopen("http://localhost:11434/api/tags", timeout=3) as r:
            for m in (_json.loads(r.read().decode()) or {}).get("models", []):
                if m.get("name") == model_id and m.get("size"):
                    gb = float(m["size"]) / 1e9
                    return max(8.0, gb * 6.0), "estimated from artifact size (%.1f GB)" % gb
    except Exception:
        pass
    return 30.0, ROUGH_DEFAULT_BASIS


def _options(seconds: float, *, vault: bool = False,
             cloud_ok: bool = True) -> list:
    """The same three-way choice the maintainer approved, with anything unavailable
    left visible and explained rather than dropped."""
    out = [{"id": "now_local", "label": "Wait for it",
            "detail": "Runs here. %s of quiet." % _plural(seconds).capitalize()}]
    if vault or not cloud_ok:
        out.append({"id": "now_cloud", "label": "Use the cloud instead",
                    "unavailable": True,
                    "detail": "This work reads vault-tier material, which "
                              "never leaves this machine."
                    if vault else "No cloud provider is configured."})
    else:
        out.append({"id": "now_cloud", "label": "Use the cloud instead",
                    "detail": "Faster, costs money, and this leaves the "
                              "machine."})
    out.append({"id": "when_away", "label": "Do it while I'm away",
                "detail": "Parked until the machine is idle, then run in one "
                          "batch."})
    return out


def _no_pause(why: str) -> dict:
    return {"will_pause": False, "seconds": 0.0, "confidence": None,
            "why": why, "basis": None, "affects": [], "options": [],
            "checked_at": time.time()}


def _content_heavy_ask(model_id: str | None, *, vault: bool = False,
                       cloud_ok: bool = True) -> dict:
    """The load-time signal said no pause, but the request itself smells like
    depth. Ask anyway.

    `services.workflow_plan.looks_heavy()` was purpose-built for exactly this
    -- its own docstring says "Only ever decides whether to ASK" -- and this
    is its wiring.
    A warm seat and a heavy job are independent
    facts; the load-time forecast above only ever sees the first. This is the
    second signal, OR'd in rather than replacing the first, so neither a
    slow-loading trivial request nor a fast-loading heavy one goes unannounced.

    There is no measured duration for "this looks like a big job" the way
    there is for a cold model load, so `seconds` borrows
    `workflow_plan.ASK_ABOVE_S` -- the same threshold that module already uses
    to decide whether content is worth interrupting someone about.
    """
    from agent_friday.services.workflow_plan import ASK_ABOVE_S
    model = model_id or "the current seat"
    return {
        "will_pause": True, "seconds": ASK_ABOVE_S, "confidence": POSSIBLE,
        "basis": "the wording looks like a deep job (refactor/audit/analyze/"
                 "across-everything, etc.), not a measured duration",
        "why": ("%s is already warm, so this will not wait on a cold load -- "
                "but the message itself reads like a big job (something like "
                "refactor/migrate/audit/analyze/across-every-file), which can "
                "run long regardless of load time." % model),
        "affects": [model_id] if model_id else [],
        "options": _options(ASK_ABOVE_S, vault=vault, cloud_ok=cloud_ok),
        "checked_at": time.time(),
    }


# ─────────────────────────────────────────────────────────────────────────────
#  The forecasts
# ─────────────────────────────────────────────────────────────────────────────

def _looks_local(model_id: str, arb) -> bool:
    """Is there ANY evidence this id names a model on THIS machine?

    A hosted id has nothing to load. `openrouter/auto` matched no residency
    entry, no recorded load and no Ollama tag, so it fell through to the flat
    30-second guess and put "openrouter/auto is not loaded, so the first reply
    has to wait for it - about 30 seconds before any text appears" in front of
    a cloud call that answers in one, whenever a hosted router is seated as
    the everyday model.

    The rule this restores is the module's own: a warning with no evidence
    under it is noise, and noise is how the warning gets clicked through on
    the day it finally matters. No evidence of a local model, no load warning.
    """
    # Ask the authority the rest of the codebase asks. "Not installed" and
    # "not local" are different claims, and an uninstalled LOCAL model is the
    # very case this module exists for -- it warns so the first turn is not a
    # mystery. Only a hosted id has nothing to load at all.
    try:
        from agent_friday.routing.model_router import provider_family
        if provider_family(model_id) == "local":
            return True
    except Exception:
        pass
    # An id the family inference does not recognise is still local if this
    # machine can actually show us the thing.
    if arb is not None:
        for e in (arb.entries or []):
            if e.get("model_id") == model_id:
                return True
    if model_id in RECORDED_COLD_LOAD_S:
        return True
    try:
        import json as _json
        import urllib.request as _u
        with _u.urlopen("http://localhost:11434/api/tags", timeout=3) as r:
            for m in (_json.loads(r.read().decode()) or {}).get("models", []):
                if m.get("name") == model_id:
                    return True
    except Exception:
        pass
    return False


def before_local_turn(model_id: str, *, vault: bool = False,
                      cloud_ok: bool = True) -> dict:
    """Will an ordinary local turn on this model make Friday wait?

    The common case, and the one that has read as a bug the most often: the
    first message of a session, where the seat is not resident and the reply
    takes ~13 s longer than every message after it for no visible reason.
    """
    resident, arb = _residency()
    if model_id in resident:
        # Resident is not a guarantee. Ollama evicts on its own criteria and
        # does not announce it, so a seat it holds is "probably here" — which
        # is the honest word for it.
        from agent_friday.services import residency_arbiter as ra
        owned = arb is not None and model_id in getattr(arb.llama, "procs", {})
        if owned:
            return _no_pause("%s is loaded in a process Friday owns, so it "
                             "cannot be taken away." % model_id)
        # A model that is loaded RIGHT NOW gets no warning, daemon-served or
        # not. It was true that Ollama can evict without telling us — and it
        # is true before every message, forever, so warning on it means
        # warning always. A prompt that fires on every turn is not a safety
        # feature; it is noise, and noise is how the warning gets clicked
        # through on the day it finally matters. If the daemon does evict,
        # the NEXT forecast sees a cold model and says so honestly.
        return _no_pause("%s is loaded." % model_id)

    # Not in any resident set — but "the residency layer has never heard of
    # this model" and "this model is cold" are different claims, and treating
    # them as the same one is what produced a warning before every message.
    served, ago = _served_recently(model_id)
    if served:
        return _no_pause(
            "%s answered a message %s ago, so it is warm — whatever the "
            "residency plan says about it." % (model_id, _plural(ago or 0)))

    # Nothing to load if it does not live here. Checked just before the
    # cold-load path, whose last resort is a flat 30s guess that reads as
    # authoritative in front of a hosted model.
    if not _looks_local(model_id, arb):
        return _no_pause("%s is served over the network — there is no model "
                         "to load on this machine." % model_id)

    seconds, basis = _load_estimate(model_id, arb)
    if seconds < WORTH_WARNING_S:
        return _no_pause("%s loads in under %ds." % (model_id,
                                                     int(WORTH_WARNING_S)))
    return {
        # Confidence may not exceed the evidence. Announcing CERTAIN over a
        # number whose own basis reads "a rough default" is the small lie that
        # makes the whole warning easy to dismiss.
        "will_pause": True, "seconds": seconds,
        "confidence": POSSIBLE if basis == ROUGH_DEFAULT_BASIS else CERTAIN,
        "basis": basis,
        "why": "%s is not loaded, so the first reply has to wait for it — %s "
               "before any text appears. Messages after that are normal speed."
               % (model_id, _plural(seconds)),
        "affects": [model_id],
        "options": _options(seconds, vault=vault, cloud_ok=cloud_ok),
        "checked_at": time.time(),
    }


def _label(model_id) -> str:
    """The installed model's own label, or its id."""
    try:
        from agent_friday.services import model_store
        rec = model_store.all_models().get(str(model_id)) or {}
        return rec.get("label") or str(model_id)
    except Exception:
        return str(model_id)


def before_heavy_lease(*, vault: bool = False, cloud_ok: bool = True) -> dict:
    """The heavy seat takes the card. What goes quiet, and for how long."""
    resident, arb = _residency()
    seat = None
    if arb is not None and arb.plan:
        seat = (arb.plan.get("seats") or {}).get("heavy_hitter")
    model_id = (seat or {}).get("model_id") or "the heavy model"
    seconds, basis = _load_estimate(model_id, arb)

    from agent_friday.services import residency_policy as rp
    stays = sorted(rp.RETAINED_THROUGH_LEASE)
    brain = ((arb.plan.get("seats") or {}).get("interactive_brain") or {}) \
        if (arb and arb.plan) else {}
    goes = brain.get("model_id")

    # Named as the owner knows them ("Bonsai 2.5 27B", "FridayWeaver 2.0"), the id only when there is no label.
    why = ("Warming up your deep-thinking model, %s: it takes %s to start, and "
           "it needs the graphics card while it works." % (_label(model_id), _plural(seconds)))
    if goes:
        why += (" Your main model (%s) stands down while it works and has to "
                "reload afterwards." % _label(goes))
    if stays:
        why += (" Friday stays reachable on %s throughout, though answers "
                "will be slower than usual." % ", ".join(stays))
    return {
        "will_pause": True, "seconds": seconds, "confidence": LIKELY,
        "basis": basis, "why": why,
        "affects": [m for m in [goes, model_id] if m],
        "stays_awake": stays,
        "options": _options(seconds, vault=vault, cloud_ok=cloud_ok),
        "checked_at": time.time(),
    }


def before_image(*, cloud_ok: bool = True) -> dict:
    """An image takes the whole card except the sidekick (R5 minus R10)."""
    _resident, arb = _residency()
    running = False
    try:
        running = bool(arb and arb.comfy.running())
    except Exception:
        pass
    seconds = RECORDED_IMAGE_RENDER_S if running else \
        (RECORDED_IMAGE_START_S + RECORDED_IMAGE_RENDER_S)
    from agent_friday.services import residency_policy as rp
    stays = sorted(rp.RETAINED_THROUGH_LEASE)
    return {
        "will_pause": True, "seconds": seconds,
        "confidence": LIKELY if running else POSSIBLE,
        "basis": "measured on this machine" if running else
                 "measured, plus a cold start that varies",
        "why": ("Generating an image takes the graphics card for %s. %s"
                % (_plural(seconds),
                   ("The image engine is already running."
                    if running else
                    "The image engine is not running yet, so this includes "
                    "starting it — that part varies a lot."))),
        "affects": ["the image engine", "every model except the sidekick"],
        "stays_awake": stays,
        "options": _options(seconds, cloud_ok=cloud_ok),
        "checked_at": time.time(),
    }


def before_drain(cls: str = "heavy") -> dict:
    """A batch drain: how long the card is spoken for, and for how many jobs."""
    from agent_friday.services import work_queue as wq
    items = wq.pending(cls)
    if not items:
        return _no_pause("nothing is queued for the %s seat." % cls)
    _resident, arb = _residency()
    seat = None
    if arb is not None and arb.plan:
        seat = (arb.plan.get("seats") or {}).get(
            {"heavy": "heavy_hitter", "image": "image"}.get(cls, "sidekick"))
    model_id = (seat or {}).get("model_id") or cls
    load_s, basis = _load_estimate(model_id, arb)
    work_s = sum(i.get("est_s_local") or 0 for i in items)
    total = load_s + work_s
    return {
        "will_pause": True, "seconds": total, "confidence": LIKELY,
        "basis": basis,
        "why": ("Running the %d queued %s job%s takes the card for %s. The "
                "model loads once for the whole batch instead of once per "
                "job, which is why they were queued together."
                % (len(items), cls, "" if len(items) == 1 else "s",
                   _plural(total))),
        "affects": [model_id],
        "items": len(items),
        "options": _options(total),
        "checked_at": time.time(),
    }


def before_chain(plan: dict, *, cloud_ok: bool = True) -> dict:
    """headroom.md §8.1's five lines, as data: what / where / what stands
    down / how long / what the machine will feel like. Phase 4 owns
    RENDERING this; this function only builds it, from a
    `residency_policy.plan_chain` ChainPlan.

    A chain that never takes a lease (every stage `resident`/`cpu`/`cloud`)
    does not pause anything — `_no_pause`, same as `before_local_turn`'s own
    "already loaded" case: warning before every ordinary chain would be the
    same noise this module's own docstring already refuses to produce for a
    seat that is simply loaded and answering.
    """
    stages = plan.get("stages") or []
    leased = [s for s in stages if s.get("where") == "leased"]
    if not leased:
        return _no_pause(
            "nothing in this chain takes an exclusive lease -- every stage "
            "runs resident, on CPU, or in the cloud.")

    evicted_ids = sorted({m for t in (plan.get("transitions") or [])
                         for m in (t.get("evict") or [])})
    retained = list(plan.get("retained") or [])
    seconds = plan.get("total_est_s")

    # 1. What.
    label = {"image": "Make an image", "video": "Make a video"}
    what = "; ".join(
        "%s (%s, on this machine)" % (label.get(s["role"], s["role"]),
                                      s.get("model_id"))
        for s in leased) or "Run this chain locally"

    # 2. Where.
    where = [{"role": s.get("role"), "model_id": s.get("model_id"),
             "where": s.get("where")} for s in stages]

    # 3. What stands down.
    if evicted_ids and retained:
        stands_down = ("%s steps aside for it. Friday keeps answering on %s."
                       % (", ".join(evicted_ids), ", ".join(retained)))
    elif evicted_ids:
        stands_down = "%s steps aside for it." % ", ".join(evicted_ids)
    else:
        stands_down = ("Nothing steps aside — this chain has room beside "
                       "what is already running.")

    # 4. How long.
    confidence = CERTAIN if seconds is not None else POSSIBLE
    basis = "measured" if seconds is not None else ROUGH_DEFAULT_BASIS
    how_long = (_plural(seconds) if seconds is not None else
               "not fully measured on this machine yet")

    # 5. What the machine will feel like — the contract verdict in a
    # sentence, per §8.1's own wording ("Your screen and browser keep their
    # memory. 1.0 GB of headroom stays free.").
    contract_ok = plan.get("contract_ok")
    if contract_ok is False:
        feel = ("This does not fit under the current reserve — one or more "
                "stages moved to the cloud instead of overloading the "
                "card.")
    elif contract_ok is None:
        feel = ("Part of this has not been measured on this machine yet, "
                "so how it will feel is not fully known.")
    else:
        feel = "Your screen and browser keep their memory throughout."

    why = "%s. %s %s" % (what, stands_down, feel)
    return {
        "will_pause": True, "seconds": seconds, "confidence": confidence,
        "basis": basis, "why": why,
        "what": what, "where": where, "stands_down": stands_down,
        "how_long": how_long, "feel": feel,
        "affects": evicted_ids, "stays_awake": retained,
        "options": _options(seconds or 0, cloud_ok=cloud_ok),
        "checked_at": time.time(),
    }


def forecast(kind: str, **kw) -> dict:
    """One entry point, so callers do not each pick their own vocabulary.

    `text` (optional, `local_turn` only) is the actual message about to be
    sent. It is an ADDITIONAL trigger, OR'd against the kind's own load-time
    signal rather than replacing it: if the load-time estimate did not already
    justify asking, but the text itself looks heavy per
    `services.workflow_plan.looks_heavy()`, ask anyway. looks_heavy was
    written for exactly this, and this is its only wiring.
    """
    text = kw.pop("text", None)
    fn = {"local_turn": before_local_turn, "heavy_lease": before_heavy_lease,
          "image": before_image, "drain": before_drain,
          "chain": before_chain}.get(kind)
    if fn is None:
        return _no_pause("unknown forecast kind %r" % kind)
    result = fn(**kw)
    if kind == "local_turn" and not result.get("will_pause") and text:
        from agent_friday.services.workflow_plan import looks_heavy
        if looks_heavy(text):
            return _content_heavy_ask(kw.get("model_id"),
                                      vault=bool(kw.get("vault")),
                                      cloud_ok=bool(kw.get("cloud_ok", True)))
    return result
