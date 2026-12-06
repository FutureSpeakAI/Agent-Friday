"""PQC-0: the post-quantum suite registry and versioned envelope headers.

Crypto-agility: every new envelope carries a format version, a suite ID and a key ID inside the
bytes it authenticates, so a future algorithm swap is a registry entry plus a reader, never a
rewrite. Unknown or refused IDs fail closed. On a tree without the module each test fails at the
fixture with that reason.
"""
from __future__ import annotations

import json
from pathlib import Path

import pytest

VECTORS = Path(__file__).resolve().parents[1] / "fixtures" / "pqc" / "header_vectors.json"


@pytest.fixture
def suites():
    try:
        from agent_friday.security.pqc import suites as s
    except ImportError:
        pytest.fail("no PQC suite registry (agent_friday.security.pqc.suites)")
    return s


@pytest.fixture
def env():
    try:
        from agent_friday.security.pqc import envelope as e
    except ImportError:
        pytest.fail("no PQC envelope headers (agent_friday.security.pqc.envelope)")
    return e


# ── registry ────────────────────────────────────────────────────────────────

def test_each_kind_has_exactly_one_suite_to_write(suites):
    for kind in suites.KINDS:
        preferred = [x for x in suites.REGISTRY.values() if x.kind == kind and x.status == suites.PREFERRED]
        assert len(preferred) == 1, (kind, preferred)
        assert suites.write_suite(kind) is preferred[0]


def test_key_exchange_and_sealing_write_the_hybrid(suites):
    assert suites.write_suite("kex").id == "x25519mlkem768"
    assert suites.write_suite("kem").id == "hpke-mlkem768x25519-hkdfsha256-chacha20poly1305"
    assert suites.write_suite("sig").id == "mldsa65+ed25519"


def test_every_id_is_lowercase_and_stable(suites):
    for sid, s in suites.REGISTRY.items():
        assert sid == s.id and sid == sid.lower() and " " not in sid
        assert s.kind in suites.KINDS
        assert s.status in suites.STATUSES


def test_an_unknown_id_fails_closed(suites):
    with pytest.raises(suites.UnknownSuite):
        suites.get("x25519kyber768draft00")
    with pytest.raises(suites.UnknownSuite):
        suites.check_read("sig", "")


def test_a_suite_of_another_kind_is_refused(suites):
    with pytest.raises(suites.UnknownSuite):
        suites.check_read("sig", "aes-256-gcm")


def test_legacy_suites_read_but_never_write(suites):
    legacy = [s for s in suites.REGISTRY.values() if s.status == suites.LEGACY_READ]
    assert legacy, "classical formats in use today must stay readable"
    for s in legacy:
        assert suites.check_read(s.kind, s.id) is s
        with pytest.raises(suites.RefusedSuite):
            suites.check_write(s.kind, s.id)


def test_a_refused_suite_neither_reads_nor_writes(suites, monkeypatch):
    s = suites.Suite("test-refused", "mac", suites.REFUSED, ("x",))
    monkeypatch.setitem(suites.REGISTRY, s.id, s)
    with pytest.raises(suites.RefusedSuite):
        suites.check_read("mac", s.id)
    with pytest.raises(suites.RefusedSuite):
        suites.check_write("mac", s.id)


def test_hybrid_signature_suites_name_both_halves(suites):
    for s in suites.REGISTRY.values():
        if s.kind == "sig" and "+" in s.id:
            assert s.components == tuple(s.id.split("+")), s


# ── envelope headers ────────────────────────────────────────────────────────

def test_header_round_trips_through_its_dict(env):
    h = env.Header(purpose="friday-test", suite="mldsa65+ed25519", kid="dev-1")
    assert env.parse_header(env.to_dict(h), kind="sig", purpose="friday-test") == h


def test_header_bytes_match_the_shared_vectors(env):
    """Same vectors the Kotlin mirror must reproduce (golden, cross-language)."""
    vectors = json.loads(VECTORS.read_text(encoding="utf-8"))
    assert vectors, "no vectors"
    for v in vectors:
        h = env.Header(purpose=v["purpose"], suite=v["suite"], kid=v["kid"], v=v["v"])
        assert env.header_bytes(h).hex() == v["hex"], v


def test_header_bytes_are_unambiguous(env):
    a = env.header_bytes(env.Header(purpose="ab", suite="mldsa65+ed25519", kid="c"))
    b = env.header_bytes(env.Header(purpose="a", suite="mldsa65+ed25519", kid="bc"))
    assert a != b


@pytest.mark.parametrize("bad", [
    {"suite": "mldsa65+ed25519", "kid": "k"},                      # no version
    {"v": 2, "suite": "mldsa65+ed25519", "kid": "k"},              # unsupported version
    {"v": "1", "suite": "mldsa65+ed25519", "kid": "k"},            # version as text
    {"v": True, "suite": "mldsa65+ed25519", "kid": "k"},           # bool is not a version
    {"v": 1, "kid": "k"},                                          # no suite
    {"v": 1, "suite": "mldsa65+ed25519"},                          # no key id
    {"v": 1, "suite": "mldsa65+ed25519", "kid": ""},               # empty key id
    {"v": 1, "suite": "mldsa65+ed25519", "kid": "k|x"},            # separator in key id
    {"v": 1, "suite": "mldsa65+ed25519", "kid": "k" * 65},         # too long
    {"v": 1, "suite": "x25519kyber768draft00", "kid": "k"},        # pre-standard / unknown
    {"v": 1, "suite": "aes-256-gcm", "kid": "k"},                  # wrong kind
    {"v": 1, "suite": "mldsa65+ed25519", "kid": "k", "alg": "none"},  # unknown field
    ["v", 1],                                                      # not an object
])
def test_bad_headers_fail_closed(env, bad):
    with pytest.raises(env.BadHeader):
        env.parse_header(bad, kind="sig", purpose="friday-test")


def test_purpose_is_bound(env):
    h = env.Header(purpose="friday-a", suite="mldsa65+ed25519", kid="k")
    assert env.header_bytes(h) != env.header_bytes(env.Header(purpose="friday-b", suite="mldsa65+ed25519", kid="k"))
    with pytest.raises(env.BadHeader):
        env.Header(purpose="bad purpose!", suite="mldsa65+ed25519", kid="k")
