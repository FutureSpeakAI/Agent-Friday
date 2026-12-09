"""Qwen 4 35B A3B becomes a model Friday can choose, seated COLD like Bonsai (Stephen 12-04 23:05).

Verified before any of this was written (LEDGER 12-04 23:40): the repo is unsloth/Qwen4-35B-A3B-GGUF, and every
quant there is TWO files. The second (-00002-of-00002) is the 11.52 GB per-layer n-gram table ("engram"), the
same bytes for every quant from UD-IQ1_S to UD-Q4_K_XL; llama.cpp is given the first file and finds the second
beside it. Qwen4 loads only on llama.cpp builds with ggml-org/llama.cpp#33626 (merged 12-03), so the seat
pins its own runtime (b13004, which also has --lazy-mode and --ple).

What the seat promises:
  * a shortlist row, deep thinking only (cold: warms on demand, FW2 steps aside per D2), never a first-run pick;
  * the download fetches BOTH files, each against the publisher's sha256, and the disk check counts both;
  * the serve flags are the ones b13004 really has; the table stays off the card (-ot ...=CPU) and is read
    from disk on demand (--lazy-mode on); text turns load no vision tower;
  * its memory shows the 12-09 measurement (card + host peak with the served flags);
  * "switch to Qwen 4" finds it, and deep thinking names it when FW2 stands down.

Synthetic files and hashes for anything that runs; the shipped row's pins are checked for shape only.
"""
from __future__ import annotations

import hashlib
import json
import re

import pytest

from agent_friday.services import model_shortlist as sl

QID = "qwen4:35b-a3b"
HEX64 = re.compile(r"^[0-9a-f]{64}$")


def _row():
    m = sl.get(QID)
    assert m is not None, "Qwen 4 35B A3B is not on the shortlist"
    return m


# ── the shortlist row ──────────────────────────────────────────────────────────────────────────────────────

def test_the_row_is_qwen4_from_unsloth_pinned_to_a_commit():
    m = _row()
    assert m["label"] == "Qwen 4 35B A3B"
    assert m["repo"] == "unsloth/Qwen4-35B-A3B-GGUF"
    assert re.fullmatch(r"[0-9a-f]{40}", m["revision"])
    assert m["licence"] == "Apache-2.0" and m["telemetry"] == "none"


def test_it_is_a_cold_deep_thinking_seat_and_never_a_first_run_pick():
    m = _row()
    assert m["roles"] == ["deep_reasoner"]
    assert not m.get("friday_standard")


def test_the_default_is_ud_iq4_xs_with_its_table_and_iq3_xxs_is_the_smaller_choice():
    m = _row()
    f = sl.file_entry(QID)
    assert f["packing"] == "UD-IQ4_XS" and f["file"].endswith("-00001-of-00002.gguf")
    assert [p["file"].rsplit("/", 1)[-1] for p in f["parts"]] == ["Qwen4-35B-A3B-UD-IQ4_XS-00002-of-00002.gguf"]
    small = sl.file_entry(QID, "UD-IQ3_XXS")
    assert small and small["parts"] and small["bytes"] < f["bytes"]
    for x in [f, small] + f["parts"] + small["parts"]:
        assert HEX64.match(x["sha256"]) and int(x["bytes"]) > 10 ** 9, x["file"]
    assert {p["sha256"] for p in f["parts"]} == {p["sha256"] for p in small["parts"]}   # one table, both quants
    assert len(m["files"]) == 2


def test_the_seat_pins_a_runtime_that_can_load_qwen4():
    m = _row()
    rt = sl.runtime_spec(m["runtime"])
    assert rt["repo"] == "ggml-org/llama.cpp"
    assert int(rt["minimum_build"]) >= 13004 and rt["pinned_tag"] == "b13004"
    pins = rt["pinned_sha256"]
    for asset in ("llama-b13004-bin-win-cuda-12.4-x64.zip", "cudart-llama-bin-win-cuda-12.4-x64.zip"):
        assert HEX64.match(pins[asset]), asset


def test_the_serve_flags_are_ones_b13004_has_and_keep_the_table_off_the_card():
    args = _row()["serve"]["serve_args"]
    pairs = {(a, b) for a, b in zip(args, args[1:])}
    assert ("-ot", "per_layer_token_embd=CPU") in pairs
    assert ("--lazy-mode", "on") in pairs
    assert ("-fa", "on") in pairs
    assert ("--cache-type-k", "q4_0") in pairs and ("--cache-type-v", "q4_0") in pairs
    assert "--n-cpu-moe" in args and "--cache-ram" in args
    for made_up in ("--load-mode", "--mmproj", "--ple"):
        assert made_up not in args, made_up     # mmap is the default; text needs no vision tower; own table


def test_its_memory_is_the_12_09_measurement():
    mem = _row()["memory"]
    assert mem["gpu_mib_measured"] == 10011 and mem["host_mib_measured"] == 12964
    assert mem["measured_at"] == "2026-12-09"


def test_the_measured_serve_flags_are_the_128k_long_context_set():
    serve = _row()["serve"]
    args = serve["serve_args"]
    pairs = {(a, b) for a, b in zip(args, args[1:])}
    assert serve["serve_num_ctx"] == 131072          # the class ceiling; a declaration can only lower it
    assert ("--n-cpu-moe", "30") in pairs
    assert ("-ub", "4096") in pairs and ("-b", "4096") in pairs   # 3x prefill: the long-prompt speed
    assert "--spec-type" not in args                 # MTP cost 30% prefill at 128K for 1-2 tok/s
    olds = _row()["serve_superseded"]
    assert ("--n-cpu-moe", "26") in set(zip(olds[0]["serve_args"], olds[0]["serve_args"][1:]))
    assert olds[1]["serve_num_ctx"] == 32768 and "draft-mtp" in olds[1]["serve_args"]


def test_the_seat_fits_the_card_the_picker_allows():
    # 12,282 MiB card minus the 1,257 MiB display reserve on this machine = 11,025 MiB usable.
    assert _row()["memory"]["gpu_mib_measured"] <= 12282 - 1257 - 512


# ── the catalogue says so ──────────────────────────────────────────────────────────────────────────────────

def test_the_models_screen_row_shows_the_measurement_and_counts_both_files_on_disk():
    from agent_friday.services import model_catalog_rows as rows
    from tests import residency_fixtures as fx
    r = rows.model_row(_row(), fx.P1, installed=False)
    assert r["memory_label"] == "measured: 9.8 GB graphics · 12.7 GB memory"
    f = next(x for x in r["files"] if x["default"])
    assert f["disk_gib"] > f["gib"] + 10          # the 11.5 GB table is on disk too


def test_a_measured_row_shows_its_figures():
    from agent_friday.services import model_catalog_rows as rows
    from tests import residency_fixtures as fx
    m = dict(_row(), memory={"gpu_mib_measured": 10240, "host_mib_measured": 6144})
    assert rows.model_row(m, fx.P1, installed=False)["memory_label"] == "measured: 10.0 GB graphics · 6.0 GB memory"


# ── the download fetches both files ────────────────────────────────────────────────────────────────────────

@pytest.fixture
def two_part(tmp_path, monkeypatch):
    """A synthetic two-file model on the shortlist, and a downloader that 'fetches' from bytes in memory."""
    from agent_friday.services import model_download as md
    from agent_friday.services import model_store
    one, two = b"backbone " * 50, b"table " * 40
    entry = {"id": "fixture:split", "label": "Split Fixture", "repo": "fixture/split", "roles": ["deep_reasoner"],
             "files": [{"file": "Q/split-00001-of-00002.gguf", "packing": "Q", "default": True,
                        "bytes": len(one), "sha256": hashlib.sha256(one).hexdigest(),
                        "parts": [{"file": "Q/split-00002-of-00002.gguf", "bytes": len(two),
                                   "sha256": hashlib.sha256(two).hexdigest()}]}]}
    real_get = sl.get
    monkeypatch.setattr(sl, "get", lambda mid: dict(entry) if mid == "fixture:split" else real_get(mid))
    monkeypatch.setattr(model_store, "store_dir", lambda: tmp_path)
    monkeypatch.setattr(model_store, "held_installed", lambda: {})
    monkeypatch.setattr(md, "_disk_refusal", lambda profile, total: None)
    monkeypatch.setattr(md, "_save_state", lambda: None)
    blobs = {"split-00001-of-00002.gguf": one, "split-00002-of-00002.gguf": two}

    def fake_fetch(url, dest, **kw):
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(blobs[url.rsplit("/", 1)[-1]])
        return {"status": "ok", "checked": True}

    monkeypatch.setattr(md, "fetch_file", fake_fetch)
    registered = {}
    monkeypatch.setattr(model_store, "register",
                        lambda mid, path, **kw: registered.setdefault(mid, {"path": str(path), **kw}))
    return {"md": md, "root": tmp_path, "entry": entry, "registered": registered, "sizes": (len(one), len(two))}


def test_the_job_queues_every_part_and_counts_it(two_part):
    job = two_part["md"].start_model("fixture:split", start_thread=False, with_runtime=False)
    roles = [i["role"] for i in job["items"]]
    assert roles == ["weights", "part"], job.get("error")
    assert job["bytes_total"] == sum(two_part["sizes"])


def test_a_part_without_a_checksum_is_refused(two_part):
    del two_part["entry"]["files"][0]["parts"][0]["sha256"]
    out = two_part["md"].start_model("fixture:split", start_thread=False, with_runtime=False)
    assert out["status"] == "refused" and "split-00002-of-00002" in out["error"]


def test_the_disk_check_counts_the_parts(two_part, monkeypatch):
    seen = []
    monkeypatch.setattr(two_part["md"], "_disk_refusal", lambda profile, total: seen.append(total) or None)
    two_part["md"].start_model("fixture:split", start_thread=False, with_runtime=False)
    assert seen == [sum(two_part["sizes"])]


def test_both_files_land_side_by_side_and_the_first_is_registered(two_part):
    md = two_part["md"]
    job = md.start_model("fixture:split", start_thread=False, with_runtime=False)
    out = md.run_job(job["id"])
    assert out["status"] == "installed", out.get("error")
    d = two_part["root"] / "Q"
    assert (d / "split-00001-of-00002.gguf").exists() and (d / "split-00002-of-00002.gguf").exists()
    rec = two_part["registered"]["fixture:split"]
    assert rec["path"].endswith("split-00001-of-00002.gguf")
    assert [p.rsplit("/", 1)[-1].rsplit("\\", 1)[-1] for p in rec["origin"]["parts"]] == ["split-00002-of-00002.gguf"]


# ── by name, and when it warms ─────────────────────────────────────────────────────────────────────────────

def _ids():
    return [("gemma4:e2b-fridayweaver-2.0", "FridayWeaver 2.0", True, "arbiter-local"),
            ("bonsai2:27b", "Bonsai 2.5 27B", True, "arbiter-local"),
            (QID, "Qwen 4 35B A3B (UD-IQ4_XS)", True, "arbiter-local"),
            ("claude-sonnet-5", "Claude Sonnet 5", False, "anthropic")]


@pytest.mark.parametrize("words", ["Qwen 4", "qwen4", "Qwen", "Qwen 4 35B", "Qwen 4 35B A3B"])
def test_switch_finds_qwen4_by_the_names_the_owner_says(words):
    from agent_friday.services import agent
    hit = agent._switch_pick(words, _ids())
    assert hit is not None and hit[0] == QID


def test_deep_thinking_names_qwen4_and_fw2_stands_down(monkeypatch):
    from agent_friday.services import model_store
    from agent_friday.services import pause_forecast as pf

    class Arb:
        plan = {"seats": {"heavy_hitter": {"model_id": QID},
                          "interactive_brain": {"model_id": "gemma4:e2b-fridayweaver-2.0"}}}
        entries = []

    monkeypatch.setattr(pf, "_residency", lambda: ({}, Arb()))
    monkeypatch.setattr(pf, "_load_estimate", lambda mid, arb: (40.0, "estimate"))
    monkeypatch.setattr(model_store, "all_models", lambda: {
        QID: {"label": "Qwen 4 35B A3B (UD-IQ4_XS)"},
        "gemma4:e2b-fridayweaver-2.0": {"label": "FridayWeaver 2.0"}})
    why = pf.before_heavy_lease()["why"]
    assert "Warming up your deep-thinking model, Qwen 4 35B A3B" in why
    assert "Your main model (FridayWeaver 2.0) stands down" in why


def test_the_shipped_row_downloads_nothing_from_outside_its_repo_and_release():
    blob = json.dumps(_row())
    urls = re.findall(r"https?://[^\s\"]+", blob)
    assert all(u.startswith("https://huggingface.co/unsloth/Qwen4-35B-A3B-GGUF") or
               u.startswith("https://huggingface.co/Qwen/") for u in urls), urls


def test_removing_a_split_model_deletes_every_part(tmp_path, monkeypatch):
    from agent_friday.services import model_store
    one, two = tmp_path / "Q" / "a-00001-of-00002.gguf", tmp_path / "Q" / "a-00002-of-00002.gguf"
    one.parent.mkdir()
    one.write_bytes(b"1"), two.write_bytes(b"2")
    data = {"models": {"fixture:split": {"path": str(one), "origin": {"parts": [str(two)]}}}}
    monkeypatch.setattr(model_store, "_load", lambda: data)
    monkeypatch.setattr(model_store, "_save", lambda d: None)
    out = model_store.forget("fixture:split", delete_file=True)
    assert not one.exists() and not two.exists() and len(out["deleted"]) == 2


def test_the_models_screen_shows_the_memory_label_and_the_size_on_disk():
    from pathlib import Path
    html = (Path(__file__).resolve().parents[2] / "index.html").read_text(encoding="utf-8")
    assert "m.memory_label && E('span'" in html
    assert "f.disk_gib > f.gib" in html


# ── "what's the biggest I can run" is about the model that talks with you ───────────────────────────────────

def test_biggest_never_names_a_cold_deep_reasoner_on_a_big_pretend_card():
    from agent_friday.services import local_models_tools as lmt
    out = lmt.advise({"question": "Pretend I had 24 GB. What's the biggest I can run?", "pretend_vram_gb": 24})
    assert out["data"]["model"] != "qwen4:35b-a3b"


def test_qwen4_is_still_answered_when_asked_for_by_name():
    from agent_friday.services import local_models_tools as lmt
    out = lmt.advise({"question": "Could I run Qwen 4 35B A3B?", "pretend_vram_gb": 24})
    assert out["kind"] == "could" and out["data"]["model"] == "qwen4:35b-a3b"
