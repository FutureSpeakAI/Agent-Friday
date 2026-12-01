"""Branch a conversation from one message without duplicating durable memory (NS-21.4-5).

A branch is a new chat holding copies of the lines up to and including the chosen message. The copies are a
transcript only: they never pass through `append()` (no title from them, no search entry), and `_indexable`
refuses them, so neither the search index nor a vector-memory rebuild from the transcripts holds a second copy
of what the original already holds. Off-the-record lines are never copied, and the branch keeps the source's
outside-content mark, project and seat.
"""
import importlib

import pytest


@pytest.fixture
def store(tmp_path, monkeypatch):
    """A conversations store rooted in a temp dir, never the real ~/.friday."""
    import agent_friday.core as core
    monkeypatch.setattr(core, "FRIDAY_DIR", tmp_path, raising=False)
    mod = importlib.import_module("agent_friday.services.conversations")
    importlib.reload(mod)
    monkeypatch.setattr(mod, "FRIDAY_DIR", tmp_path, raising=False)
    return mod


def _thread(store, texts=("one", "two", "three", "four")):
    cid = store.create(title="Trip planning")["id"]
    ids = []
    for i, t in enumerate(texts):
        m = store.append(cid, {"role": "user" if i % 2 == 0 else "friday", "text": t})
        ids.append(m["id"])
    return cid, ids


def test_branch_copies_messages_up_to_the_point(store):
    cid, ids = _thread(store)
    conv = store.branch(cid, ids[1])
    assert conv is not None and conv["id"] != cid
    assert conv["branched_from"] == {"cid": cid, "mid": ids[1]}
    copies = store.messages(conv["id"])
    assert [m["text"] for m in copies] == ["one", "two"]
    assert [m["role"] for m in copies] == ["user", "friday"]
    assert all(m["id"] not in ids for m in copies)
    assert [m["meta"]["copied_from"] for m in copies] == [{"cid": cid, "mid": ids[0]}, {"cid": cid, "mid": ids[1]}]
    assert conv["totals"]["turns"] == 1
    # The original is untouched.
    assert [m["text"] for m in store.messages(cid)] == ["one", "two", "three", "four"]


def test_branch_writes_no_memory(store, monkeypatch):
    from agent_friday.services import conversation_fts
    cid, ids = _thread(store)
    calls = []
    monkeypatch.setattr(store, "append", lambda *a, **k: calls.append("append"))
    monkeypatch.setattr(conversation_fts, "add", lambda *a, **k: calls.append("fts.add"))
    monkeypatch.setattr(conversation_fts, "resync", lambda *a, **k: calls.append("fts.resync"))
    conv = store.branch(cid, ids[2])
    assert calls == []
    copies = store.messages(conv["id"])
    assert len(copies) == 3
    # Neither the search index nor a vector-memory rebuild (both read through _indexable) takes a copy.
    assert not any(conversation_fts._indexable(m) for m in copies)
    # ...while the originals stay indexable.
    assert all(conversation_fts._indexable(m) for m in store.messages(cid))
    # The title is the branch's own, never taken from a copied line.
    assert conv["title"] == "Branch of Trip planning"


def test_branch_keeps_outside_content_taint(store):
    cid, ids = _thread(store)
    store.mark_outside_content(cid, "read a web page")
    seat = {"model": "claude-sonnet-5-5", "provider": "anthropic"}
    store.patch(cid, seat=seat, project="proj-1")
    conv = store.branch(cid, ids[0])
    assert conv["outside_content"] == store.load(cid)["outside_content"]
    assert conv["seat"] == seat
    assert conv["project"] == "proj-1"


def test_an_untainted_source_gives_an_untainted_branch(store):
    cid, ids = _thread(store)
    assert "outside_content" not in store.branch(cid, ids[0])


def test_off_record_lines_are_not_copied(store):
    cid, ids = _thread(store, texts=("one",))
    off = store.append(cid, {"role": "friday", "text": "secret", "meta": {"off_record": True}})
    off2 = store.append(cid, {"role": "user", "text": "also secret", "off_record": True})
    last = store.append(cid, {"role": "friday", "text": "after"})
    conv = store.branch(cid, last["id"])
    assert [m["text"] for m in store.messages(conv["id"])] == ["one", "after"]
    # An off-the-record line is never a branch point either.
    assert store.branch(cid, off["id"]) is None
    assert store.branch(cid, off2["id"]) is None


def test_deleting_in_the_branch_leaves_the_original(store):
    cid, ids = _thread(store)
    conv = store.branch(cid, ids[3])
    first_copy = store.messages(conv["id"])[0]["id"]
    assert store.delete_lines(conv["id"], lambda m: m.get("id") == first_copy) == 1
    assert len(store.messages(conv["id"])) == 3
    assert [m["id"] for m in store.messages(cid)] == ids


def test_branch_of_an_unknown_message_or_conversation_is_none(store):
    cid, _ids = _thread(store)
    assert store.branch(cid, "nope") is None
    assert store.branch("conv-missing", "nope") is None
    assert store.branch(cid, "") is None


def test_a_deleted_conversation_cannot_be_branched(store):
    cid, ids = _thread(store)
    store._DELETED.add(cid)
    assert store.branch(cid, ids[0]) is None
