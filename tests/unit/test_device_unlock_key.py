"""One rule for "this key asks for the device's own unlock" (critic follow-up on #1222 / #1226, MOBILE-PARITY 12-03).

The vault (vault_lock.unlock_refusal), a private workspace (ws_private) and PC folders (pc_files_open, #1222) open
only for an approval key that asks for the device's own unlock on every use (unlock "device": a PIN, or a fingerprint
or face) and is not fingerprint-only. Each held its own copy of that rule; a copy that drifts opens one of them to a
weaker key. device_pairing.device_unlock_key is the one copy, and these tests hold that nobody keeps another.
Synthetic devices only.
"""
import inspect
import pathlib
import re

import pytest

from agent_friday.services import device_pairing, vault_lock
from agent_friday.tv_gateway import ws_private

SPKI = "MFkwEwYHKoZIzj0CAQYIKoZIzj0DAQcDQgAE" + "A" * 52


def dev(biometric, unlock, spki=SPKI):
    return {"id": "synthetic-phone", "approval_spki": spki, "approval_biometric": biometric, "approval_unlock": unlock}


@pytest.mark.parametrize("d, opens", [
    (dev(False, "device"), True),
    (dev(True, None), False),          # fingerprint only
    (dev(False, None), False),         # asks for nothing
    (dev(True, "device"), False),      # names the device unlock, but fingerprint-only
    (dev(False, "pin"), False),        # an unlock that is not the device's own
    (dev(False, "device", spki=None), False),  # no active key
    (None, False),
])
def test_only_a_key_that_asks_for_the_devices_own_unlock_counts(d, opens):
    assert device_pairing.device_unlock_key(d) is opens


def test_the_rule_reads_the_active_key(monkeypatch):
    monkeypatch.setattr(device_pairing, "approval_key", lambda d: device_pairing.ApprovalKey(SPKI, False, False, None))
    assert device_pairing.device_unlock_key(dev(False, "device")) is False


def test_a_private_workspace_uses_the_one_rule():
    assert ws_private.device_unlock_key is device_pairing.device_unlock_key


def test_the_vault_uses_the_one_rule():
    src = inspect.getsource(vault_lock.unlock_refusal)
    assert "device_pairing.device_unlock_key(" in src
    assert ".biometric" not in src and "DEVICE_UNLOCK" not in src


def test_no_other_module_keeps_its_own_copy():
    """Only device_pairing compares a key's unlock with DEVICE_UNLOCK to decide whether it opens something. Enrolment
    (what a key *is*: pc_approve, pairing, device_pairing's own staging) is not a copy of the rule."""
    root = pathlib.Path(device_pairing.__file__).resolve().parents[1]
    copy = re.compile(r"\.unlock\s*(==|!=)\s*device_pairing\.DEVICE_UNLOCK")
    found = [str(p.relative_to(root)) for p in root.rglob("*.py") if copy.search(p.read_text(encoding="utf-8"))]
    assert found == []
