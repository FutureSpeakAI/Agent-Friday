"""Complete your sovereignty setup, for installs that predate the newer first run (NS-37.9-2, NS-37.9-7).

Each step reports the real state from the module that owns it. The recovery key says it is not available yet. The
autonomy review shows what runs without asking, and every mark needs the owner's press on this PC. A skipped step
waits in the checklist.
"""
import pytest

from agent_friday.services import sovereignty_setup as ss


@pytest.fixture(autouse=True)
def _home(tmp_path, monkeypatch):
    monkeypatch.setattr(ss, "FRIDAY_DIR", tmp_path, raising=False)
    return tmp_path


def _readers(**over):
    base = {
        "encryption": lambda: {"state": "to_do", "count": 3, "detail": "3 vault files"},
        "recovery_key": ss._recovery_key,
        "connectors": lambda: {"state": "to_do", "connected": ["Gmail"], "detail": "Connected: Gmail."},
        "autonomy": lambda: {"state": "to_do", "on_its_own": ["read", "draft"], "detail": "..."},
        "backup": lambda: {"state": "to_do", "detail": "No scheduled backup."},
        "first_goal": lambda: {"state": "done", "detail": "1 goal set."},
    }
    base.update(over)
    return base


def _by_id(view):
    return {s["id"]: s for s in view["steps"]}


def test_existing_install_gets_the_flow_and_fresh_install_does_not():
    assert ss.applies(fresh=False) is True
    assert ss.applies(fresh=True) is False
    assert ss.view(fresh=True, readers=_readers()) == {"applies": False, "steps": [], "waiting": 0}
    v = ss.view(fresh=False, readers=_readers())
    assert v["applies"] and [s["id"] for s in v["steps"]] == list(ss.STEP_ORDER)


def test_applies_reads_the_fresh_install_flag(monkeypatch):
    from agent_friday import core
    monkeypatch.setattr(core, "_FRESH_INSTALL", False, raising=False)
    assert ss.applies() is True
    monkeypatch.setattr(core, "_FRESH_INSTALL", True, raising=False)
    assert ss.applies() is False


def test_each_step_reports_real_state(monkeypatch, tmp_path):
    from agent_friday.privacy import vault_rekey
    from agent_friday.services import backup_schedule, goals, setup_connections
    monkeypatch.setattr(vault_rekey, "encrypted_files", lambda root=None: [tmp_path / "a", tmp_path / "b"])
    monkeypatch.setattr(setup_connections, "connected_labels", lambda: ["Gmail", "GitHub"])
    monkeypatch.setattr(backup_schedule, "public_state", lambda home=None: {"enabled": True, "every": "weekly"})
    monkeypatch.setattr(goals, "list_goals", lambda status=None: [])
    st = _by_id(ss.view(fresh=False))
    assert st["encryption"]["state"] == "to_do" and st["encryption"]["count"] == 2
    assert st["connectors"]["connected"] == ["Gmail", "GitHub"] and st["connectors"]["state"] == "to_do"
    assert st["backup"]["state"] == "done"
    assert st["first_goal"]["state"] == "to_do"
    # and when the facts change, the states follow them, with no mark involved
    monkeypatch.setattr(vault_rekey, "encrypted_files", lambda root=None: [])
    monkeypatch.setattr(backup_schedule, "public_state", lambda home=None: {"enabled": False})
    monkeypatch.setattr(goals, "list_goals", lambda status=None: [{"id": "g1", "status": "active"}])
    st = _by_id(ss.view(fresh=False))
    assert st["encryption"]["state"] == "done"
    assert st["backup"]["state"] == "to_do"
    assert st["first_goal"]["state"] == "done"


def test_a_step_that_cannot_be_read_says_so_rather_than_done():
    def boom():
        raise OSError("disk")
    st = _by_id(ss.view(fresh=False, readers=_readers(backup=boom)))
    assert st["backup"]["state"] == "unknown" and "OSError" in st["backup"]["detail"]


def test_recovery_key_step_says_not_available():
    st = _by_id(ss.view(fresh=False, readers=_readers()))
    rk = st["recovery_key"]
    assert rk["state"] == "not_available" and "not available yet" in rk["detail"].lower()
    assert rk["can_skip"] is False and rk["can_mark_done"] is False
    with pytest.raises(ss.MarkError):
        ss.mark("recovery_key", "skipped", by="owner:ui")
    with pytest.raises(ss.MarkError):
        ss.mark("recovery_key", "done", by="owner:ui")


def test_the_autonomy_review_shows_what_runs_without_asking(monkeypatch):
    from agent_friday.services import goals
    monkeypatch.setattr(goals, "list_goals", lambda status=None: [
        {"id": "g1", "title": "Inbox zero", "status": "active", "autonomy": {"send": "on_its_own"}},
        {"id": "g2", "title": "Old", "status": "done", "autonomy": {"spend": "on_its_own"}},
        {"id": "g3", "title": "Plain", "status": "active", "autonomy": {}},
    ])
    a = ss._autonomy()
    from agent_friday.services import goal_definition as gd
    assert a["on_its_own"] == [c for c in gd.AUTONOMY_CATEGORIES if gd.DEFAULT_AUTONOMY[c] == "on_its_own"]
    assert a["goals_allowing_more"] == [{"goal": "g1", "title": "Inbox zero", "also": ["send"]}]
    assert "1 goal allows more" in a["detail"]


def test_only_review_steps_can_be_marked_done():
    ss.mark("autonomy", "done", by="owner:ui")
    ss.mark("connectors", "done", by="owner:ui")
    st = _by_id(ss.view(fresh=False, readers=_readers()))
    assert st["autonomy"]["state"] == "done" and st["connectors"]["state"] == "done"
    for step in ("encryption", "backup", "first_goal"):
        with pytest.raises(ss.MarkError):
            ss.mark(step, "done", by="owner:ui")
    with pytest.raises(ss.MarkError):
        ss.mark("nope", "skipped", by="owner:ui")
    with pytest.raises(ss.MarkError):
        ss.mark("backup", "whatever", by="owner:ui")


def test_skipped_steps_wait_in_the_checklist():
    ss.mark("backup", "skipped", by="owner:ui")
    v = ss.view(fresh=False, readers=_readers())
    st = _by_id(v)
    assert st["backup"]["state"] == "skipped"
    # still counted as waiting: encryption, connectors, autonomy, backup (skipped); first goal done; key n/a
    assert v["waiting"] == 4
    # a skip never hides a step that has since been done for real
    st = _by_id(ss.view(fresh=False, readers=_readers(backup=lambda: {"state": "done", "detail": "on"})))
    assert st["backup"]["state"] == "done"
    ss.mark("backup", "clear", by="owner:ui")
    assert _by_id(ss.view(fresh=False, readers=_readers()))["backup"]["state"] == "to_do"


def test_marks_survive_a_restart(tmp_path):
    ss.mark("autonomy", "done", by="owner:ui")
    assert (tmp_path / "sovereignty_setup.json").exists()
    assert ss._marks()["autonomy"]["mark"] == "done"


def test_both_ui_files_show_the_card_in_the_setup_checklist():
    from pathlib import Path
    root = Path(__file__).resolve().parents[2]
    for page in ("index.html", "ui_parts/app.html"):
        html = (root / page).read_text(encoding="utf-8")
        assert "function SovereigntySetupCard()" in html and "/api/sovereignty-setup" in html, page
        assert html.count("SovereigntySetupCard") >= 2, page + ": defined and used in the checklist"
