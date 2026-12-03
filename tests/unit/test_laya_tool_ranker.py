"""Laya ranks the tools (MODEL_TIERS S4): EMB+EX, as measured on the 208 quick commands on 12-03.

A tool's score is the larger of the query's cosine to "name: description" and its best cosine to that tool's
example requests. The margin (top-1 minus top-2) says how sure she is: at >= 0.15 her pick is the tool.
She learns from the owner's own gold choices, kept sealed in her personal store, and nothing else.
Everything here fails open: no ranking is "no opinion", never "no tools".

Synthetic data only: the tools, examples and owner rows below are made up; the encoder is a bag of words.
"""
from __future__ import annotations

import hashlib
import logging
import threading
import time

import numpy as np
import pytest

from agent_friday.services import laya_tool_ranker as lr
from agent_friday.services import tool_selector

DIM = 256


def bow(texts):
    """A deterministic stand-in for MiniLM: hashed bag of words, unit length."""
    out = np.zeros((len(texts), DIM), dtype="float32")
    for i, t in enumerate(texts):
        for w in "".join(ch.lower() if ch.isalnum() else " " for ch in t).split():
            out[i, int(hashlib.md5(w.encode()).hexdigest(), 16) % DIM] += 1.0
        n = np.linalg.norm(out[i])
        if n:
            out[i] /= n
    return out


TOOLS = [{"name": n, "description": d} for n, d in (
    ("alpha_tool", "does alpha things for the owner"),
    ("beta_tool", "handles beta work"),
    ("gamma_tool", "gamma related actions"),
    ("delta_tool", "delta operations and reports"),
)]
EXAMPLES = {"beta_tool": ["please frobnicate the widget", "frobnicate my widget now"],
            "gamma_tool": ["sort the quarterly pebbles"]}


@pytest.fixture
def ranker(monkeypatch, tmp_path):
    lr.reset_for_tests(encoder=bow, examples=EXAMPLES, cache_dir=tmp_path)
    monkeypatch.setattr(lr, "_owner_rows", lambda: [])
    assert lr.build_now()
    yield lr
    lr.reset_for_tests()


def test_an_example_request_outranks_the_description(ranker):
    r = ranker.rank(TOOLS, "frobnicate the widget")
    assert r.order[0] == "beta_tool"
    assert r.margin == pytest.approx(r.scores[0] - r.scores[1])
    assert set(r.order) == {t["name"] for t in TOOLS}


def test_the_description_still_counts_for_a_tool_without_examples(ranker):
    assert ranker.rank(TOOLS, "delta operations reports").order[0] == "delta_tool"


def test_a_sure_margin_is_her_pick_and_an_unsure_one_is_a_shortlist(ranker, monkeypatch):
    sure = ranker.decide(TOOLS, "frobnicate the widget", k=3)
    assert sure["margin"] >= lr.SURE and sure["pick"] == "beta_tool"
    assert sure["shortlist"][0] == "beta_tool" and len(sure["shortlist"]) == 3
    # Two tools equally good: no pick, the shortlist goes to the backup.
    unsure = ranker.decide(TOOLS, "alpha beta", k=3)
    assert unsure["margin"] < lr.SURE and unsure["pick"] is None and len(unsure["shortlist"]) == 3


def test_the_owners_gold_choice_teaches_her_and_nothing_weaker_does(ranker, monkeypatch):
    before = ranker.rank(TOOLS, "zork the qux").order[0]
    assert before != "delta_tool"
    rows = [{"id": "lr_1", "kind": "correction", "label": "delta_tool", "text": "zork the qux please"},
            {"id": "lr_2", "kind": "shadow", "label": "alpha_tool", "text": "blorp snark"},
            {"id": "lr_3", "kind": "askback", "label": "not_a_tool_here", "text": "blorp snark"},
            {"id": "lr_4", "kind": "confirmed", "label": "gamma_tool", "text": "blorp snark", "off": "reset"}]
    monkeypatch.setattr(lr, "_owner_rows", lambda: rows)
    lr.refresh_owner_examples()
    assert ranker.rank(TOOLS, "zork the qux").order[0] == "delta_tool"
    # The shadow row, the label that is not a tool and the row set aside change nothing.
    plain = ranker.rank(TOOLS, "blorp snark")
    assert plain.scores[0] == pytest.approx(0.0, abs=1e-6)


def test_a_forgotten_choice_stops_counting(ranker, monkeypatch):
    rows = [{"id": "lr_1", "kind": "correction", "label": "delta_tool", "text": "zork the qux please"}]
    monkeypatch.setattr(lr, "_owner_rows", lambda: rows)
    lr.refresh_owner_examples()
    assert ranker.rank(TOOLS, "zork the qux").order[0] == "delta_tool"
    rows.clear()                                   # what laya_personal.forget leaves behind
    lr.refresh_owner_examples()
    assert ranker.rank(TOOLS, "zork the qux").order[0] != "delta_tool"


def test_a_locked_vault_means_no_owner_examples_and_no_error(ranker, monkeypatch):
    monkeypatch.setattr(lr, "_owner_rows", lambda: None)
    lr.refresh_owner_examples()
    assert ranker.rank(TOOLS, "frobnicate the widget").order[0] == "beta_tool"


def test_no_ranking_until_her_index_is_ready_and_the_turn_never_waits(monkeypatch, tmp_path):
    gate = threading.Event()

    def slow(texts):
        gate.wait(5)
        return bow(texts)

    lr.reset_for_tests(encoder=slow, examples=EXAMPLES, cache_dir=tmp_path, autostart=True)
    monkeypatch.setattr(lr, "_owner_rows", lambda: [])
    try:
        t0 = time.monotonic()
        assert lr.rank(TOOLS, "frobnicate the widget") is None       # building in the background
        assert time.monotonic() - t0 < 0.5
        gate.set()
        deadline = time.monotonic() + 5
        while not lr.ready() and time.monotonic() < deadline:
            time.sleep(0.02)
        assert lr.rank(TOOLS, "frobnicate the widget").order[0] == "beta_tool"
    finally:
        gate.set()
        lr.reset_for_tests()


def test_under_tests_nothing_starts_in_the_background(monkeypatch, tmp_path):
    lr.reset_for_tests(encoder=bow, examples=EXAMPLES, cache_dir=tmp_path)    # FRIDAY_TESTING is set
    monkeypatch.setattr(lr, "_owner_rows", lambda: [])
    try:
        assert lr.rank(TOOLS, "frobnicate the widget") is None
        assert lr._S["thread"] is None and not lr.ready()
    finally:
        lr.reset_for_tests()


def test_an_encoder_that_fails_is_no_opinion(monkeypatch, tmp_path):
    def broken(texts):
        raise RuntimeError("no encoder on this machine")

    lr.reset_for_tests(encoder=broken, examples=EXAMPLES, cache_dir=tmp_path)
    monkeypatch.setattr(lr, "_owner_rows", lambda: [])
    try:
        assert lr.build_now() is False
        assert lr.rank(TOOLS, "frobnicate the widget") is None
        assert lr.decide(TOOLS, "frobnicate the widget") is None
    finally:
        lr.reset_for_tests()


def test_the_example_vectors_are_cached_on_disk_and_reused(monkeypatch, tmp_path):
    calls = []

    def counting(texts):
        calls.append(len(texts))
        return bow(texts)

    lr.reset_for_tests(encoder=counting, examples=EXAMPLES, cache_dir=tmp_path, encoder_id="bow-1")
    monkeypatch.setattr(lr, "_owner_rows", lambda: [])
    try:
        assert lr.build_now()
        first = sum(calls)
        assert first >= 3 and list(tmp_path.glob("laya_tool_examples.*.npz"))
        lr.reset_for_tests(encoder=counting, examples=EXAMPLES, cache_dir=tmp_path, encoder_id="bow-1")
        monkeypatch.setattr(lr, "_owner_rows", lambda: [])
        calls.clear()
        assert lr.build_now()
        assert sum(calls) == 0                        # the examples came from the cache
        # Another encoder never reuses that cache: its vectors would not match.
        lr.reset_for_tests(encoder=counting, examples=EXAMPLES, cache_dir=tmp_path, encoder_id="bow-2")
        monkeypatch.setattr(lr, "_owner_rows", lambda: [])
        assert lr.build_now() and sum(calls) >= 3
    finally:
        lr.reset_for_tests()


def test_her_log_line_names_tools_and_numbers_never_the_words(ranker, caplog):
    with caplog.at_level(logging.DEBUG, logger="friday.laya_tool_ranker"):
        ranker.decide(TOOLS, "frobnicate the widget")
    text = " ".join(r.getMessage() for r in caplog.records)
    assert "frobnicate" not in text and "widget" not in text


def test_the_selector_follows_laya_when_she_has_an_opinion(monkeypatch):
    tools = [{"name": "t%02d" % i, "description": "tool %d" % i} for i in range(40)]
    tools.append({"name": "spawn_task", "description": "delegate"})
    fake = lr.Ranking(order=["t07", "t03"] + ["t%02d" % i for i in range(40) if i not in (3, 7)] + ["spawn_task"],
                      scores=[0.9, 0.5] + [0.1] * 39, margin=0.4)
    monkeypatch.setattr(lr, "rank", lambda t, q: fake)
    picked = tool_selector.select(tools, "anything", k=12)
    assert picked[:2] == ["t07", "t03"] and len([p for p in picked if p != "spawn_task"]) == 12
    assert "spawn_task" in picked                      # the core set is still never dropped


def test_the_selector_keeps_its_own_ranking_when_laya_has_none(monkeypatch):
    monkeypatch.setattr(lr, "rank", lambda t, q: None)
    seen = []
    monkeypatch.setattr(tool_selector, "_hybrid_ranked", lambda tools, q, k: seen.append(k) or ["x"])
    tools = [{"name": "t%02d" % i, "description": "tool %d" % i} for i in range(40)]
    assert tool_selector.rank(tools, "anything", k=12) == ["x"] and seen == [12]


def test_the_shipped_examples_are_synthetic_and_name_real_tools():
    data = lr.shipped_examples()
    assert data["provenance"]["synthetic"] is True
    ex = data["examples"]
    assert len(ex) >= 60 and sum(len(v) for v in ex.values()) >= 3000
    assert all(len(v) <= 200 for v in ex.values())
    flat = [x for v in ex.values() for x in v]
    assert not [x for x in flat if "@" in x]          # no addresses
    from agent_friday.services import agent
    live = {t["name"] for t in agent.CLAUDE_TOOLS}
    assert len(set(ex) & live) >= 55                   # they describe Friday's own tools
