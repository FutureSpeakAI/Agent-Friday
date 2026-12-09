"""Hybrid signatures: ML-DSA-65 + Ed25519, and BOTH must verify.

The signed bytes are `envelope.header_bytes(purpose, v, suite, kid) + message` for both halves, and
ML-DSA also gets the purpose as its FIPS 204 context string. So neither half can be lifted out and
replayed as a classical-only signature, under another suite, purpose or key ID.

Wire form: {"v": 1, "suite": "mldsa65+ed25519", "kid": "...", "sigs": {"mldsa65": b64, "ed25519": b64}}
"""
from __future__ import annotations

import base64
import binascii
from dataclasses import dataclass

from cryptography.exceptions import InvalidSignature as _CryptoInvalid
from cryptography.hazmat.primitives.asymmetric import ed25519, mldsa

from . import envelope

SUITE = "mldsa65+ed25519"
HALVES = ("mldsa65", "ed25519")


class InvalidSignature(Exception):
    """Any reason a hybrid signature is not accepted. Callers treat every one the same way."""


@dataclass(frozen=True)
class HybridPublicKey:
    kid: str
    mldsa65: mldsa.MLDSA65PublicKey
    ed25519: ed25519.Ed25519PublicKey

    def to_dict(self) -> dict:
        return {"kid": self.kid, "suite": SUITE,
                "mldsa65": base64.b64encode(self.mldsa65.public_bytes_raw()).decode(),
                "ed25519": base64.b64encode(self.ed25519.public_bytes_raw()).decode()}

    @classmethod
    def from_dict(cls, d: dict) -> "HybridPublicKey":
        if not isinstance(d, dict) or d.get("suite") != SUITE:
            raise ValueError("not a %s public key" % SUITE)
        return cls(kid=d["kid"],
                   mldsa65=mldsa.MLDSA65PublicKey.from_public_bytes(base64.b64decode(d["mldsa65"], validate=True)),
                   ed25519=ed25519.Ed25519PublicKey.from_public_bytes(base64.b64decode(d["ed25519"], validate=True)))


@dataclass(frozen=True)
class HybridSigningKey:
    kid: str
    mldsa65: mldsa.MLDSA65PrivateKey
    ed25519: ed25519.Ed25519PrivateKey

    @classmethod
    def generate(cls, kid: str) -> "HybridSigningKey":
        envelope.Header(purpose="keygen", suite=SUITE, kid=kid)      # validates the key id
        return cls(kid, mldsa.MLDSA65PrivateKey.generate(), ed25519.Ed25519PrivateKey.generate())

    def public(self) -> HybridPublicKey:
        return HybridPublicKey(self.kid, self.mldsa65.public_key(), self.ed25519.public_key())


def _signed_bytes(h: envelope.Header, message: bytes) -> bytes:
    return envelope.header_bytes(h) + bytes(message)


def sign(key: HybridSigningKey, purpose: str, message: bytes) -> dict:
    h = envelope.Header(purpose=purpose, suite=SUITE, kid=key.kid)
    data = _signed_bytes(h, message)
    return {**envelope.to_dict(h), "sigs": {
        "mldsa65": base64.b64encode(key.mldsa65.sign(data, context=purpose.encode())).decode(),
        "ed25519": base64.b64encode(key.ed25519.sign(data)).decode(),
    }}


def _b64(v) -> bytes:
    if not isinstance(v, str) or not v:
        raise InvalidSignature("missing signature half")
    try:
        return base64.b64decode(v, validate=True)
    except (binascii.Error, ValueError):
        raise InvalidSignature("signature half is not base64") from None


def verify(pub: HybridPublicKey, purpose: str, message: bytes, env) -> None:
    """Return None only if the header is valid for `purpose`, the key ID matches `pub`, and BOTH
    halves verify. Raise InvalidSignature otherwise."""
    if not isinstance(env, dict) or not isinstance(env.get("sigs"), dict):
        raise InvalidSignature("not a hybrid signature")
    sigs = env["sigs"]
    if set(sigs) != set(HALVES):
        raise InvalidSignature("hybrid signature must carry exactly %s" % (HALVES,))
    try:
        h = envelope.parse_header({k: env.get(k) for k in envelope.FIELDS if k in env},
                                  kind="sig", purpose=purpose)
    except envelope.BadHeader as e:
        raise InvalidSignature(str(e)) from None
    if h.suite != SUITE:
        raise InvalidSignature("suite %r is not %s" % (h.suite, SUITE))
    if h.kid != pub.kid:
        raise InvalidSignature("key id does not match")
    data = _signed_bytes(h, message)
    ml, ed = _b64(sigs["mldsa65"]), _b64(sigs["ed25519"])
    try:
        pub.mldsa65.verify(ml, data, context=purpose.encode())
        pub.ed25519.verify(ed, data)
    except _CryptoInvalid:
        raise InvalidSignature("a signature half does not verify") from None
