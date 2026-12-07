"""A chat turn on the deep-thinking model leases it for the turn.

Settings may bind deep thinking (the plan's `heavy_hitter`) to a model that the
plan LEASES rather than pins, such as Bonsai 2.5 27B beside FridayWeaver 2.0 on a
12 GB card. Such a model has no running server until something takes the
arbiter's `heavy_turn` lease, which parks the pinned seats, loads it, and on
release puts the parked seats back. The delegated work queue already did this;
a chat turn did not, so a conversation bound to the deep-thinking model asked
for a server that did not exist and fell through to "Ollama is not running".

`take_if_needed` returns None whenever there is nothing to do: the model is not
the plan's leased deep-thinking seat, something already serves it, or there is
no arbiter (tests, the CLI). It raises `HeavyTurnUnavailable` with the
arbiter's own sentence when the lease is refused, so the turn says why instead
of failing somewhere further down.
"""
from __future__ import annotations

import logging

_log = logging.getLogger("friday.heavy_turn")

KIND = "heavy_turn"


class HeavyTurnUnavailable(RuntimeError):
    """The deep-thinking model could not be brought up for this turn."""


def _arbiter():
    try:
        from agent_friday.services.residency_arbiter import get_arbiter
        return get_arbiter()
    except Exception:
        return None


def _seats(arb) -> dict:
    return ((getattr(arb, "plan", None) or {}).get("seats") or {}) if arb else {}


def leased_heavy_model(arb=None) -> str | None:
    """The plan's deep-thinking model when the plan leases it, else None."""
    arb = arb if arb is not None else _arbiter()
    seat = _seats(arb).get("heavy_hitter") or {}
    if seat.get("status") == "leased" and seat.get("model_id"):
        return str(seat["model_id"])
    return None


def cpu_only_models(arb=None) -> set:
    """Models the plan runs on the processor only: they take no card space,
    so they never contend with a model that needs the card."""
    arb = arb if arb is not None else _arbiter()
    return {str(s.get("model_id")) for s in _seats(arb).values()
            if isinstance(s, dict) and s.get("model_id")
            and str(s.get("device") or "") == "cpu"}


def _served(model: str) -> bool:
    try:
        from agent_friday.services.residency_arbiter import owned_provider
        return owned_provider(model) is not None
    except Exception:
        return False


def take_if_needed(model: str | None, *, ttl_s: int = 900, wait_s: float | None = None):
    """Lease the deep-thinking model for one turn when it is not running.

    Returns the arbiter to hand back to `give_back`, or None when no lease
    was taken."""
    if not model:
        return None
    arb = _arbiter()
    if arb is None or leased_heavy_model(arb) != model or _served(model):
        return None
    out = arb.grant(KIND, role="heavy_hitter", ttl_s=ttl_s, wait_s=wait_s) or {}
    if not out.get("ok"):
        why = out.get("error") or "the arbiter refused the lease"
        _log.warning("deep thinking on %s could not start: %s", model, why)
        raise HeavyTurnUnavailable(
            "Deep thinking on %s could not start: %s" % (model, why))
    _log.info("deep thinking: leased %s for this turn (parked: %s)", model,
              ", ".join(str(r) for r in ((arb.lease or {}).get("displaced") or [])) or "nothing")
    return arb


def give_back(arb) -> None:
    """End the turn's lease; the arbiter restores the seats it parked."""
    if arb is None:
        return
    try:
        out = arb.release(KIND) or {}
        if not out.get("ok"):
            _log.warning("deep thinking: releasing the lease: %s", out.get("error"))
    except Exception as e:  # noqa: BLE001 - a failed release must not lose the reply
        _log.warning("deep thinking: releasing the lease raised %s", e)
