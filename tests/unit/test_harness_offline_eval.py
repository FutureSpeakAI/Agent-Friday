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
