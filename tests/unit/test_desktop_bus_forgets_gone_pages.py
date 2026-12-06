"""A page that went away without saying so is forgotten, so the record table cannot grow forever.

Every page load picks a new client id. A page that closes says {"closed": true} and is dropped at once,
but one that is killed, crashes or loses that last request used to stay in services/desktop_bus for the
life of the process (with any workspace manifest it sent). Held here: such a record is dropped once it
has not reported for FORGET_AFTER_S and has no open event stream; a page still connected, or one that
reported recently, is kept. Synthetic data only.
"""
from __future__ import annotations

import pytest

from agent_friday.services import desktop_bus as bus


@pytest.fixture(autouse=True)
def _clean():
    bus.reset()
    yield
    bus.reset()


def _age(cid, seconds):
    with bus._LOCK:
        bus._CLIENTS[cid]["state_at"] -= seconds


def test_a_page_gone_silent_is_forgotten_on_the_next_report():
    bus.report_state("gone", {"kind": "desktop", "manifest": {"workspaces": ["x" * 1000]}})
    _age("gone", bus.FORGET_AFTER_S + 1)
    bus.report_state("live", {"kind": "desktop"})
    assert "gone" not in bus._CLIENTS
    assert "live" in bus._CLIENTS


def test_a_page_that_reported_recently_is_kept():
    bus.report_state("quiet", {"kind": "desktop"})
    _age("quiet", bus.FORGET_AFTER_S - 5)
    bus.report_state("other", {"kind": "desktop"})
    assert "quiet" in bus._CLIENTS


def test_a_page_with_an_open_stream_is_kept_however_quiet():
    bus.subscribe("listening")
    bus.report_state("listening", {"kind": "desktop"})
    _age("listening", bus.FORGET_AFTER_S * 10)
    bus.report_state("other", {"kind": "desktop"})
    assert "listening" in bus._CLIENTS


def test_the_table_stays_bounded_over_many_unclosed_page_loads():
    for i in range(500):
        cid = "p%d" % i
        bus.report_state(cid, {"kind": "desktop"})
        _age(cid, bus.FORGET_AFTER_S + 1)          # each load is long gone before the next
    assert len(bus._CLIENTS) <= 2


def test_forgetting_waits_well_past_the_stale_window():
    assert bus.FORGET_AFTER_S >= 3 * bus.STALE_AFTER_S
