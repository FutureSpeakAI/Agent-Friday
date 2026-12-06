"""A creation's signed receipt records who asked for it and from where (NS-42.1-2).

provenance.build_manifest adds "requested": the household member who asked ("owner" on this PC), the device
({"kind": "pc"} for this PC, or a paired device's kind and id), the surface the request came from (chat, voice,
the page, a background run), and the conversation or background job it belongs to. It is part of the signed body,
so the signature still verifies, and the Library's creation card shows it.
"""
import contextlib

import agent_friday.core as core
from agent_friday.services import agent
from agent_friday.services import provenance as pv


@contextlib.contextmanager
def _turn(**vars_):
    toks = []
    for name, value in vars_.items():
        var = getattr(agent, name)
        toks.append((var, var.set(value)))
    try:
        yield
    finally:
        for var, tok in reversed(toks):
            var.reset(tok)


def _file(name, data=b"made-by-friday"):
    core.CREATIONS_DIR.mkdir(parents=True, exist_ok=True)
    p = core.CREATIONS_DIR / name
    p.write_bytes(data)
    return p


def test_a_creation_made_on_this_pc_names_the_owner_and_this_pc():
    m = pv.build_manifest(_file("req-plain.png"), media_type="image")
    req = m["requested"]
    assert req["member"] == "owner"
    assert req["device"] == {"kind": "pc"}
    assert "conversation_id" not in req and "job_id" not in req


def test_manifest_records_surface_and_conversation_from_a_chat_turn():
    with _turn(_CURRENT_CONVERSATION="conv-harbour", _CURRENT_SURFACE="chat"):
        m = pv.build_manifest(_file("req-chat.png"), media_type="image")
    assert m["requested"]["surface"] == "chat"
    assert m["requested"]["conversation_id"] == "conv-harbour"


def test_manifest_records_a_voice_turn_as_voice():
    with _turn(_CURRENT_CONVERSATION="conv-v", _CURRENT_SURFACE="voice-live"):
        m = pv.build_manifest(_file("req-voice.png"), media_type="image")
    assert m["requested"]["surface"] == "voice-live"


def test_manifest_records_the_job_from_a_background_run():
    from agent_friday.services import background_gate
    with background_gate.admitted_job("job-nightly-7"):
        m = pv.build_manifest(_file("req-job.png"), media_type="image")
    assert m["requested"]["job_id"] == "job-nightly-7"
    assert m["requested"]["surface"] == "background"


def test_a_paired_devices_request_names_the_device_and_its_member(monkeypatch):
    from agent_friday.tv_gateway import household
    monkeypatch.setattr(household, "member_for_device", lambda device_id: "kid-1" if device_id == "dev-tab" else None)
    with _turn(_CURRENT_TOOL_CONTEXT={"device_id": "dev-tab", "device_kind": "tablet", "surface": "tv_gateway"},
               _CURRENT_SURFACE="tv_gateway"):
        m = pv.build_manifest(_file("req-dev.png"), media_type="image")
    assert m["requested"]["member"] == "kid-1"
    assert m["requested"]["device"] == {"kind": "tablet", "id": "dev-tab"}


def test_the_signature_still_verifies_with_the_requester():
    with _turn(_CURRENT_CONVERSATION="conv-sig", _CURRENT_SURFACE="chat"):
        m = pv.write(_file("req-sig.png", b"SIGNED"), tool_chain=[{"tool": "t"}], media_type="image")
    assert m["requested"]["conversation_id"] == "conv-sig"
    res = pv.verify_manifest(m)
    assert res["valid"] is True and res["checks"]["signature_ok"] in (True, None)


def test_creation_card_shows_who_asked_and_from_where():
    from agent_friday.services import media_index as mi
    p = _file("friday-image-req-card.png", b"\x89PNG req")
    with _turn(_CURRENT_CONVERSATION="conv-card", _CURRENT_SURFACE="chat"):
        pv.write(p, tool_chain=[{"tool": "t"}], media_type="image")
    mi.reindex()
    card = [c for c in mi.query(view="all")["cards"] if c["source_ref"] == "friday-image-req-card.png"][0]
    assert card["extra"]["requested"] == {"member": "owner", "device": {"kind": "pc"}, "surface": "chat",
                                          "conversation_id": "conv-card"}


def test_the_librarys_provenance_panel_shows_who_asked():
    from pathlib import Path
    js = (Path(__file__).resolve().parents[2] / "static" / "media_ws.js").read_text(encoding="utf-8")
    assert "function askedWords(r)" in js and "'data-asked': '1'" in js
    assert "c.extra.requested" in js


# -- NS-42.1-2 follow-up: a turn the owner sent from a paired phone or tablet names that device -----------------------
# tv_gateway/owner_turn runs the phone's turn on this PC's own /api/chat/stream; the device rides on the WSGI environ
# (friday.device), which only an in-process caller can set, never an HTTP header; chat.py copies it into the tool
# context, which provenance.requested() reads.

class _Client:
    def __init__(self, seen):
        self.seen = seen

    def post(self, path, **k):
        self.seen.append((path, k))
        return type("R", (), {"status_code": 200})()


def test_the_phone_turn_sends_its_device_on_the_environ(monkeypatch):
    from agent_friday import core
    from agent_friday.tv_gateway import owner_turn
    seen = []
    monkeypatch.setattr(core.app, "test_client", lambda: _Client(seen))
    owner_turn._call_desktop("make a poster", None, device={"id": "dev-tab", "kind": "tablet"})
    path, k = seen[0]
    assert path == "/api/chat/stream"
    assert k["environ_base"][owner_turn.DEVICE_ENV] == {"id": "dev-tab", "kind": "tablet"}
    seen.clear()
    owner_turn._call_desktop("hello", None)
    assert owner_turn.DEVICE_ENV not in (seen[0][1].get("environ_base") or {}), "no device, nothing claimed"


def test_the_desktop_turn_thread_carries_the_device_set_by_run(monkeypatch):
    from agent_friday.tv_gateway import owner_turn
    got = []
    monkeypatch.setattr(owner_turn, "_call_desktop",
                        lambda text, cid, *a, device=None: got.append(device) or type("R", (), {"status_code": 500})())
    owner_turn._CTX.device = {"id": "dev-ph", "kind": "phone"}
    try:
        turn = owner_turn._DesktopTurn("hi", None)
        list(turn.frames(idle_s=0.5))
    finally:
        owner_turn._CTX.device = None
    assert got == [{"id": "dev-ph", "kind": "phone"}]


def test_chat_reads_the_device_from_the_environ_only():
    from agent_friday.routes import chat
    assert chat._device_from_environ({"friday.device": {"id": "dev-tab", "kind": "tablet"}}) == {
        "device_id": "dev-tab", "device_kind": "tablet"}
    assert chat._device_from_environ({"HTTP_X_FRIDAY_DEVICE": "dev-tab"}) == {}, "a header claims nothing"
    assert chat._device_from_environ({"friday.device": "dev-tab"}) == {}
    src = (__import__("pathlib").Path(chat.__file__)).read_text(encoding="utf-8")
    assert "_sess_ctx.update(_device_from_environ(request.environ))" in src
