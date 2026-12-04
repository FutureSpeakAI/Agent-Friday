"""The vault re-locks when it is not used, and re-opening it takes a device unlock (NS-26.6-3; Stephen 2026-12-02 20:00).

Stephen's yes: the vault re-locks after 15 idle minutes, the recommended default the owner can change; re-opening it
takes a device unlock (PIN or biometric through the existing approval path, never fingerprint-only on its own
policy); Friday says plainly when the vault has re-locked.

So (services/vault_lock): a privileged vault read (the owner's encrypted files: agent._vault_read_text, an
encrypted wiki page) touches the vault; after the idle minutes with no read the vault is locked. A read of a locked
vault is refused in plain words, an encrypted wiki page reads as locked, Friday says once that it locked, and one
"Open the vault" card is raised. Only an approval from a paired device whose approval key asks for the device's own
unlock on every use (unlock "device": a biometric, else its PIN) opens it: not a fingerprint-only key, not a press on
the PC, not a spoken or typed yes. 0 minutes means it never re-locks.
"""
import time

import pytest

from agent_friday.services import approvals
from tests.unit.phone_fakes import phone_home  # noqa: F401


@pytest.fixture
def vl(monkeypatch):
    from agent_friday.services import vault_lock
    monkeypatch.setenv("FRIDAY_VAULT_RELOCK_TESTS", "1")
    clock = {"t": 1_000_000.0}
    monkeypatch.setattr(vault_lock, "_now", lambda: clock["t"])
    said = []
    monkeypatch.setattr(vault_lock, "_say", lambda title, body: said.append((title, body)))
    settings = {"vault_relock_minutes": 15}
    monkeypatch.setattr(vault_lock, "_settings", lambda: dict(settings))
    vault_lock._reset_for_tests()
    vault_lock.clock, vault_lock.said, vault_lock.settings_box = clock, said, settings
    yield vault_lock
    # The vault's state is process-wide: a lock made here must not reach the tests after this one (#1227 CI).
    vault_lock._reset_for_tests()


def _later(vl, minutes):
    vl.clock["t"] += minutes * 60


def test_the_default_is_15_minutes_and_marked_recommended(vl):
    import agent_friday.core as core
    assert core.DEFAULT_SETTINGS["vault_relock_minutes"] == 15
    assert vl.DEFAULT_MINUTES == vl.RECOMMENDED_MINUTES == 15
    st = vl.status()
    assert st["minutes"] == 15 and st["recommended"] == 15 and st["locked"] is False


def test_a_read_within_the_idle_minutes_keeps_it_open(vl):
    vl.check_open("a finance file")
    _later(vl, 14)
    vl.check_open("a finance file")
    _later(vl, 14)
    vl.check_open("a finance file")
    assert vl.status()["locked"] is False


def test_after_15_idle_minutes_a_read_is_refused_in_plain_words(vl):
    vl.check_open("a finance file")
    _later(vl, 16)
    with pytest.raises(vl.VaultLocked) as e:
        vl.check_open("a finance file")
    msg = str(e.value)
    assert "locked" in msg and "15 minutes" in msg and "phone" in msg
    assert vl.status()["locked"] is True


def test_friday_says_once_that_it_re_locked_and_raises_one_card(vl, phone_home):  # noqa: F811
    _later(vl, 20)
    for _ in range(3):
        with pytest.raises(vl.VaultLocked):
            vl.check_open("x")
    assert len(vl.said) == 1 and "locked" in vl.said[0][0].lower()
    cards = [c for c in approvals.list_approvals(kind=vl.KIND) if c.get("status") == "pending"]
    assert len(cards) == 1


def test_the_owner_can_change_it_and_0_means_it_never_relocks(vl):
    vl.settings_box["vault_relock_minutes"] = 60
    _later(vl, 59)
    vl.check_open("x")
    vl.settings_box["vault_relock_minutes"] = 0
    _later(vl, 600)
    vl.check_open("x")
    assert vl.status()["locked"] is False and vl.status()["minutes"] == 0


def _device(monkeypatch, *, unlock, biometric):
    from agent_friday.services import device_pairing
    dev = {"id": "dev-phone", "kind": "phone", "approval_spki": "AAAA", "approval_biometric": biometric,
           "approval_unlock": unlock}
    monkeypatch.setattr(device_pairing, "get_device", lambda device_id: dict(dev) if device_id == "dev-phone" else None)
    return "device:dev-phone"


def _locked_card(vl):
    _later(vl, 20)
    with pytest.raises(vl.VaultLocked):
        vl.check_open("x")
    return [c for c in approvals.list_approvals(kind=vl.KIND) if c.get("status") == "pending"][0]


def test_a_device_unlock_approval_reopens_it(vl, phone_home, monkeypatch):  # noqa: F811
    card = _locked_card(vl)
    label = _device(monkeypatch, unlock="device", biometric=False)
    rec, won = approvals.decide_with_outcome(card["approval_id"], "approve", decided_by=label)
    assert rec["status"] == "approved"
    assert vl.status()["locked"] is False
    vl.check_open("x")


def test_a_fingerprint_only_key_cannot_reopen_it(vl, phone_home, monkeypatch):  # noqa: F811
    card = _locked_card(vl)
    label = _device(monkeypatch, unlock=None, biometric=True)
    rec, _ = approvals.decide_with_outcome(card["approval_id"], "approve", decided_by=label)
    assert rec["status"] == "pending" and vl.status()["locked"] is True
    assert "unlock" in approvals.refusal_for(card["approval_id"], "approve", label)


@pytest.mark.parametrize("by", ["owner:ui", "owner:/voice/", "owner", "owner:sms"])
def test_no_pc_press_voice_or_typed_yes_reopens_it(vl, phone_home, monkeypatch, by):  # noqa: F811
    monkeypatch.setattr(approvals, "_press_granted", lambda approval_id=None: True)
    card = _locked_card(vl)
    rec, _ = approvals.decide_with_outcome(card["approval_id"], "approve", decided_by=by)
    assert rec["status"] == "pending" and vl.status()["locked"] is True


def test_a_locked_vault_refuses_the_encrypted_file_read(vl, tmp_path, monkeypatch):
    from agent_friday.services import agent
    from agent_friday.privacy import vault_crypto as vc
    key = b"k" * 32
    monkeypatch.setattr(agent, "_get_vault_key", lambda: key)
    p = tmp_path / "portfolio.json"
    p.write_bytes(vc.encrypt(b'{"positions": []}', key))
    assert agent._vault_read_text(p) == '{"positions": []}'
    _later(vl, 20)
    with pytest.raises(vl.VaultLocked):
        agent._vault_read_text(p)
    plain = tmp_path / "plain.json"
    plain.write_text("{}", encoding="utf-8")
    assert agent._vault_read_text(plain) == "{}", "a plain file is not the vault"


def test_a_locked_vault_reads_an_encrypted_wiki_page_as_locked(vl, tmp_path, monkeypatch):
    from agent_friday.services import agent, wiki_engine
    from agent_friday.privacy import vault_crypto as vc
    key = b"k" * 32
    monkeypatch.setattr(agent, "_get_vault_key", lambda: key)
    p = tmp_path / "health.md"
    p.write_bytes(vc.encrypt(b"# Health\n\nprivate", key))
    assert "private" in wiki_engine.wiki_read_text(p)
    _later(vl, 20)
    assert wiki_engine.wiki_read_text(p) == wiki_engine.VAULT_LOCKED_PLACEHOLDER


def test_the_vault_status_says_it_relocked(vl, client=None):
    _later(vl, 20)
    with pytest.raises(vl.VaultLocked):
        vl.check_open("x")
    st = vl.status()
    assert st["locked"] is True and "phone" in st["say"]


def test_the_setting_has_a_row_in_both_ui_files():
    from pathlib import Path
    root = Path(__file__).resolve().parents[2]
    for f in ("ui_parts/app.html", "index.html"):
        text = (root / f).read_text(encoding="utf-8")
        assert "vault_relock_minutes" in text and "15 minutes (recommended)" in text, f


def test_the_suite_never_relocks_by_the_clock_unless_a_test_asks(monkeypatch):
    """One long gate process must not refuse a vault read because another test read the vault long before."""
    from agent_friday.services import vault_lock
    monkeypatch.delenv("FRIDAY_VAULT_RELOCK_TESTS", raising=False)
    assert vault_lock.minutes() == 0


# -- MOBILE-PARITY FAIL at 4dfa3da59: lock the key, not two readers; "Never" never opens a locked vault --------------

KEY = b"k" * 32


@pytest.fixture
def keyed(monkeypatch):
    from agent_friday.services import agent
    monkeypatch.setattr(agent, "_get_vault_key", lambda: KEY)
    return KEY


def _lock(vl):
    _later(vl, 20)
    assert vl.is_locked()


def test_the_library_vault_shelf_is_not_read_while_locked(vl, keyed):
    from agent_friday.services.library import shelf
    from agent_friday.services.library.store import VaultLocked as ShelfLocked
    seal, unseal = shelf.make_sealer(keyed)
    blob = seal("a private document")
    assert unseal(blob) == "a private document"
    _lock(vl)
    with pytest.raises(ShelfLocked):
        unseal(blob)


def test_laya_personal_store_has_no_key_while_locked(vl, keyed, monkeypatch):
    from agent_friday.services import laya_personal_store as lps
    monkeypatch.setattr(lps, "_key_provider", None, raising=False)
    assert lps.vault_key() == keyed
    _lock(vl)
    assert lps.vault_key() is None and lps.vault_open() is False


def test_the_sent_text_store_has_no_key_while_locked(vl, keyed):
    from agent_friday.services import sent_text_store as sts
    assert sts._vault_key(derive=True) == keyed
    _lock(vl)
    assert sts._vault_key(derive=True) is None


def test_the_graphs_wiki_reader_reads_encrypted_pages_as_locked(vl, keyed):
    from agent_friday.services.knowledge_graph import wiki_graph
    assert wiki_graph._vault_state() is not None
    _lock(vl)
    assert wiki_graph._vault_state() is None


def test_every_vault_key_caller_is_gated_or_named_infrastructure(vl):
    """A new reader of the vault key cannot appear without the lock: each call site is gated or named, with why."""
    import ast
    from pathlib import Path
    root = Path(__file__).resolve().parents[2] / "src" / "agent_friday"
    found = set()
    for p in root.rglob("*.py"):
        tree = ast.parse(p.read_text(encoding="utf-8-sig"))
        for fn in ast.walk(tree):
            if isinstance(fn, (ast.FunctionDef, ast.AsyncFunctionDef)):
                for node in ast.walk(fn):
                    if isinstance(node, ast.Call):
                        name = node.func.attr if isinstance(node.func, ast.Attribute) else getattr(node.func, "id", "")
                        if name == "_get_vault_key":
                            found.add("%s:%s" % (p.relative_to(root).as_posix(), fn.name))
    named = set(vl.GATED_KEY_READERS) | set(vl.INFRASTRUCTURE_KEY_USERS)
    assert found - named == set(), "a vault key caller is neither gated nor named: %s" % sorted(found - named)
    assert all(vl.INFRASTRUCTURE_KEY_USERS.values()), "each infrastructure use says why"


@pytest.mark.parametrize("minutes", [0, 60, 240])
def test_choosing_never_or_longer_does_not_open_a_locked_vault(vl, minutes):
    _lock(vl)
    vl.settings_box["vault_relock_minutes"] = minutes
    with pytest.raises(vl.VaultLocked):
        vl.check_open("x")
    assert vl.status()["locked"] is True


def test_never_still_stops_future_locking(vl):
    vl.settings_box["vault_relock_minutes"] = 0
    _later(vl, 600)
    vl.check_open("x")


# -- the #1215 critic's two notes ----------------------------------------------------------------------------------

def test_the_credential_store_is_named_infrastructure():
    """It keeps its own copy of the key rather than calling agent._get_vault_key, so the walk does not find it; it is
    named anyway, with why, so the map of who holds the key is complete."""
    from agent_friday.services import vault_lock as vl
    names = [k for k in vl.INFRASTRUCTURE_KEY_USERS if k.startswith("services/credential_store.py")]
    assert names and "credential" in vl.INFRASTRUCTURE_KEY_USERS[names[0]].lower()


def test_the_server_refuses_the_test_flag_on_the_owners_own_home(tmp_path):
    """FRIDAY_TESTING=1 switches the vault's idle lock off (and much else): Friday never runs with it on the owner's
    own home. A scratch server on a throwaway FRIDAY_HOME (the app specs' webServer, tests/app/target.js) still may."""
    from pathlib import Path
    from agent_friday.services import vault_lock as vl
    real = Path.home() / ".friday"
    why = vl.testing_flag_refusal({"FRIDAY_TESTING": "1"}, modules={}, real_home=real)
    assert why and "FRIDAY_TESTING" in why
    assert vl.testing_flag_refusal({"FRIDAY_TESTING": "1", "FRIDAY_HOME": str(real)}, modules={}, real_home=real)
    assert vl.testing_flag_refusal({"FRIDAY_TESTING": "1", "FRIDAY_HOME": str(tmp_path)}, modules={},
                                   real_home=real) is None, "a scratch server on a throwaway home"
    assert vl.testing_flag_refusal({"FRIDAY_TESTING": "1"}, modules={"pytest": object()}, real_home=real) is None
    assert vl.testing_flag_refusal({}, modules={}, real_home=real) is None


def test_the_server_checks_the_test_flag_before_anything_else():
    from pathlib import Path
    src = (Path(__file__).resolve().parents[2] / "src" / "agent_friday" / "server.py").read_text(encoding="utf-8")
    main = src[src.index("if __name__ == '__main__':\n    # Make stdout/stderr encoding-safe"):]
    assert "testing_flag_refusal(" in main
    assert main.index("testing_flag_refusal(") < main.index("_acquire_single_instance_lock()")


# -- NS-26.6-1: the owner locks the vault now (opening stays the device-unlock card) -------------------------------

def test_the_owner_can_lock_it_now(vl):
    vl.check_open("x")
    vl.lock_now("owner:page")
    assert vl.status()["locked"] is True
    with pytest.raises(vl.VaultLocked) as e:
        vl.check_open("x")
    assert "You locked the vault" in str(e.value) and "phone" in str(e.value)
    assert "You locked the vault" in vl.status()["say"]


def test_a_lock_the_owner_made_is_not_announced_but_its_card_comes_up(vl, phone_home):  # noqa: F811
    vl.lock_now("owner:page")
    with pytest.raises(vl.VaultLocked):
        vl.check_open("x")
    assert vl.said == [], "the owner knows they locked it"
    assert [c for c in approvals.list_approvals(kind=vl.KIND) if c.get("status") == "pending"]


def test_only_the_device_unlock_opens_a_vault_the_owner_locked(vl, phone_home, monkeypatch):  # noqa: F811
    vl.lock_now("owner:page")
    vl.settings_box["vault_relock_minutes"] = 0
    with pytest.raises(vl.VaultLocked):
        vl.check_open("x")
    card = [c for c in approvals.list_approvals(kind=vl.KIND) if c.get("status") == "pending"][0]
    label = _device(monkeypatch, unlock="device", biometric=False)
    approvals.decide_with_outcome(card["approval_id"], "approve", decided_by=label)
    vl.check_open("x")


def test_by_voice_lock_is_at_once_and_open_points_to_the_phone(vl, monkeypatch):
    from agent_friday.services import setting_proposals as sp
    said = sp.tool({"path": "settings.privacy.vault", "value": "lock"})
    assert said.startswith("VAULT_LOCKED") and vl.status()["locked"] is True
    said = sp.tool({"path": "settings.privacy.vault", "value": "open"})
    assert said.startswith("SETTING_FAIL") and "phone" in said and vl.status()["locked"] is True
    assert sp.tool({"path": "settings.privacy.vault"}).startswith("VAULT:")


def test_the_settings_page_has_lock_now_in_both_ui_files():
    from pathlib import Path
    root = Path(__file__).resolve().parents[2]
    for f in ("ui_parts/app.html", "index.html"):
        text = (root / f).read_text(encoding="utf-8")
        assert "/api/vault/lock" in text and "Lock the vault now" in text, f


def test_no_test_here_leaves_the_vault_locked_for_the_tests_after_it():
    """CI on #1227: a lock made by the tests above outlived them (the vault module's state is process-wide), and later
    files found the vault locked. Runs last in this file, without the fixture."""
    from agent_friday.services import vault_lock
    assert vault_lock.is_locked() is False
