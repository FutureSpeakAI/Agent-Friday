"""The Governance workspace as an A2UI document: Friday's own builtin view of the receipt store, drawn on this PC only.

Held here:
* the builtin document passes the Friday profile (V1-V14) as Friday's own document and as a document he could
  approve, and carries no data of its own (V7);
* its two bindings are broker queries in the closed vocabulary, reading the receipt store's section;
* the broker's governance rows are plain words (when, what, model, where) from the store, and a row holding a URL
  is dropped and counted;
* the view is never served to a device: no device block declares it, so the phone, tablet and TV get no view.
Synthetic data only.
"""
import pytest

from agent_friday.services import a2ui_broker as broker
from agent_friday.services import a2ui_profile as prof
from agent_friday.services import a2ui_render as rend
from agent_friday.services import a2ui_workspaces as aws
from agent_friday.services import governance_receipts as gr


@pytest.fixture(autouse=True)
def _store(tmp_path, monkeypatch):
    monkeypatch.setattr(gr, "DB_PATH", tmp_path / "receipts.db")
    monkeypatch.setattr(gr, "_is_local", lambda provider, model: provider == "llama_cpp")
    monkeypatch.setattr(gr, "sync_from_activity", lambda: 0)
    gr.reset()


def _put_samples():
    gr.put([
        gr.from_activity({"kind": "model_invocation", "ts": 1_800_000_000.0, "seq": 1, "model": "sample-local:7b",
                          "provider": "llama_cpp"}),
        gr.from_activity({"kind": "tool_call", "ts": 1_800_000_060.0, "seq": 2, "tool": "search_files", "ok": True}),
        gr.from_activity({"kind": "model_invocation", "ts": 1_800_000_120.0, "seq": 3, "model": "sample-cloud",
                          "provider": "sample_cloud"}),
    ])


def test_the_builtin_document_passes_the_profile_and_carries_no_data():
    doc = aws.builtin("governance")
    checked = prof.check(doc, aws.ctx("governance"))
    assert checked["data"] == {}
    aws.check_document("governance", doc)          # as a document he could approve: data only through bindings


def test_its_bindings_are_closed_vocabulary_queries_on_the_receipts_section():
    doc = aws.builtin("governance")
    assert {q for _p, q, _a in broker.check_bindings(doc)} == {"governance.recent", "governance.models",
                                                               "governance.provider_caps"}
    assert broker.reads(doc) == frozenset({("governance", "receipts"), ("governance", "spending")})


def test_the_recent_query_reads_the_store_in_plain_words():
    _put_samples()
    got = broker.resolve(aws.builtin("governance"), sensitivity="owner")
    recent = got["data"]["governance"]["recent"]
    assert [r["what"] for r in recent] == ["sample-cloud answered in the cloud", "Used search_files",
                                           "sample-local:7b answered on this PC"]
    assert recent[0] == {"when": "2027-01-15T08:02:00Z", "what": "sample-cloud answered in the cloud",
                         "model": "sample-cloud", "where": "in the cloud"}
    assert recent[1]["where"] == "" and recent[1]["model"] == ""
    assert got["data"]["governance"]["models"] == [
        {"model": "sample-cloud", "where": "in the cloud", "turns": 1},
        {"model": "sample-local:7b", "where": "on this PC", "turns": 1}]


def test_the_recent_query_takes_only_a_bounded_limit():
    doc = aws.builtin("governance")
    doc[0]["createSurface"]["metadata"]["friday"]["bindings"]["recent"]["params"] = {"limit": 500}
    with pytest.raises(broker.BrokerRefused):
        broker.check_bindings(doc)
    doc[0]["createSurface"]["metadata"]["friday"]["bindings"]["recent"]["params"] = {"family": "model"}
    with pytest.raises(broker.BrokerRefused):
        broker.check_bindings(doc)


def test_a_receipt_row_holding_a_url_is_dropped_and_counted(monkeypatch):
    _put_samples()
    real = gr.recent

    def with_odd_row(**kw):
        rows = real(**kw)
        return rows + [gr.Receipt(receipt_id="pc:activity:9", origin="pc", at=1.0, family="tool",
                                  kind="tool_call", line="Used www.example.test/x")]
    monkeypatch.setattr(gr, "recent", with_odd_row)
    got = broker.resolve(aws.builtin("governance"), sensitivity="owner")
    assert got["dropped"] == 1
    assert len(got["data"]["governance"]["recent"]) == 3


NAMES = ["hf.co/sample-org/Sample-12B-QAT:Q4_K_M", "registry.example.test/library/sample:8b", "sample-org/sample-7b",
         "sample-local:7b", "sample-4.1", "sample.model-v2", "www.sample.test/x", "hf.co",
         "hf.co/sample-org/Sample-32B-Instruct-abliterated-uncensored-i1-GGUF-with-a-long-name:Q4_K_M",
         "hf.co/sample-org/Sample-12B-Data:Q4_K_M", "sample-file:7b", "hf.co/org/Sample2.5-7B/Instruct:Q4",
         "hf.co/org/Sample2.5-7B/Other:Q4", "C:/models/sample.gguf", "someone@example.test", None, "",
         "https://example.test/model", "data:text/plain,x", "x" * 199]


def test_every_name_a_receipt_keeps_survives_the_view():
    """The broker drops any row the profile reads as an address (V8). No recorded model name is erased or dropped:
    every model receipt reaches the recent table, the models table counts every one of them, and two different ids
    stay two rows."""
    rows = [gr.from_activity({"kind": "model_invocation", "ts": 1_800_000_000.0 + i, "seq": i, "model": n,
                              "provider": "llama_cpp", "seat": "local"}) for i, n in enumerate(NAMES)]
    gr.put(rows)
    got = broker.resolve(aws.builtin("governance"), sensitivity="owner")
    assert got["dropped"] == 0
    assert len(got["data"]["governance"]["recent"]) == len(NAMES)
    models = got["data"]["governance"]["models"]
    assert sum(m["turns"] for m in models) == len(NAMES)
    shown = [r.model for r in rows]
    assert any(m.startswith("hf.co / sample-org / Sample-12B-QAT (Q4_K_M) #") for m in shown if m)
    assert shown[NAMES.index("hf.co/org/Sample2.5-7B/Instruct:Q4")] != shown[NAMES.index("hf.co/org/Sample2.5-7B/Other:Q4")]
    listed = {m["model"] for m in models}
    assert gr.NAME_NOT_RECORDED in listed
    assert any(m.startswith(gr.NAME_NOT_SHOWN + " #") for m in listed)
    assert any(m.startswith("sample.gguf #") for m in listed)
    assert len(listed - {gr.NAME_NOT_RECORDED}) == len({n for n in NAMES if n})   # every recorded id is its own row
    assert all(r.where == gr.ON_THIS_PC for r in rows)


def test_the_rendered_tree_draws_the_receipts():
    _put_samples()
    got = broker.resolve(aws.builtin("governance"), sensitivity="owner")
    out = rend.render(aws.builtin("governance"), aws.ctx("governance"), data=got["data"])
    assert out.ok, out.receipt
    assert "sample-local:7b answered on this PC" in out.html


def test_the_governance_view_is_never_served_to_a_device():
    from agent_friday.tv_gateway import ws_content
    assert "governance" in aws.DESKTOP_ONLY
    assert ws_content.view_block("governance") is None


def test_the_view_shows_each_provider_cap_with_todays_spend(monkeypatch):
    """Spending caps for each provider, in plain words: the provider, its own daily cap and what it has spent today.
    The view only shows them; a cap changes by asking Friday (set_setting), on a card the owner says Yes to."""
    from agent_friday.services import cost_meter as cm
    monkeypatch.setattr(cm, "_load_settings", lambda: {"spending_caps": {"provider_daily": {"google": 1.0, "kie": 0.5}}})
    monkeypatch.setattr(cm, "spend_today_by_provider", lambda: {"gemini": 0.25, "google-gemini": 0.05, "kie": 0.6,
                                                                "anthropic": 3.0})
    got = broker.resolve(aws.builtin("governance"), sensitivity="owner")
    assert got["dropped"] == 0
    assert got["data"]["governance"]["provider_caps"] == [          # most spent first
        {"provider": "Kie", "cap": "$0.50 a day", "spent": "$0.60", "state": "paused until tomorrow"},
        {"provider": "Google", "cap": "$1.00 a day", "spent": "$0.30", "state": "running"}]
    out = rend.render(aws.builtin("governance"), aws.ctx("governance"), data=got["data"])
    assert out.ok, out.receipt
    tree = str(out.tree)
    assert "Daily caps for each provider" in tree and "paused until tomorrow" in tree


def test_with_no_provider_caps_the_view_says_so(monkeypatch):
    from agent_friday.services import cost_meter as cm
    monkeypatch.setattr(cm, "_load_settings", lambda: {})
    monkeypatch.setattr(cm, "spend_today_by_provider", lambda: {"gemini": 1.0})
    got = broker.resolve(aws.builtin("governance"), sensitivity="owner")
    assert got["data"]["governance"]["provider_caps"] == []
