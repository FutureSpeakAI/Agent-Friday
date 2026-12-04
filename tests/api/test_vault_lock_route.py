"""POST /api/vault/lock (NS-26.6-1): the owner locks the vault now; /api/vault/status says so."""
from agent_friday.services import vault_lock


def test_lock_now_route(client, monkeypatch):
    monkeypatch.setenv("FRIDAY_VAULT_RELOCK_TESTS", "1")
    vault_lock._reset_for_tests()
    try:
        r = client.post("/api/vault/lock")
        assert r.status_code == 200 and r.get_json()["locked"] is True
        st = client.get("/api/vault/status").get_json()
        assert st["relock"]["locked"] is True and "You locked the vault" in st["relock"]["say"]
    finally:
        vault_lock._reset_for_tests()
