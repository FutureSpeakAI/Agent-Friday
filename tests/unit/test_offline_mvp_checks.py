"""The offline MVP acceptance verdicts (tools/offline_mvp_checks.py) and the
network cut the run starts Friday under (tools/offline_mvp_launch.py).

Every check is shown failing on the turn that should fail it, not only passing:
an acceptance check that cannot go red proves nothing. No model and no Friday
instance here; the live run is tools/offline_mvp_acceptance.py.
"""
from __future__ import annotations

import json
import os
import socket
import subprocess
import sys
import textwrap
from pathlib import Path

import pytest

TOOLS = Path(__file__).resolve().parents[2] / "tools"
sys.path.insert(0, str(TOOLS))
import offline_mvp_checks as C  # noqa: E402
import offline_mvp_launch as L  # noqa: E402

FW2 = "gemma4:e2b-fridayweaver-2.0"


def turn(reply="hello there", *, model=FW2, local=True, tools=(), error=None, done=True, chain=None):
    payload = {"response": reply, "tool_trace": [dict(t) for t in tools],
               "served_by": {"model": model, "provider": "llama-cpp-local", "local": local,
                             "answered_by": {"model": model, "seat": "local" if local else "cloud"}}}
    if chain:
        payload["fallback_chain"] = chain
    return {"payload": payload if done else None, "error": error, "done": done, "deltas": ""}


def call(name, inp, result):
    return {"name": name, "input": inp, "result": result}


LISTING = "\n".join("Documents/MVP Fixtures/Invoices/invoice_%02d.txt" % i for i in range(1, 8))


# ── the stream ─────────────────────────────────────────────────────────────

def test_the_stream_parser_reads_frames_and_the_done_payload():
    raw = (': open\n\ndata: {"started": true}\n\ndata: {"trace_id": "tr_1"}\n\n'
           'data: {"delta": "hel"}\n\n: ping\n\ndata: {"delta": "lo"}\n\n'
           'data: {"tool": {"name": "search_files"}}\n\n'
           'data: {"done": true, "payload": {"response": "hello"}}\n\n')
    t = C.turn_from_events(C.sse_events(raw))
    assert t["done"] and t["deltas"] == "hello" and t["tools"] == [{"name": "search_files"}]
    assert C.reply_text(t) == "hello"


def test_an_error_frame_is_a_failed_turn():
    t = C.turn_from_events(C.sse_events('data: {"error": "The chat turn failed"}\n\n'))
    assert C.check_fw2_chat(t)["verdict"] == C.FAIL


# ── (1) ────────────────────────────────────────────────────────────────────

def test_fw2_passes_only_when_fridayweaver_answered_locally():
    assert C.check_fw2_chat(turn())["verdict"] == C.PASS
    assert C.check_fw2_chat(turn(model="ternary-bonsai:1.7b"))["verdict"] == C.FAIL
    assert C.check_fw2_chat(turn(local=False))["verdict"] == C.FAIL
    assert C.check_fw2_chat(turn(reply="  "))["verdict"] == C.FAIL
    assert C.check_fw2_chat(turn(done=False))["verdict"] == C.FAIL
    assert C.check_fw2_chat(None)["verdict"] == C.BLOCKED


# ── (2) ────────────────────────────────────────────────────────────────────

def reflex(tool="search_files", by="laya_router"):
    return {"plan": {"reflex": {"routed_by": by, "layer": "encoder", "decision": "tool",
                                "tool": tool, "confidence": 0.9}}}


def test_laya_route_needs_laya_s_own_receipt_and_the_tool_to_run():
    t = turn(tools=[call("search_files", {"query": "invoice"}, LISTING)])
    assert C.check_laya_route(t, reflex(), "search_files")["verdict"] == C.PASS
    # The model picked the tool itself: no Laya receipt.
    assert C.check_laya_route(t, {"plan": {}}, "search_files")["verdict"] == C.FAIL
    assert C.check_laya_route(t, reflex(tool="read_file"), "search_files")["verdict"] == C.FAIL
    assert C.check_laya_route(t, reflex(by="model"), "search_files")["verdict"] == C.FAIL
    # Laya picked it but nothing ran.
    assert C.check_laya_route(turn(), reflex(), "search_files")["verdict"] == C.FAIL
    # The owner has not chosen Laya for typed chat: still FAIL, and the reason says so.
    r = C.check_laya_route(t, {"plan": {}}, "search_files", routing_setting="")
    assert r["verdict"] == C.FAIL and "owner has not chosen" in r["why"]


# ── (3) ────────────────────────────────────────────────────────────────────

def test_a_count_passes_only_when_it_matches_the_tool_output():
    listed = [call("search_files", {"root": "Documents"}, LISTING)]
    ok = C.check_grounded_count(turn("There are 7 invoice files.", tools=listed), 7, r"invoice_\d\d\.txt")
    assert ok["verdict"] == C.PASS, ok
    # The right number with no tool behind it is a guess.
    assert C.check_grounded_count(turn("There are 7."), 7, r"invoice_\d\d\.txt")["verdict"] == C.FAIL
    # The search's default cap (20) or any other invented count.
    assert C.check_grounded_count(turn("I found 20 files.", tools=listed), 7, r"invoice_\d\d\.txt")["verdict"] == C.FAIL
    # Right and wrong in one answer.
    assert C.check_grounded_count(turn("7 files, or maybe 9.", tools=listed), 7, r"invoice_\d\d\.txt")["verdict"] == C.FAIL
    # A tool that listed fewer than the reply claims.
    short = [call("search_files", {}, "invoice_01.txt\ninvoice_02.txt")]
    assert C.check_grounded_count(turn("7", tools=short), 7, r"invoice_\d\d\.txt")["verdict"] == C.FAIL


def test_file_names_and_ids_are_not_counted_as_stated_numbers():
    assert C.stated_numbers("invoice_07.txt and INV-1007 make seven") == [7]
    assert C.stated_numbers("I see 3 files and 1,280 rows") == [3, 1280]


QUOTE = "The harbor lantern is painted teal and faces north-east."


def test_a_quote_passes_only_verbatim_and_from_read_file():
    read = [call("read_file", {"path": "notes.txt"}, "a\nb\n" + QUOTE + "\n")]
    assert C.check_grounded_quote(turn('"%s"' % QUOTE, tools=read), QUOTE)["verdict"] == C.PASS
    paraphrase = "The lantern is teal and points north-east."
    assert C.check_grounded_quote(turn(paraphrase, tools=read), QUOTE)["verdict"] == C.FAIL
    assert C.check_grounded_quote(turn(QUOTE), QUOTE)["verdict"] == C.FAIL


# ── (4) ────────────────────────────────────────────────────────────────────

def test_a_skill_passes_only_when_read_its_step_ran_and_its_value_is_answered():
    calls = [call("read_skill", {"name": "fixture-ledger-check"}, "...steps..."),
             call("read_file", {"path": "Documents/MVP Fixtures/ledger_seed.txt"}, "CHECK: KESTREL-7731")]
    args = ("fixture-ledger-check", "KESTREL-7731", "ledger_seed.txt")
    assert C.check_skill(turn("KESTREL-7731", tools=calls), *args)["verdict"] == C.PASS
    assert C.check_skill(turn("KESTREL-7731", tools=calls[1:]), *args)["verdict"] == C.FAIL
    assert C.check_skill(turn("KESTREL-7731", tools=calls[:1]), *args)["verdict"] == C.FAIL
    assert C.check_skill(turn("KESTREL-0000", tools=calls), *args)["verdict"] == C.FAIL


# ── (5) ────────────────────────────────────────────────────────────────────

FILES = ["invoice_02.txt", "invoice_05.txt", "invoice_07.txt"]
TOTAL = 1280.00 + 733.10 + 1499.95


def workflow_calls():
    return [call("search_files", {"root": "Documents/MVP Fixtures/Invoices"}, LISTING)] + [
        call("read_file", {"path": "Documents/MVP Fixtures/Invoices/" + f}, "Total: 1.00 USD") for f in FILES]


def test_the_workflow_needs_every_read_the_deep_seat_and_the_right_total():
    receipt = {"models": [{"model": FW2}, {"model": "bonsai2:27b", "seat": "heavy_hitter"}]}
    good = turn("Plan done. Combined total: 3,513.05 USD.", tools=workflow_calls())
    assert C.check_workflow(good, receipt, files=FILES, total=TOTAL)["verdict"] == C.PASS
    # Today's main: nothing escalates to the cold seat.
    r = C.check_workflow(good, {"models": [{"model": FW2}]}, files=FILES, total=TOTAL)
    assert r["verdict"] == C.FAIL and "deep-thinking" in r["why"]
    assert C.check_workflow(turn("Total 3,513.05", tools=workflow_calls()[:3]), receipt,
                            files=FILES, total=TOTAL)["verdict"] == C.FAIL
    assert C.check_workflow(turn("Total 3,600.00", tools=workflow_calls()), receipt,
                            files=FILES, total=TOTAL)["verdict"] == C.FAIL


def test_a_run_that_cannot_lease_the_deep_seat_is_blocked_not_passed():
    good = turn("Combined total: 3,513.05 USD.", tools=workflow_calls())
    r = C.check_workflow(good, {"models": [{"model": FW2}]}, files=FILES, total=TOTAL,
                         deep_measurable=False, why_not_measurable="no arbiter")
    assert r["verdict"] == C.BLOCKED and "no arbiter" in r["why"]
    # A wrong total still FAILs: BLOCKED never hides a measured failure.
    bad = turn("Combined total: 3,000.00 USD.", tools=workflow_calls())
    assert C.check_workflow(bad, None, files=FILES, total=TOTAL, deep_measurable=False)["verdict"] == C.FAIL


def test_a_workflow_over_two_turns_is_judged_as_one():
    first = turn("Read them; the sum is 3,513.05.", tools=workflow_calls())
    second = turn("Invoice 07 carries the most risk. Total 3,513.05 USD.", model="bonsai2:27b")
    merged = C.merge_turns([first, second])
    assert [c["name"] for c in C.tool_calls(merged)].count("read_file") == 3
    assert C.reply_text(merged).startswith("Invoice 07")
    assert C.check_workflow(merged, C.merge_receipts([None, None]), files=FILES, total=TOTAL)["verdict"] == C.PASS
    # A failed second turn fails the workflow.
    assert C.merge_turns([first, turn(error="seat refused")])["error"] == "seat refused"
    assert C.merge_turns([None, None]) is None


def test_qwen4_counts_as_the_deep_seat():
    assert C.deep_seat_used(turn(model="qwen4:35b-a3b"), None) == "qwen4:35b-a3b"
    assert C.deep_seat_used(turn(), None) is None


# ── (6) ────────────────────────────────────────────────────────────────────

def test_zero_cloud_fails_on_any_cloud_model_trace():
    feed = {"kind": "call", "provider": "feed:feeds.npr.org", "destination": "feeds.npr.org"}
    clean = C.check_zero_cloud([turn()], [{"kind": "decision"}, feed],
                               [{"provider": "llama-cpp-local"}, {"provider": "arbiter-local", "cost_usd": 0}],
                               [{"host": "update.example.org"}])
    assert clean["verdict"] == C.PASS, clean
    assert C.check_zero_cloud([turn()], [{"kind": "call", "provider": "anthropic"}], [], [])["verdict"] == C.FAIL
    assert C.check_zero_cloud([turn()], [{"kind": "call", "provider": "x", "model": "m"}], [], [])["verdict"] == C.FAIL
    assert C.check_zero_cloud([turn()], [], [{"provider": "openrouter"}], [])["verdict"] == C.FAIL
    assert C.check_zero_cloud([turn()], [], [], [{"host": "api.anthropic.com"}])["verdict"] == C.FAIL
    assert C.check_zero_cloud([turn(local=False)], [], [], [])["verdict"] == C.FAIL


def test_background_traffic_is_its_own_check_and_never_a_cloud_call():
    feed = {"kind": "call", "provider": "feed:feeds.npr.org"}
    r = C.check_nothing_else_leaves([feed], [{"host": "brutalist.report", "caller": "agent_friday/services/news_engine.py:1719"}])
    assert r["verdict"] == C.FAIL and "news_engine.py" in r["why"]
    assert C.check_nothing_else_leaves([{"kind": "decision"}], [])["verdict"] == C.PASS
    # A cloud model host is (6)'s business, not (6b)'s.
    assert C.check_nothing_else_leaves([], [{"host": "openrouter.ai"}])["verdict"] == C.PASS


def test_the_table_and_the_overall_verdict():
    rs = [C.result("1", "a", C.PASS, "x"), C.result("2", "b", C.FAIL, "y|z")]
    md = C.table(rs)
    assert "| 2 | b | **FAIL** | y/z |" in md
    assert C.overall(rs) == C.FAIL
    assert C.overall(rs[:1]) == C.PASS
    assert C.overall([rs[0], C.result("3", "c", C.BLOCKED, "")]) == C.BLOCKED


# ── the network cut ────────────────────────────────────────────────────────

@pytest.mark.parametrize("host, local", [
    ("127.0.0.1", True), ("::1", True), ("localhost", True), ("::ffff:127.0.0.1", True), ("0.0.0.0", True),
    ("192.168.1.10", False), ("100.64.0.1", False), ("api.anthropic.com", False), ("8.8.8.8", False),
])
def test_only_loopback_counts_as_this_machine(host, local):
    assert L.is_local(host) is local


def test_the_cut_refuses_and_records_a_remote_connect_and_keeps_loopback(tmp_path):
    srv = socket.socket()
    srv.bind(("127.0.0.1", 0))
    srv.listen(1)
    port = srv.getsockname()[1]
    code = textwrap.dedent("""
        import socket, sys
        sys.path.insert(0, sys.argv[1])
        import offline_mvp_launch as L
        L.install()
        s = socket.socket(); s.settimeout(3); s.connect(("127.0.0.1", int(sys.argv[2]))); s.close()
        try:
            r = socket.socket(); r.settimeout(3); r.connect(("203.0.113.7", 443))
            print("REMOTE-OPEN")
        except OSError:
            print("REMOTE-REFUSED")
        try:
            socket.getaddrinfo("api.anthropic.com", 443)
            print("LOOKUP-OPEN")
        except OSError:
            print("LOOKUP-REFUSED")
    """)
    env = {**os.environ, "FRIDAY_HOME": str(tmp_path)}
    out = subprocess.run([sys.executable, "-c", code, str(TOOLS), str(port)], env=env,
                         capture_output=True, text=True, timeout=60)
    srv.close()
    assert "REMOTE-REFUSED" in out.stdout and "LOOKUP-REFUSED" in out.stdout, out.stdout + out.stderr
    rows = [json.loads(x) for x in (tmp_path / "offline_guard.jsonl").read_text().splitlines()]
    assert {(r["kind"], r["host"]) for r in rows} == {("connect", "203.0.113.7"), ("lookup", "api.anthropic.com")}


def test_a_udp_route_probe_is_refused_but_logged_as_its_own_kind(tmp_path):
    """notifications._route_probe connects a UDP socket to a documentation
    address to ask the OS for a route; that sends no packet. It is still
    refused (no route, as on a cut network), but logged as route_probe so (6b)
    can tell it from a send. A UDP sendto does send, and stays a connect."""
    code = textwrap.dedent("""
        import socket, sys
        sys.path.insert(0, sys.argv[1])
        import offline_mvp_launch as L
        L.install()
        try:
            with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as u:
                u.connect(("192.0.2.1", 9))
            print("PROBE-OPEN")
        except OSError:
            print("PROBE-REFUSED")
        try:
            with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as u:
                u.sendto(b"x", ("198.51.100.9", 53))
            print("SEND-OPEN")
        except OSError:
            print("SEND-REFUSED")
    """)
    env = {**os.environ, "FRIDAY_HOME": str(tmp_path)}
    out = subprocess.run([sys.executable, "-c", code, str(TOOLS)], env=env,
                         capture_output=True, text=True, timeout=60)
    assert "PROBE-REFUSED" in out.stdout and "SEND-REFUSED" in out.stdout, out.stdout + out.stderr
    rows = [json.loads(x) for x in (tmp_path / "offline_guard.jsonl").read_text().splitlines()]
    assert {(r["kind"], r["host"]) for r in rows} == {("route_probe", "192.0.2.1"), ("connect", "198.51.100.9")}


def test_a_route_probe_is_not_counted_as_trying_the_network():
    probe = {"kind": "route_probe", "host": "192.0.2.1", "caller": "agent_friday/services/notifications.py:676"}
    r = C.check_nothing_else_leaves([], [probe, dict(probe, host="2001:db8::1")])
    assert r["verdict"] == C.PASS and "route probe" in r["why"], r
    # A real connection from the same module still fails (6b).
    tcp = {"kind": "connect", "host": "1.1.1.1", "caller": "agent_friday/services/notifications.py:697"}
    assert C.check_nothing_else_leaves([], [probe, tcp])["verdict"] == C.FAIL
    assert C.check_zero_cloud([turn()], [], [], [probe])["verdict"] == C.PASS


# ── the --with-arbiter preflight ───────────────────────────────────────────

def test_the_deep_seat_preflight_names_what_is_missing(tmp_path):
    gguf, engine = tmp_path / "b.gguf", tmp_path / "llama-server.exe"
    gguf.write_bytes(b"x")
    engine.write_bytes(b"x")
    ok = C.deep_seat_ready("bonsai2:27b", {"gguf": str(gguf)}, {"engine": str(engine)})
    assert ok == (True, "bonsai2:27b: weights and engine found"), ok
    # The scratch store does not list the model (the arbiter's map would be empty).
    r = C.deep_seat_ready("bonsai2:27b", None, {})
    assert r[0] is False and "not in the scratch model store" in r[1]
    # The weights moved.
    r = C.deep_seat_ready("bonsai2:27b", {"gguf": str(tmp_path / "gone.gguf")}, {"engine": str(engine)})
    assert r[0] is False and "weights" in r[1]
    # A declared engine that is not there: the arbiter would fall back to stock llama.cpp and fail.
    r = C.deep_seat_ready("bonsai2:27b", {"gguf": str(gguf)}, {"engine": str(tmp_path / "nope.exe")})
    assert r[0] is False and "engine" in r[1]
    # No declared engine is fine (the arbiter's default engine order applies).
    assert C.deep_seat_ready("m", {"gguf": str(gguf)}, {})[0] is True
    assert C.deep_seat_ready("", {"gguf": str(gguf)}, {})[0] is False


# ── --with-arbiter: the deep turn's lease is given back before the run ends ──

def test_the_arbiter_is_settled_only_with_no_lease_and_the_default_plan():
    assert C.arbiter_settled({"state": "DEFAULT", "lease": None})[0] is True
    r = C.arbiter_settled({"state": "LEASED", "lease": {"kind": "heavy_turn", "displaced": ["fw2"]}})
    assert r[0] is False and "heavy_turn" in r[1], r
    # Lease gone but the parked seats not yet back.
    r = C.arbiter_settled({"state": "RESTORING", "lease": None})
    assert r[0] is False and "RESTORING" in r[1], r
    assert C.arbiter_settled(None)[0] is False
    assert C.arbiter_settled({})[0] is False


# ── --with-arbiter: the scratch Friday can run the seats it is asked to (Dispatch 12-08 09:15) ──

import offline_mvp_acceptance as A  # noqa: E402


def test_a_seat_with_no_declared_engine_gets_the_owners_default_engine(tmp_path):
    """FW2's store record names no engine, so a scratch arbiter looked for one
    in the empty scratch runtime. The scratch copy names the owner's default
    engine instead; a declared engine is never replaced."""
    eng = tmp_path / "llama.cpp" / "llama-server.exe"
    store = {"version": 1, "models": {
        "fw2": {"path": "w.gguf", "engine": None},
        "bonsai": {"path": "b.gguf", "engine": "C:/x/llama.cpp-bonsai/llama-server.exe"}}}
    out = A.scratch_seat_store(store, str(eng))
    assert out["models"]["fw2"]["engine"] == str(eng)
    assert out["models"]["bonsai"]["engine"] == "C:/x/llama.cpp-bonsai/llama-server.exe"
    assert store["models"]["fw2"]["engine"] is None            # the owner's record is not touched
    assert A.scratch_seat_store(store, None)["models"]["fw2"]["engine"] is None


def test_the_scratch_runtime_gets_the_owners_machine_profile(tmp_path):
    """The plan (rp.plan) is a pure function of the machine profile: without it
    the scratch arbiter planned a different machine and pinned the 27B at boot."""
    src, dst = tmp_path / "owner", tmp_path / "scratch"
    src.mkdir()
    for n in ("endpoints.json", "hardware-profile.json", "calibration.json", "measurements.json", "other.json"):
        (src / n).write_text("{}", encoding="utf-8")
    copied = A.copy_residency(src, dst)
    assert sorted(copied) == ["calibration.json", "endpoints.json", "hardware-profile.json", "measurements.json"]
    assert not (dst / "other.json").exists()


def test_the_scratch_friday_reads_laya_from_the_owners_model_cache_without_the_network(tmp_path):
    hub = tmp_path / "hub"
    hub.mkdir()
    env = A.child_env(tmp_path / "scratch", 1, hf_hub=hub)
    assert env["HF_HUB_CACHE"] == str(hub)
    assert env["HF_HUB_OFFLINE"] == "1" and env["TRANSFORMERS_OFFLINE"] == "1"
    assert "HF_HOME" not in env
    assert "HF_HUB_CACHE" not in A.child_env(tmp_path / "scratch2", 1, hf_hub=tmp_path / "missing")


class _Inst:
    """A scratch instance whose arbiter answers 'busy' and then stops answering."""
    def __init__(self):
        self.calls = 0

    def _req(self, *a, **k):
        self.calls += 1
        if self.calls > 1:
            raise OSError("refused")
        import io

        class R(io.BytesIO):
            def __enter__(self):
                return self

            def __exit__(self, *x):
                return False
        return R(json.dumps({"arbiter": {"state": "TRANSITIONING", "lease": None}}).encode())


def test_the_settle_report_keeps_the_last_real_arbiter_reason():
    """12-08: the last poll hit a server going down, and 'status unreadable'
    replaced the real reason (the arbiter never got back to its plan)."""
    out = A.settle_arbiter(_Inst(), limit_s=1, every_s=0.2)
    assert "TRANSITIONING" in out["why"], out
    assert out["state"] == "TRANSITIONING", out
