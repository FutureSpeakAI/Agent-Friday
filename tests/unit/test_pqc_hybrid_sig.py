"""PQC-0: hybrid ML-DSA-65 + Ed25519 signatures. BOTH halves must verify, never either.

Every key here is generated inside the test (no real or committed keys). On a tree without the
module each test fails at the fixture with that reason.
"""
from __future__ import annotations

import base64

import pytest

PURPOSE = "friday-test-approval"
MSG = b"approve|card-1|nonce-1"


@pytest.fixture
def hy():
    try:
        from agent_friday.security.pqc import hybrid_sig as h
    except ImportError:
        pytest.fail("no hybrid signature helper (agent_friday.security.pqc.hybrid_sig)")
    return h


@pytest.fixture
def key(hy):
    return hy.HybridSigningKey.generate("test-kid-1")


def _flip(b64: str) -> str:
    raw = bytearray(base64.b64decode(b64))
    raw[len(raw) // 2] ^= 0x01
    return base64.b64encode(bytes(raw)).decode()


def test_round_trip(hy, key):
    env = hy.sign(key, PURPOSE, MSG)
    assert env["v"] == 1 and env["suite"] == "mldsa65+ed25519" and env["kid"] == "test-kid-1"
    assert set(env["sigs"]) == {"mldsa65", "ed25519"}
    hy.verify(key.public(), PURPOSE, MSG, env)          # no exception


@pytest.mark.parametrize("half", ["mldsa65", "ed25519"])
def test_a_tampered_half_is_rejected(hy, key, half):
    env = hy.sign(key, PURPOSE, MSG)
    env["sigs"][half] = _flip(env["sigs"][half])
    with pytest.raises(hy.InvalidSignature):
        hy.verify(key.public(), PURPOSE, MSG, env)


@pytest.mark.parametrize("half", ["mldsa65", "ed25519"])
def test_stripping_a_half_is_rejected(hy, key, half):
    env = hy.sign(key, PURPOSE, MSG)
    del env["sigs"][half]
    with pytest.raises(hy.InvalidSignature):
        hy.verify(key.public(), PURPOSE, MSG, env)


def test_an_extra_signature_name_is_rejected(hy, key):
    env = hy.sign(key, PURPOSE, MSG)
    env["sigs"]["rsa"] = env["sigs"]["ed25519"]
    with pytest.raises(hy.InvalidSignature):
        hy.verify(key.public(), PURPOSE, MSG, env)


def test_the_classical_half_alone_does_not_verify_as_plain_ed25519(hy, key):
    """The Ed25519 half signs header||message, so it can't be lifted out and replayed as a bare
    classical signature over the message."""
    from cryptography.exceptions import InvalidSignature as CryptoInvalid
    env = hy.sign(key, PURPOSE, MSG)
    ed_sig = base64.b64decode(env["sigs"]["ed25519"])
    with pytest.raises(CryptoInvalid):
        key.public().ed25519.verify(ed_sig, MSG)


def test_a_suite_swap_is_rejected(hy, key):
    env = hy.sign(key, PURPOSE, MSG)
    env["suite"] = "mldsa65+ecdsa-p256"
    with pytest.raises(hy.InvalidSignature):
        hy.verify(key.public(), PURPOSE, MSG, env)


def test_another_purpose_is_rejected(hy, key):
    env = hy.sign(key, PURPOSE, MSG)
    with pytest.raises(hy.InvalidSignature):
        hy.verify(key.public(), "friday-test-other", MSG, env)


def test_another_message_is_rejected(hy, key):
    env = hy.sign(key, PURPOSE, MSG)
    with pytest.raises(hy.InvalidSignature):
        hy.verify(key.public(), PURPOSE, MSG + b"x", env)


def test_a_wrong_key_is_rejected(hy, key):
    other = hy.HybridSigningKey.generate("test-kid-1")     # same kid, different key
    env = hy.sign(key, PURPOSE, MSG)
    with pytest.raises(hy.InvalidSignature):
        hy.verify(other.public(), PURPOSE, MSG, env)


def test_a_key_id_mismatch_is_rejected(hy, key):
    env = hy.sign(key, PURPOSE, MSG)
    env["kid"] = "test-kid-2"
    with pytest.raises(hy.InvalidSignature):
        hy.verify(key.public(), PURPOSE, MSG, env)


@pytest.mark.parametrize("garbage", [None, "", "not base64 !!", 5])
def test_garbage_signatures_are_rejected(hy, key, garbage):
    env = hy.sign(key, PURPOSE, MSG)
    env["sigs"]["mldsa65"] = garbage
    with pytest.raises(hy.InvalidSignature):
        hy.verify(key.public(), PURPOSE, MSG, env)


def test_sizes_are_what_the_spec_budgets(hy, key):
    env = hy.sign(key, PURPOSE, MSG)
    assert len(base64.b64decode(env["sigs"]["mldsa65"])) == 3309
    assert len(base64.b64decode(env["sigs"]["ed25519"])) == 64


def test_public_keys_round_trip_through_bytes(hy, key):
    pub = key.public()
    again = hy.HybridPublicKey.from_dict(pub.to_dict())
    env = hy.sign(key, PURPOSE, MSG)
    hy.verify(again, PURPOSE, MSG, env)
