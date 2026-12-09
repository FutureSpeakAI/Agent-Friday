"""PQC-0 ratchet: new crypto goes through agent_friday/security/pqc/.

The files that import `cryptography` or `nacl` directly today are listed in
tests/fixtures/pqc/crypto_import_sites.txt. That list may shrink (a site moved behind the module)
but must not grow: a new direct import fails here. To shrink it, delete the line in the same change.
"""
from __future__ import annotations

import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
SRC = ROOT / "src" / "agent_friday"
BASELINE = ROOT / "tests" / "fixtures" / "pqc" / "crypto_import_sites.txt"
ALLOWED_PREFIX = "src/agent_friday/security/pqc/"
_IMPORT = re.compile(r"^\s*(?:from|import)\s+(?:cryptography|nacl)(?:\.|\s|$)", re.M)


def _sites() -> set:
    out = set()
    for p in SRC.rglob("*.py"):
        rel = p.relative_to(ROOT).as_posix()
        if rel.startswith(ALLOWED_PREFIX):
            continue
        if _IMPORT.search(p.read_text(encoding="utf-8", errors="ignore")):
            out.add(rel)
    return out


def _baseline() -> set:
    lines = BASELINE.read_text(encoding="utf-8").splitlines()
    return {ln.strip() for ln in lines if ln.strip() and not ln.startswith("#")}


def test_no_new_direct_crypto_imports():
    new = sorted(_sites() - _baseline())
    assert not new, ("new direct cryptography/nacl imports; use agent_friday.security.pqc "
                     "(or, if truly needed, add with a reason in review): %s" % new)


def test_the_scan_sees_a_known_site():
    """Guards the regex: if this fails the ratchet would pass vacuously."""
    assert "src/agent_friday/services/federation_transport.py" in _sites()
