"""A test's own action ledger is never split by an append still running from the test before it.

Every test gets an action ledger of its own: the root conftest points FRIDAY_LEDGER_DIR at a new folder
(action_ledger.use_test_dir). One append looks the folder up more than once (the record goes to the live
file, then the signed head.json), and xdist runs many files in one worker, so a background thread left
by an earlier file (a shadow, a writer, a derived-memory pass) can still be appending when the next test
switches folders. Before this, the switch did not wait: the append wrote its records in the old folder
and its head in the new one, the new test's ledger then read as "changed on disk (head.json, record N:
N record(s) missing from the end)", and every outward action in that test was held with no card raised.
That is what made tests/unit/test_overdue_posts_ask_again.py's first test fail on CI (Windows py3.12
mostly), only ever as the first test of its file. The switch now waits for the append in flight, so a
record and its head always land in one folder. Synthetic data only.
"""
from __future__ import annotations

import threading

from agent_friday.governance import action_gate as ag
from agent_friday.services import action_ledger as al


def test_switching_folders_waits_for_an_append_in_flight(tmp_path, monkeypatch):
    old, new = tmp_path / "earlier_test", tmp_path / "next_test"
    old.mkdir()
    new.mkdir()
    al.use_test_dir(str(old))
    al.append("activity", {"kind": "tool_call", "tool": "probe", "n": 0})   # the earlier test's ledger exists

    at_head, go_on = threading.Event(), threading.Event()
    real_write_head = al._write_head

    def slow_write_head(key, seq, h):
        at_head.set()               # the record is in the live file; the head is next
        go_on.wait(5)
        return real_write_head(key, seq, h)
    monkeypatch.setattr(al, "_write_head", slow_write_head)

    straggler = threading.Thread(
        target=lambda: al.append("activity", {"kind": "tool_call", "tool": "probe", "n": 1}),
        name="append-from-an-ended-test", daemon=True)
    straggler.start()
    assert at_head.wait(5), "the background append never reached its head"

    switch = threading.Thread(target=al.use_test_dir, args=(str(new),), name="next-test-setup", daemon=True)
    switch.start()
    switch.join(0.3)                # the next test's setup, while the append is between its record and head
    go_on.set()
    straggler.join(5)
    switch.join(5)
    assert not switch.is_alive() and not straggler.is_alive()

    assert not (new / al.HEAD_NAME).exists(), "the earlier test's head landed in the next test's ledger"
    assert al.hold_reason() is None, al.hold_reason()
    assert ag.outward_hold() is None, ag.outward_hold()
    al.use_test_dir(str(old))
    assert al.verify(force=True).get("ok"), al.verify(force=True)


def test_the_root_conftest_switches_through_the_waiting_seam():
    """The per-test ledger fixture switches through use_test_dir (under the ledger lock), writing through
    monkeypatch so the undo stack puts the earlier value back in order, also after a test that set its
    own folder with monkeypatch.setenv."""
    import inspect
    from pathlib import Path
    src = (Path(__file__).resolve().parents[1] / "conftest.py").read_text(encoding="utf-8")
    start = src.index("def _own_action_ledger(")
    body = src[start:src.index("\n@pytest.fixture", start)]
    assert "use_test_dir(str(d), setenv=monkeypatch.setenv)" in body, body
    assert 'os.environ["FRIDAY_LEDGER_DIR"]' not in body, body
    assert "_TLOCK" in inspect.getsource(al.use_test_dir)


def test_switching_through_monkeypatch_puts_the_earlier_folder_back_in_order(tmp_path):
    """A switch written through a monkeypatch is undone by it: the folder before the switch comes back exactly."""
    import os

    import pytest as _pytest
    fixture_dir = os.environ.get("FRIDAY_LEDGER_DIR")
    assert fixture_dir, "the root conftest gives this test a folder of its own"
    mine = tmp_path / "this_tests_own"
    mine.mkdir()
    mp = _pytest.MonkeyPatch()
    try:
        before = al.use_test_dir(str(mine), setenv=mp.setenv)
        assert before == fixture_dir and os.environ["FRIDAY_LEDGER_DIR"] == str(mine)
        assert al.ledger_dir() == mine
    finally:
        mp.undo()
    assert os.environ.get("FRIDAY_LEDGER_DIR") == fixture_dir
