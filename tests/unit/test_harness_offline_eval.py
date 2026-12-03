"""The offline harness scorer (tools/harness_offline_eval.py): how much a tool
shortlist and a JSON repair would lift a local model, from outputs already
recorded, with no model run.

The repair may only recover what the model plainly meant; a cut-off value is
not the model's value, so a truncated call stays unrepaired. The estimate
counts an item only when the shortlist holds its gold tool.
"""
from __future__ import annotations

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "tools"))
import harness_offline_eval as h  # noqa: E402


@pytest.mark.parametrize("raw, want", [
    ('{"path": "a.md"}', {"path": "a.md"}),
    ('{"path": "a.md",}', {"path": "a.md"}),
    ('```json\n{"path": "a.md"}\n```', {"path": "a.md"}),
    ("{'path': 'a.md', 'force': True}", {"path": "a.md", "force": True}),
    ('{"n": 2, "tags": ["x", "y",],}', {"n": 2, "tags": ["x", "y"]}),
])
def test_the_repair_recovers_what_the_model_plainly_meant(raw, want):
    assert h.repair_arguments(raw) == want


@pytest.mark.parametrize("raw", [
    '{"path": "a.md", "content": "# Guide\\n\\nWelcome to',   # cut off mid-value
    '{"path": "a.md"',                                         # cut off before the close
    "I would call write_file here.",
    '["a.md"]',
    "",
])
def test_the_repair_refuses_what_it_would_have_to_invent(raw):
    assert h.repair_arguments(raw) is None


def test_a_call_written_as_text_is_read_and_prose_is_not():
    assert h.call_from_text('<tool_call>{"name": "read_file", "arguments": {"path": "a"}}</tool_call>') \
        == ("read_file", {"path": "a"})
    assert h.call_from_text('Sure: {"name": "read_file", "arguments": "{\\"path\\": \\"a\\"}"}') \
        == ("read_file", {"path": "a"})
    assert h.call_from_text("I can read that file for you.") is None
    assert h.call_from_text('{"path": "a"}') is None, "arguments with no tool name are not a call"


def test_the_estimate_counts_an_item_only_when_the_list_holds_its_gold_tool():
    gold = {1: "a", 2: "b", 3: "c", 4: "d"}
    outcome = {1: True, 2: True, 3: False, 4: True}      # strict, with the gold tool surely listed
    every = {i: [g, "z"] for i, g in gold.items()}
    assert h.estimate(every, gold, outcome, k=2) == 0.75
    assert h.estimate({i: ["z", g] for i, g in gold.items()}, gold, outcome, k=1) == 0.0
    mixed = {1: ["a"], 2: ["z", "b"], 3: ["c"], 4: ["z"]}
    assert h.estimate(mixed, gold, outcome, k=1) == 0.25
    assert h.recall(mixed, gold, k=1) == 0.5
    assert h.recall(mixed, gold, k=2) == 0.75


# ── critic, 11-29: the repair changes no string; the maths walked exhaustively ─

@pytest.mark.parametrize("raw, want", [
    ('{"a": "x, }", "b": true,}', {"a": "x, }", "b": True}),
    ('{"path": "x.py", "content": "x = [1, ]", "overwrite": true,}',
     {"path": "x.py", "content": "x = [1, ]", "overwrite": True}),
])
def test_the_repair_never_changes_a_string_value(raw, want):
    assert h.repair_arguments(raw) == want


def test_the_scorer_uses_friday_s_own_repair():
    from agent_friday.services import tool_args
    for raw in ('{"a": 1,}', "{'a': True}", '{"a": "x, }",}', "{1: 'x'}", '{"a": "cut'):
        assert h.repair_arguments(raw) == tool_args.lenient_object(raw)


def test_recall_and_estimate_hold_their_rule_on_every_small_case():
    """Every ranking of 3 tools (the gold among them or not) for 1-3 items, every outcome
    and every k: estimate counts an item exactly when it is right AND listed; estimate is
    never above recall; neither falls as k grows."""
    import itertools
    tools = ["g", "x", "y"]
    rankings = [list(p) for n in range(0, 4) for p in itertools.permutations(tools, n)]
    checked = 0
    for n_items in (1, 2, 3):
        for ranks in itertools.product(rankings, repeat=n_items):
            for outs in itertools.product((False, True), repeat=n_items):
                ranked = dict(enumerate(ranks))
                gold = {i: "g" for i in ranked}
                outcome = dict(enumerate(outs))
                prev_r = prev_e = -1.0
                for k in (0, 1, 2, 3, 4):
                    r = h.recall(ranked, gold, k)
                    e = h.estimate(ranked, gold, outcome, k)
                    want = sum(outcome[i] and "g" in ranked[i][:k] for i in ranked) / n_items
                    assert e == want and e <= r and r >= prev_r and e >= prev_e
                    prev_r, prev_e = r, e
                    checked += 1
    assert checked > 10000


def test_no_items_scores_zero_rather_than_dividing_by_zero():
    assert h.recall({}, {}, 8) == 0.0 and h.estimate({}, {}, {}, 8) == 0.0
