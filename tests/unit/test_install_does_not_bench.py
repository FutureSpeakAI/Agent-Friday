"""A finished download does not take the card by itself.

Live 12-07 04:17: a Qwen 4 download finished in the middle of the night and the
install hook benched it at once: the arbiter parked the brain, loaded 11 GB, and the
restore left the sidekick down. A measurement now happens only when someone asks for
one. Synthetic model ids and job records only.
"""
from __future__ import annotations

import json

import pytest

from agent_friday.services import model_bench


@pytest.fixture
def no_gpu(monkeypatch, tmp_path):
    """Any attempt to measure or take a lease fails the test loudly."""
    calls = []
    monkeypatch.setattr(model_bench, "bench", lambda *a, **k: calls.append(("bench", a)) or {})
    from agent_friday.services import residency_arbiter

    class _Trap:
        def heavy_job(self, *a, **k):
            calls.append(("heavy_job", a))
            return {"ok": False}

        def grant(self, *a, **k):
            calls.append(("grant", a))
            return {"ok": False}
    monkeypatch.setattr(residency_arbiter, "get_arbiter", lambda: _Trap())
    monkeypatch.setattr(model_bench, "receipts_dir", lambda: tmp_path / "bench")
    noted = []
    from agent_friday import core
    monkeypatch.setattr(core, "process_register", lambda pid, **k: noted.append(("register", pid, k.get("label"))))
    monkeypatch.setattr(core, "process_update", lambda pid, **k: noted.append(("update", pid, k.get("label"))))
    return calls, noted, tmp_path / "bench"


JOB = {"id": "dl-fixture1", "model_id": "fixture-new:7b", "label": "Fixture New 7B"}


def test_a_finished_download_neither_measures_nor_takes_a_lease(no_gpu):
    calls, noted, _ = no_gpu
    model_bench.after_install(dict(JOB))
    assert calls == [], "the install hook must not touch the card"
    assert noted and all("not measured yet" in (label or "") for _, _, label in noted)
    assert any("Measure" in (label or "") for _, _, label in noted), "the note says how to measure"


def test_an_earlier_measurement_of_the_same_model_is_kept(no_gpu):
    _, _, receipts = no_gpu
    receipts.mkdir(parents=True)
    old = {"model_id": JOB["model_id"], "status": "measured", "result": {"decode_tok_s": 12.5}}
    path = model_bench.receipt_path(JOB["model_id"])
    path.write_text(json.dumps(old), encoding="utf-8")
    model_bench.after_install(dict(JOB))
    assert json.loads(path.read_text(encoding="utf-8")) == old

