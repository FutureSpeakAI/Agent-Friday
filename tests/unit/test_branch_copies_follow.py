"""A deleted message's copies in a branch go with it; forgetting a conversation says which branches keep copies.

Follow-up to #1200 (NS-21.4-5), from its critic's note: a branch holds copies of the lines it was made from (new ids,
meta.copied_from {cid, mid} of the original, kept through a branch of a branch). Deleting one message from the
transcript now deletes those copies too, wherever they are, and says how many. Forgetting a whole conversation keeps
a branch the owner made, but its receipt now names each branch that still holds copied lines and how to remove them.
"""
import pytest


@pytest.fixture(autouse=True)
def leaves_no_work_running():
    """b165 bounced #1219: work this file's tests started (the vector memory, an encoder) was still running when the
    next test file imported services.laya, which then read as partially initialized. No test here may leave work
    running after it ends."""
    import threading
    import time
    before = {t.ident for t in threading.enumerate()}
    yield
    time.sleep(0.3)
    lingering = sorted(t.name for t in threading.enumerate()
                       if t.ident not in before and t.is_alive() and not _process_wide(t.name))
    assert lingering == [], "still running after the test: %s" % lingering


#: Threads that live as long as the process and import nothing of Laya's: routing/ollama_manager's own probes (its
#: liveness check and its model-list refresh, "ollama-liveness" and "ollama-models"), started by whichever test first
#: asks about the local model. The inference executor and the encoder's threads, what b165 was about, are not these.
PROCESS_WIDE_PREFIXES = ("ollama-",)


def _process_wide(name: str) -> bool:
    return str(name or "").startswith(PROCESS_WIDE_PREFIXES)


# The forget tests' home: every store under the test's own folder, a fake conversation memory (no encoder, no model),
# no background index build. No module is reloaded.
from tests.unit.test_forget_kinds import home  # noqa: E402,F401


@pytest.fixture
def store(home):
    from agent_friday.services import conversations as cv
    return cv


def _thread(store, texts=("one", "two", "three", "four")):
    cid = store.create(title="Trip planning")["id"]
    ids = [store.append(cid, {"role": "user" if i % 2 == 0 else "friday", "text": t})["id"]
           for i, t in enumerate(texts)]
    return cid, ids


def _texts(store, cid):
    return [m["text"] for m in store.messages(cid)]


def test_deleting_a_message_deletes_its_copy_in_a_branch(store):
    from agent_friday.services import conversation_fts
    cid, ids = _thread(store)
    b = store.branch(cid, ids[3])["id"]
    res = conversation_fts.delete_message(cid, ids[1])
    assert res["ok"] and res["copies_deleted"] == 1
    assert _texts(store, cid) == ["one", "three", "four"]
    assert _texts(store, b) == ["one", "three", "four"]


def test_a_copy_in_a_branch_of_a_branch_goes_too(store):
    from agent_friday.services import conversation_fts
    cid, ids = _thread(store)
    b1 = store.branch(cid, ids[3])["id"]
    b2 = store.branch(b1, store.messages(b1)[2]["id"])["id"]
    assert conversation_fts.delete_message(cid, ids[1])["copies_deleted"] == 2
    assert _texts(store, b2) == ["one", "three"]


def test_deleting_a_copy_in_a_branch_leaves_the_original(store):
    from agent_friday.services import conversation_fts
    cid, ids = _thread(store)
    b = store.branch(cid, ids[3])["id"]
    copy_two = store.messages(b)[1]["id"]
    res = conversation_fts.delete_message(b, copy_two)
    assert res["ok"] and res["copies_deleted"] == 0
    assert _texts(store, cid) == ["one", "two", "three", "four"]
    assert _texts(store, b) == ["one", "three", "four"]


def test_forgetting_a_conversation_names_the_branches_that_keep_copies(store):
    from agent_friday.services import forget_kinds
    cid, ids = _thread(store)
    b = store.branch(cid, ids[2])
    out = forget_kinds.forget_conversation(cid)
    assert out["ok"]
    row = [r for r in out["stores"] if r["store"] == "branch_copies"][0]
    assert row["retained"] and "Branch of Trip planning" in row["retained"][0]["what"]
    assert "3" in row["retained"][0]["what"]
    assert "delete" in row["retained"][0]["reason"].lower()
    assert "branch" in out["note"].lower()
    assert _texts(store, b["id"]) == ["one", "two", "three"], "the branch the owner made is kept"


def test_a_conversation_with_no_branch_says_nothing_of_branches(store):
    from agent_friday.services import forget_kinds
    cid, _ids = _thread(store)
    out = forget_kinds.forget_conversation(cid)
    assert not [r for r in out["stores"] if r["store"] == "branch_copies"]
    assert "branch" not in out["note"].lower()


def test_the_local_model_managers_probes_count_as_process_wide():
    """CI on #1224 found 'ollama-models' (routing/ollama_manager's model-list refresh) started during a test here: like
    'ollama-liveness' it lives for the whole process and imports nothing of Laya's. What b165 was about (the
    inference executor, the encoder's threads) still counts."""
    assert _process_wide("ollama-liveness") and _process_wide("ollama-models")
    assert not _process_wide("friday-inference_0") and not _process_wide("Thread-5")
