"""`load_tools` ranks with the turn's selector, and reads what a model plainly meant.

* A `load_tools` query is ranked by `tool_selector` (it holds the right tool in its
  top 8 more often than BM25 on the bake-off's 208 clean items).
* A query that shares no word with any tool still loads nothing: the selector always
  has a nearest tool, and loading it for gibberish would hand the model schemas
  nobody asked for.
* When the selector cannot rank, or fails, BM25 ranks as before.
* A search loads only what was ranked: the selector's core set (always sent with a
  turn's narrowed tools) is not added to a search.
* Arguments in a code fence, with a trailing comma, or in Python's spelling are read;
  a value cut off before its close still fails, so nothing is invented.
"""
from __future__ import annotations

import numpy as np
import pytest

from agent_friday.services import tool_args as ta
from agent_friday.services import tool_catalogue as TC
from agent_friday.services import tool_selector as TS

_REAL_ORDER = TC._selector_order


def _tool(name, desc):
    return {"name": name, "description": desc,
            "input_schema": {"type": "object", "properties": {"path": {"type": "string"}}}}


@pytest.fixture
def tools():
    return [_tool("file_tool_%02d" % i, "Works with a file, number %d." % i) for i in range(20)]


@pytest.fixture
def selector(monkeypatch):
    """The real wiring to tool_selector, with its ranking chosen by the test."""
    monkeypatch.setattr(TC, "_selector_order", _REAL_ORDER)
    box = {"order": None, "calls": []}

    def rank(tools, query, k=12):
        box["calls"].append((query, k, [t.get("name") for t in tools]))
        if isinstance(box["order"], Exception):
            raise box["order"]
        return box["order"]
    monkeypatch.setattr(TS, "rank", rank)
    return box


def _names(tools):
    return [TC._name_of(t) for t in tools]


def test_a_query_loads_the_selector_s_ranking(tools, selector):
    selector["order"] = ["file_tool_17", "file_tool_03", "file_tool_11"]
    new, msg = TC.expand(tools, [], [], query="file")
    assert _names(new) == ["file_tool_17", "file_tool_03", "file_tool_11"]
    assert "file_tool_17" in msg
    assert selector["calls"][0][:2] == ("file", TC.SEARCH_RESULTS)


def test_the_selector_is_handed_the_flat_tool_shape(tools, selector):
    wrapped = [{"type": "function", "function": t} for t in tools]
    selector["order"] = ["file_tool_05"]
    assert _names(TC.search(wrapped, "file")) == ["file_tool_05"]
    assert selector["calls"][0][2] == _names(tools)


def test_a_query_with_no_word_in_common_loads_nothing(tools, selector):
    selector["order"] = ["file_tool_01", "file_tool_02"]
    new, msg = TC.expand(tools, [], [], query="qzxv wqpjk")
    assert new == []
    assert "Nothing matched" in msg


@pytest.mark.parametrize("answer", [None, [], RuntimeError("no encoder")])
def test_when_the_selector_cannot_rank_bm25_ranks(tools, selector, answer):
    selector["order"] = answer
    assert _names(TC.search(tools, "number 7 file")) == _names(TC._bm25(tools, "number 7 file"))


def test_a_name_the_registry_does_not_hold_is_skipped(tools, selector):
    selector["order"] = ["ghost", "file_tool_09"]
    assert _names(TC.search(tools, "file")) == ["file_tool_09"]


# ── tool_selector.rank: the selector without its core set ────────────────────

@pytest.fixture
def index(monkeypatch):
    """A built index of 20 tools with orthogonal vectors; no encoder is loaded."""
    names = ["tool_%02d" % i for i in range(19)] + ["search_web"]
    tools = [{"name": n, "description": "does %s" % n} for n in names]
    emb = np.eye(len(names), dtype="float32")
    docs = [set(TS._tokens(t)) for t in TS._corpus(tools)]
    df = {}
    for d in docs:
        for w in d:
            df[w] = df.get(w, 0) + 1
    monkeypatch.setattr(TS, "_ensure_index", lambda _t: True)
    monkeypatch.setitem(TS._STATE, "emb", emb)
    monkeypatch.setitem(TS._STATE, "names", names)
    monkeypatch.setitem(TS._STATE, "docs", docs)
    monkeypatch.setitem(TS._STATE, "df", df)
    monkeypatch.setattr(TS, "_query_vector", lambda q: emb[3])
    return tools


def test_rank_puts_the_closest_tool_first_and_adds_no_core_tool(index):
    got = TS.rank(index, "zzz", k=4)
    assert got[0] == "tool_03"
    assert "search_web" not in got


def test_select_still_carries_the_core_set(index):
    got = TS.select(index, "zzz", k=4)
    assert got[0] == "tool_03"
    assert "search_web" in got


@pytest.mark.parametrize("query", ["", "   "])
def test_rank_has_no_opinion_on_an_empty_query(index, query):
    assert TS.rank(index, query) is None


def test_rank_has_no_opinion_on_a_short_list(index):
    assert TS.rank(index[:5], "zzz", k=4) is None


# ── arguments: what the model plainly meant ──────────────────────────────────

@pytest.mark.parametrize("raw, want", [
    ('```json\n{"path": "a.md"}\n```', {"path": "a.md"}),
    ('```\n{"path": "a.md"}\n```', {"path": "a.md"}),
    ('{"path": "a.md", "lines": [1, 2,],}', {"path": "a.md", "lines": [1, 2]}),
    ("{'path': 'a.md', 'recursive': True, 'limit': None}",
     {"path": "a.md", "recursive": True, "limit": None}),
])
def test_a_misspelt_object_is_read_as_meant(raw, want):
    assert ta.parse(raw) == want


@pytest.mark.parametrize("raw", [
    '{"path": "a.md", "content": "# Guide\\n\\nWelcome to',     # cut off mid-value
    '```json\n{"path": "a.md"',                                 # cut off inside a fence
    "{'path': open('x')}",                                      # code, not a literal
    "['a.md']",                                                 # not an object
    "path=a.md",
])
def test_what_would_have_to_be_invented_or_run_still_fails(raw):
    assert isinstance(ta.parse(raw), ta.ParseFailure)


# ── the lenient read changes no string and lets out only JSON (critic, 11-29) ─

@pytest.mark.parametrize("raw, want", [
    ('{"path": "x.py", "content": "x = [1, ]", "overwrite": true,}',
     {"path": "x.py", "content": "x = [1, ]", "overwrite": True}),
    ('{"a": "x, }", "b": true,}', {"a": "x, }", "b": True}),
    ('{"a": "x,]", "b": [1, 2,],}', {"a": "x,]", "b": [1, 2]}),
    (r'{"p": "a\/b", "o": true,}', {"p": "a/b", "o": True}),       # JSON's escaped slash
    ('{"note": "it\'s fine, }", "n": 1,}', {"note": "it's fine, }", "n": 1}),
    ("{'q': 'true or false, ]', 'k': true,}", {"q": "true or false, ]", "k": True}),
])
def test_a_repair_never_changes_a_character_inside_a_string(raw, want):
    assert ta.parse(raw) == want


@pytest.mark.parametrize("raw", [
    "{1: 'x'}",                 # an int key
    "{'p': b'x'}",              # bytes
    "{'p': {1, 2}}",            # a set
    "{'p': (1, 2)}",            # a tuple
    "{'p': 1j}",                # a complex number
    "{1, 2}",                   # a set, not an object
    r"{'p': 'a\nb', 'x': 1,}",  # a Python escape, which JSON would read differently
])
def test_the_python_reading_lets_out_only_what_json_could_carry(raw):
    assert isinstance(ta.parse(raw), ta.ParseFailure)


def test_the_shared_repair_is_the_one_tool_args_uses():
    assert ta.lenient_object('{"a": 1,}') == {"a": 1}
    assert ta.lenient_object('{"a": "1,}') is None
