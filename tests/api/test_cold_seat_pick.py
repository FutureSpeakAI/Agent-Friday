"""A cold seat on disk can be picked; when it cannot run, the refusal says memory, not "not installed".

Stephen 12-09 (via Dispatch): Qwen 4 35B A3B is on disk with its runtime, and the desktop picker answered
"qwen4:35b-a3b is not installed on this machine". Cause: `_check_seat_installed` asked only
`local_seats.installed()`, which lists RUNNING servers, and a cold seat has none until the Arbiter leases it.

Pinned here:
  1. a cold store seat (weights + engine on disk, no server) is accepted, on the everyday AND deep seats;
  2. when its MEASURED footprint does not fit, the pick is refused with `seat_does_not_fit` and a memory
     sentence (how much it needs, how much is free, what to close), never "not installed";
  3. a seat that is serving now is never memory-judged (it already fits);
  4. weights without their engine are not installed;
  5. an installed record still carrying flags the shortlist superseded is read with the measured ones,
     and a record somebody changed is left alone.
"""
from __future__ import annotations

import pytest

import agent_friday.routes.core_routes as core_routes
from agent_friday.core import DEFAULT_SETTINGS
from agent_friday.services import model_store, seat_fit

QID = "qwen4:35b-a3b"
FW2 = "gemma4:e2b-fridayweaver-2.0"


class _Saved:
    def __init__(self):
        self.calls = 0

    def __call__(self, *a, **k):
        self.calls += 1
        return dict(DEFAULT_SETTINGS)


@pytest.fixture
def cold_qwen4(monkeypatch, tmp_path):
    eng = tmp_path / "llama-server.exe"
    eng.write_bytes(b"MZ")
    rec = {"path": str(tmp_path / "q.gguf"), "engine": str(eng), "label": QID}
    from agent_friday.services import local_seats
    monkeypatch.setattr(local_seats, "installed", lambda force=False: [(FW2, 4.6)])
    monkeypatch.setattr(model_store, "available", lambda: {QID: rec})
    monkeypatch.setattr(core_routes, "_save_settings", saved := _Saved())
    return saved


def _free(monkeypatch, free_mib, gives_back_mib=3100, card_mib=11800):
    monkeypatch.setattr(seat_fit, "_host_free_mib", lambda: free_mib)
    monkeypatch.setattr(seat_fit, "_main_seat_gives_back_mib", lambda: gives_back_mib)
    monkeypatch.setattr(seat_fit, "_card_usable_mib", lambda: (card_mib, "NVIDIA GeForce RTX 4070"))


def _pick(client, seat, model):
    return client.post("/api/settings", json={"settings": {"capability_routing": {
        seat: {"model": model, "provider": "llama-cpp-local"}}}})


# ── 1. on disk + fits -> accepted ─────────────────────────────────────────────

@pytest.mark.parametrize("seat", ["reasoning", "heavy_hitter"])
def test_a_cold_seat_on_disk_that_fits_is_accepted(client, monkeypatch, cold_qwen4, seat):
    _free(monkeypatch, free_mib=14000)                 # + 3.1 GB back >= 12.7 + 1.5 GB
    r = _pick(client, seat, QID)
    assert r.status_code == 200, r.get_json()
    assert cold_qwen4.calls == 1


# ── 2. on disk + does not fit -> memory, not "not installed" ─────────────────

def test_a_cold_seat_that_does_not_fit_says_memory_with_numbers(client, monkeypatch, cold_qwen4):
    _free(monkeypatch, free_mib=8700)                  # today's 11:40 reading
    r = _pick(client, "heavy_hitter", QID)
    assert r.status_code == 400
    b = r.get_json()
    assert b["error"] == "seat_does_not_fit" and b["resource"] == "ram"
    assert "not installed" not in b["detail"]
    assert "Qwen 4 35B A3B is installed, but it doesn't fit in memory right now" in b["detail"]
    assert "14.2 GB" in b["detail"] and "11.5 GB" in b["detail"]   # needs / free (8.5 + 3.0 back)
    assert "Nothing was changed" in b["detail"]
    assert b["need_mib"] > b["have_mib"]
    assert cold_qwen4.calls == 0


def test_a_card_too_small_is_said_as_graphics_memory(client, monkeypatch, cold_qwen4):
    _free(monkeypatch, free_mib=30000, card_mib=7500)  # an 8 GB card
    b = _pick(client, "heavy_hitter", QID).get_json()
    assert b["error"] == "seat_does_not_fit" and b["resource"] == "vram"
    assert "graphics memory" in b["detail"] and "not installed" not in b["detail"]


def test_an_unmeasured_cold_seat_is_not_refused_on_a_guess(monkeypatch):
    monkeypatch.setattr(seat_fit, "measured", lambda mid: None)
    _free(monkeypatch, free_mib=100)
    assert seat_fit.shortfall(QID) is None


# ── 3. serving now -> never memory-judged ─────────────────────────────────────

def test_a_seat_that_is_serving_now_is_not_memory_judged(client, monkeypatch, cold_qwen4):
    from agent_friday.services import local_seats
    monkeypatch.setattr(local_seats, "installed", lambda force=False: [(FW2, 4.6), (QID, 20.0)])
    _free(monkeypatch, free_mib=500)                   # it holds the memory itself
    assert _pick(client, "heavy_hitter", QID).status_code == 200


# ── 4. weights without the engine are not installed ──────────────────────────

def test_weights_without_their_engine_are_not_a_cold_seat(monkeypatch, tmp_path):
    rec = {"path": str(tmp_path / "q.gguf"), "engine": str(tmp_path / "missing" / "llama-server.exe")}
    monkeypatch.setattr(model_store, "available", lambda: {QID: rec, FW2: {"path": "x", "engine": None}})
    assert set(seat_fit.cold_seats()) == {FW2}         # stock runtime (engine None) still counts


# ── 5. superseded flags are read as the measured ones ────────────────────────

def test_an_untouched_record_reads_the_measured_flags_and_a_tuned_one_is_left_alone():
    from agent_friday.services import model_shortlist as sl
    row = sl.get(QID)
    old = row["serve_superseded"][0]
    stale = {"path": "q", "serve_args": list(old["serve_args"]), "serve_num_ctx": old["serve_num_ctx"]}
    tuned = dict(stale, serve_args=list(old["serve_args"]) + ["-t", "6"])
    got = model_store._refresh_superseded_serve({QID: stale})[QID]
    assert got["serve_args"] == row["serve"]["serve_args"]
    assert got["serve_num_ctx"] == row["serve"]["serve_num_ctx"] == 131072
    assert got["serve_refreshed_from"] == "shortlist"
    assert model_store._refresh_superseded_serve({QID: tuned})[QID] is tuned
    assert stale["serve_num_ctx"] == 65536             # the stored record is never mutated
