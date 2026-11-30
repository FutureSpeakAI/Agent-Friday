"""Research findings are kept only as long as the owner chose (NS-16.4-10).

A research commission's folder (its question, plan, findings, log and sealed source snapshots) lives under
<home>/research/. `research.retention_days` of 0, the default, keeps every commission; only a positive number the
owner chose removes anything, and then only commissions that ended (delivered or failed) more than that many days
ago. A commission still running is never removed. The report a delivered commission landed in the wiki is the
owner's page and is not touched here. Changing the setting by asking is a card the owner says Yes to, because a
shorter period deletes research. Synthetic data only.
"""
from __future__ import annotations

import os
import time

import pytest

from agent_friday.core import _save_settings
from agent_friday.services.research import objects as ro

DAY = 86400.0


@pytest.fixture
def home(tmp_path, monkeypatch):
    root = tmp_path / "research"
    monkeypatch.setattr(ro, "research_root", lambda: root)
    _save_settings({"research": {"retention_days": 0}})
    yield root
    _save_settings({"research": {"retention_days": 0}})


def _commission(status: str, *, ended_days_ago: float, question: str = "a sample question") -> ro.Commission:
    c = ro.Commission(question)
    c.set_stage(status)
    ended = time.time() - ended_days_ago * DAY
    if status in (ro.DELIVERED, ro.FAILED):
        c.ended_at = ended
        c.save()
    with open(c.findings_path, "w", encoding="utf-8") as f:
        f.write('{"claim": "a sample finding"}\n')
    os.utime(c.meta_path, (ended, ended))
    return c


def _days(n):
    _save_settings({"research": {"retention_days": n}})


def test_zero_keeps_everything(home):
    old = [_commission(ro.DELIVERED, ended_days_ago=900), _commission(ro.FAILED, ended_days_ago=400)]
    assert ro.retention_days() == 0
    assert ro.apply_retention() == []
    assert all(c.dir.is_dir() for c in old)


def test_old_delivered_commissions_are_removed_after_n_days(home):
    gone = _commission(ro.DELIVERED, ended_days_ago=40)
    failed = _commission(ro.FAILED, ended_days_ago=31)
    kept = _commission(ro.DELIVERED, ended_days_ago=5)
    _days(30)
    assert sorted(ro.apply_retention()) == sorted([gone.id, failed.id])
    assert not gone.dir.exists() and not failed.dir.exists()
    assert kept.dir.is_dir() and kept.findings_path.is_file()
    assert [c["id"] for c in ro.list_commissions()] == [kept.id]


def test_running_commissions_are_never_removed(home):
    _days(1)
    running = []
    for stage in (ro.PROPOSED, ro.SCOPING, ro.GRINDING, ro.SYNTHESIZING, ro.VERIFYING):
        c = _commission(stage, ended_days_ago=0)
        c.created_at = time.time() - 365 * DAY       # started a year ago and still going
        c.save()
        os.utime(c.meta_path, (c.created_at, c.created_at))
        running.append(c)
    assert ro.apply_retention() == []
    assert all(c.dir.is_dir() for c in running)


def test_an_ended_commission_counts_from_when_it_ended_not_when_it_started(home):
    c = _commission(ro.DELIVERED, ended_days_ago=2)
    c.created_at = time.time() - 300 * DAY
    c.save()
    _days(30)
    assert ro.apply_retention() == [] and c.dir.is_dir()


def test_only_commission_folders_are_touched(home):
    _commission(ro.DELIVERED, ended_days_ago=90)
    shared = home / "sources"
    shared.mkdir(parents=True, exist_ok=True)
    (shared / "keep.txt").write_text("shared source cache", encoding="utf-8")
    stray = home / "not-a-commission"
    stray.mkdir()
    (stray / "note.txt").write_text("not research", encoding="utf-8")
    (home / "loose.txt").write_text("a file", encoding="utf-8")
    _days(30)
    assert len(ro.apply_retention()) == 1
    assert (shared / "keep.txt").is_file() and (stray / "note.txt").is_file() and (home / "loose.txt").is_file()


def test_a_bad_setting_keeps_everything(home):
    c = _commission(ro.DELIVERED, ended_days_ago=900)
    for bad in ("thirty", -5, None, [], 1.5e400):
        _save_settings({"research": {"retention_days": bad}})
        assert ro.retention_days() == 0
        assert ro.apply_retention() == [] and c.dir.is_dir()


def test_retention_runs_where_the_task_journal_retention_runs():
    import inspect
    from agent_friday.services import agent
    src = inspect.getsource(agent)
    at = src.index("tj.apply_retention()")
    assert "research_objects.apply_retention()" in src[at:at + 1200]


def test_the_setting_is_listed_in_the_privacy_map(home):
    from agent_friday.services import privacy_map as pm
    row = next(s for s in pm.stores() if s["key"] == "research")
    assert row["retention_words"] == "Kept until you delete it."
    assert "wiki" in row["holds"]                       # the landed report is named as staying in the wiki
    _days(30)
    pm_rows = {s["key"]: s for s in pm.stores()}
    assert pm_rows["research"]["retention_words"] == "Kept 30 days, then deleted."
    assert any(c.get("label") == "Research retention" for c in pm_rows["research"]["controls"])


def test_the_default_is_listed_and_off():
    from agent_friday.core import DEFAULT_SETTINGS
    assert DEFAULT_SETTINGS["research"] == {"retention_days": 0}
