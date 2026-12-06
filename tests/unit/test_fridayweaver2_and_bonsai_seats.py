"""FridayWeaver 2.0 joins the models Friday can choose, and the bare name means the newest one (Stephen 12-03 12:00).

FridayWeaver 2.0 is Friday's own adapter (FW2 r1, a LoRA on Gemma 4 E2B). It has no public download, so it is
offered where its pinned files already are on this computer: the Models screen shows it as "found on this
computer" with an Add button, and Add registers it through the model store (base + adapter, with the flags
its seat was measured with). From then on it is an installed local model like any other: in the picker, in
Settings and by voice ("switch to FridayWeaver").

Synthetic files and hashes only.
"""
from __future__ import annotations

import hashlib
import json

import pytest

from agent_friday.services import local_adapters as la


def _write(path, data: bytes):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    return hashlib.sha256(data).hexdigest()


@pytest.fixture
def home(tmp_path, monkeypatch):
    """A FRIDAY_HOME-like folder with a synthetic base and adapter, and a spec pinned to their hashes."""
    gg = tmp_path / "runtime" / "models" / "gguf"
    base_sha = _write(gg / "base-test.gguf", b"base weights " * 100)
    ad_sha = _write(tmp_path / "bench" / "some-run" / "fw2" / "test-lora.gguf", b"adapter " * 10)
    spec = [{"id": "gemma4:e2b-fridayweaver-2.0", "label": "FridayWeaver 2.0", "publisher": "FutureSpeak",
             "base": {"file": "base-test.gguf", "sha256": base_sha},
             "adapter": {"file": "test-lora.gguf", "sha256": ad_sha},
             "serve": {"serve_num_ctx": 32768,
                       "serve_args": ["--cache-ram", "1024", "-ctk", "q8_0", "-ctv", "q8_0"]},
             "roles": ["brain"], "memory": {"note": "measured"}}]
    monkeypatch.setattr(la, "_home", lambda: tmp_path)
    monkeypatch.setattr(la, "specs", lambda: spec)
    la.reset_hash_cache()
    registered = {}

    def fake_register(model_id, path, **kw):
        registered[model_id] = {"path": str(path), **kw}
        return registered[model_id]

    monkeypatch.setattr(la, "_store_register", fake_register)
    monkeypatch.setattr(la, "_installed_ids", lambda: set(registered))
    return {"root": tmp_path, "spec": spec, "registered": registered}


def test_the_pinned_files_on_this_computer_are_found(home):
    found = la.found()
    assert [f["id"] for f in found] == ["gemma4:e2b-fridayweaver-2.0"]
    f = found[0]
    assert f["base_path"].endswith("base-test.gguf") and f["adapter_path"].endswith("test-lora.gguf")
    assert f["installed"] is False and f["bytes"] == len(b"base weights " * 100) + len(b"adapter " * 10)


def test_a_file_with_the_wrong_bytes_is_not_offered(home):
    (home["root"] / "bench" / "some-run" / "fw2" / "test-lora.gguf").write_bytes(b"something else")
    la.reset_hash_cache()
    assert la.found() == []


def test_a_missing_adapter_is_not_offered(home):
    (home["root"] / "bench" / "some-run" / "fw2" / "test-lora.gguf").unlink()
    la.reset_hash_cache()
    assert la.found() == []


def test_add_registers_base_and_adapter_with_the_measured_seat_flags(home):
    out = la.add("gemma4:e2b-fridayweaver-2.0")
    assert out["ok"] is True
    rec = home["registered"]["gemma4:e2b-fridayweaver-2.0"]
    assert rec["path"].endswith("base-test.gguf") and str(rec["lora"]).endswith("test-lora.gguf")
    assert rec["label"] == "FridayWeaver 2.0"
    assert rec["serve_num_ctx"] == 32768 and "--cache-ram" in rec["serve_args"]
    assert la.found()[0]["installed"] is True
    again = la.add("gemma4:e2b-fridayweaver-2.0")
    assert again["ok"] is True and again.get("already") is True


def test_a_base_of_the_right_size_but_other_bytes_is_offered_yet_never_registered(home):
    """The Models screen matches the base by size alone (cheap); Add must hash it in full and refuse."""
    base = home["root"] / "runtime" / "models" / "gguf" / "base-test.gguf"
    good = base.read_bytes()
    base.write_bytes(b"X" * len(good))                    # same size, different content
    home["spec"][0]["base"]["bytes"] = len(good)          # the size check passes on purpose
    la.reset_hash_cache()
    assert [f["id"] for f in la.found()] == ["gemma4:e2b-fridayweaver-2.0"]   # offered by size
    out = la.add("gemma4:e2b-fridayweaver-2.0")
    assert out["ok"] is False and "sha256" in out["error"]
    assert home["registered"] == {}                        # nothing was written to the store


def test_add_refuses_what_is_not_found(home):
    assert la.add("no-such-model")["ok"] is False


def test_the_catalogue_offers_it_as_found_with_an_add_and_then_as_installed(home, monkeypatch):
    from agent_friday.services import model_catalog_rows as rows
    from tests import residency_fixtures as fx
    pay = rows.catalog_payload(fx.P1)
    mine = [m for m in pay["models"] if m["id"] == "gemma4:e2b-fridayweaver-2.0"]
    assert len(mine) == 1 and mine[0]["add_local"] is True and mine[0]["installed"] is False
    assert mine[0]["label"] == "FridayWeaver 2.0" and mine[0]["source"] == "found_on_this_computer"
    assert mine[0]["files"] and mine[0]["files"][0]["gib"] is not None


def test_the_add_route_registers_and_an_unknown_id_is_404(home, monkeypatch):
    from flask import Flask
    from agent_friday.routes import models_screen
    app = Flask(__name__)
    app.secret_key = "test-only"
    app.register_blueprint(models_screen.models_screen_bp)
    c = app.test_client()
    r = c.post("/api/models/local-adapters/gemma4:e2b-fridayweaver-2.0/add")
    assert r.status_code == 200 and r.get_json()["ok"] is True
    assert "gemma4:e2b-fridayweaver-2.0" in home["registered"]
    assert c.post("/api/models/local-adapters/nope/add").status_code == 404


def test_the_shipped_spec_pins_fridayweaver_2_and_is_local_only():
    data = json.loads(la.SPEC_FILE.read_text(encoding="utf-8"))
    fw2 = [s for s in data["adapters"] if s["id"] == "gemma4:e2b-fridayweaver-2.0"][0]
    assert fw2["label"] == "FridayWeaver 2.0"
    assert len(fw2["base"]["sha256"]) == 64 and len(fw2["adapter"]["sha256"]) == 64
    assert "--cache-ram" in fw2["serve"]["serve_args"]           # bounded host cache (the 8 GB default grew it)
    assert fw2["serve"]["serve_num_ctx"] >= 32768                 # Friday's chat prompt is ~26k tokens
    assert fw2["memory"]["host_mib_measured"] and "65536" in fw2["memory"]["host_basis"]
    assert not any(k in json.dumps(fw2) for k in ("http://", "https://"))   # nothing is downloaded


# ── "switch to FridayWeaver": the bare name means the newest version ──────────

def _ids():
    return [("gemma4:e2b-fridayweaver-1.0", "FridayWeaver-1.0", True, "arbiter-local"),
            ("gemma4:e2b-fridayweaver-2.0", "FridayWeaver 2.0", True, "arbiter-local"),
            ("bonsai2:27b", "Bonsai 2.5 27B", True, "arbiter-local"),
            ("claude-sonnet-5", "Claude Sonnet 5", False, "anthropic")]


@pytest.mark.parametrize("words,want", [
    ("FridayWeaver", "gemma4:e2b-fridayweaver-2.0"),
    ("fridayweaver", "gemma4:e2b-fridayweaver-2.0"),
    ("Friday Weaver", "gemma4:e2b-fridayweaver-2.0"),
    ("FridayWeaver 2", "gemma4:e2b-fridayweaver-2.0"),
    ("FridayWeaver 2.0", "gemma4:e2b-fridayweaver-2.0"),
    ("FridayWeaver 1", "gemma4:e2b-fridayweaver-1.0"),
    ("fridayweaver 1.0", "gemma4:e2b-fridayweaver-1.0"),
    ("Bonsai 2.5", "bonsai2:27b"),
    ("Sonnet 5", "claude-sonnet-5"),
])
def test_switch_finds_the_model_the_owner_named(words, want):
    from agent_friday.services import agent
    hit = agent._switch_pick(words, _ids())
    assert hit is not None and hit[0] == want


# ── deep thinking: Friday says what is warming and what steps aside, by name ──

def test_the_deep_thinking_warning_names_both_models_by_their_labels(monkeypatch):
    from agent_friday.services import model_store
    from agent_friday.services import pause_forecast as pf

    class Arb:
        plan = {"seats": {"heavy_hitter": {"model_id": "bonsai2:27b"},
                          "interactive_brain": {"model_id": "gemma4:e2b-fridayweaver-2.0"}}}
        entries = []

    monkeypatch.setattr(pf, "_residency", lambda: ({}, Arb()))
    monkeypatch.setattr(pf, "_load_estimate", lambda mid, arb: (22.0, "measured"))
    monkeypatch.setattr(model_store, "all_models", lambda: {
        "bonsai2:27b": {"label": "Bonsai 2.5 27B"},
        "gemma4:e2b-fridayweaver-2.0": {"label": "FridayWeaver 2.0"}})
    why = pf.before_heavy_lease()["why"]
    assert "Warming up your deep-thinking model, Bonsai 2.5 27B" in why
    assert "Your main model (FridayWeaver 2.0) stands down" in why
