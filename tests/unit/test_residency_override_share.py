"""The owner's seat choices must not come out inverted by a stale share.

Live 12-06 (b176, after the "gpu:0+cpu" crash was fixed): Settings bound the
brain to FridayWeaver 2.0 and deep thinking to Bonsai 2.5, yet the plan pinned
Bonsai 2.5 (loaded at boot, 8.3 GB) and LEASED FridayWeaver, so it was never
started and every quick-chat turn fell to "Ollama is not running".

`_apply_overrides` walks the overrides in name order and lets a role share the
placement of any seat that already holds the same model. Those placements are
the BASE plan's: there the brain was Bonsai 2.5 (pinned) and sidekick_heavy was
FridayWeaver (leased). So heavy_hitter -> Bonsai copied the brain's pinned seat,
and the brain -> FridayWeaver then copied sidekick_heavy's leased one.
Synthetic entries and seats only.
"""
from __future__ import annotations

from agent_friday.services import residency_policy as rp


def _entry(model_id, gb):
    return {"model_id": model_id, "backend": "llama-server", "can_generate": True,
            "is_embedding": False, "modalities": ["completion", "tools"],
            "context_window": 32768, "measured": [],
            "artifact_bytes": int(gb * 1e9), "params_total_b": gb}


def _seat(role, model_id, status, device="gpu:0", vram=0):
    return {"role": role, "model_id": model_id, "device": device,
            "vram_mib": vram, "status": status, "num_ctx": 32768}


def _base_like_live():
    """The base plan's seats as live printed them before the overrides."""
    return {
        "interactive_brain": _seat("interactive_brain", "fixture-big", "pinned", vram=8293),
        "heavy_hitter": _seat("heavy_hitter", "fixture-huge", "leased", device="gpu:0+cpu", vram=8997),
        "sidekick_heavy": _seat("sidekick_heavy", "fixture-quick", "leased"),
    }


def _apply(seats, overrides):
    entries = [_entry("fixture-big", 8.0), _entry("fixture-quick", 4.6),
               _entry("fixture-huge", 20.0)]
    rp._apply_overrides(seats, [], overrides, entries, {0: 9721}, None, 0)
    return seats


OWNER = {"interactive_brain": "fixture-quick", "heavy_hitter": "fixture-big",
         "memory_manager": "fixture-big"}


def test_the_brain_the_owner_chose_is_pinned_not_borrowed_from_a_leased_seat():
    seats = _apply(_base_like_live(), dict(OWNER))
    brain = seats["interactive_brain"]
    assert brain["model_id"] == "fixture-quick"
    assert brain["status"] == "pinned", "the brain is resident; a leased seat holding the same model must not make it cold"


def test_deep_thinking_does_not_inherit_the_brain_seat_it_is_about_to_lose():
    seats = _apply(_base_like_live(), dict(OWNER))
    heavy = seats["heavy_hitter"]
    assert heavy["model_id"] == "fixture-big"
    assert heavy["status"] == "leased", "the brain's base model is replaced by the owner, so its pinned seat is not there to share"
    assert heavy.get("shares_model_with") != "interactive_brain"


def test_a_second_role_still_shares_a_placement_that_stays():
    seats = _apply(_base_like_live(), dict(OWNER))
    mm = seats["memory_manager"]
    assert mm["model_id"] == "fixture-big"
    assert mm.get("shares_model_with") == "heavy_hitter"
    assert mm["vram_mib"] == 0, "one model, one process: counted once"


def test_sharing_a_seat_the_owner_did_not_touch_is_unchanged():
    seats = _apply(_base_like_live(), {"memory_manager": "fixture-big"})
    assert seats["memory_manager"].get("shares_model_with") == "interactive_brain"
    assert seats["memory_manager"]["status"] == "pinned"
