"""The suite registry: every algorithm choice Friday may read or write, by a stable ID.

Writers ask `write_suite(kind)` (exactly one PREFERRED per kind) and never pass algorithm names
around. Readers ask `check_read(kind, id)`, which fails closed on an unknown, wrong-kind or refused
ID. A suite moves PREFERRED -> ACCEPTED -> LEGACY_READ -> REFUSED in separate changes: readers ship
before writers, and a suite is never dropped from readers in the same change that stops writing it.
"""
from __future__ import annotations

from dataclasses import dataclass

KINDS = ("kex", "kem", "sig", "aead", "mac")

PREFERRED = "preferred"      # what writers use (one per kind)
ACCEPTED = "accepted"        # still written by some peers (e.g. Android before ML-DSA), still read
LEGACY_READ = "legacy_read"  # read only, so data and peers made before the migration keep working
REFUSED = "refused"          # neither read nor written
STATUSES = (PREFERRED, ACCEPTED, LEGACY_READ, REFUSED)


class UnknownSuite(ValueError):
    """An ID that is not in the registry, or not of the kind asked for. Fail closed."""


class RefusedSuite(ValueError):
    """A known ID that the current policy does not allow for this use."""


@dataclass(frozen=True)
class Suite:
    id: str
    kind: str
    status: str
    components: tuple
    note: str = ""


_ALL = (
    # Key exchange inside TLS (IANA group names, lower-cased).
    Suite("x25519mlkem768", "kex", PREFERRED, ("x25519", "mlkem768"), "TLS 1.3 hybrid group 0x11EC"),
    Suite("x25519", "kex", ACCEPTED, ("x25519",), "classical; until the owner's cutoff (D1)"),
    # Sealing to a recipient's public key (app level, where there is no TLS).
    Suite("hpke-mlkem768x25519-hkdfsha256-chacha20poly1305", "kem", PREFERRED,
          ("mlkem768x25519", "hkdf-sha256", "chacha20-poly1305"), "HPKE base mode, pyca hpke"),
    Suite("x25519-hkdfsha256-chacha20poly1305", "kem", LEGACY_READ,
          ("x25519", "hkdf-sha256", "chacha20-poly1305"), "federation v1 / Laya staging today"),
    # Signatures. A '+' suite is hybrid: every component must verify.
    Suite("mldsa65+ed25519", "sig", PREFERRED, ("mldsa65", "ed25519")),
    Suite("mldsa65+ecdsa-p256", "sig", ACCEPTED, ("mldsa65", "ecdsa-p256"), "Android Keystore classical half"),
    Suite("ed25519", "sig", LEGACY_READ, ("ed25519",), "attestation, minisign, peer wire today"),
    Suite("ecdsa-p256", "sig", LEGACY_READ, ("ecdsa-p256",), "device pairing, sessions, approvals today"),
    # Symmetric: already quantum-safe; labelled so stored formats can say what they are.
    Suite("aes-256-gcm", "aead", PREFERRED, ("aes-256-gcm",)),
    Suite("chacha20-poly1305", "aead", ACCEPTED, ("chacha20-poly1305",)),
    Suite("hmac-sha256", "mac", PREFERRED, ("hmac-sha256",)),
)

REGISTRY = {s.id: s for s in _ALL}


def get(suite_id) -> Suite:
    s = REGISTRY.get(suite_id) if isinstance(suite_id, str) else None
    if s is None:
        raise UnknownSuite("unknown suite %r" % (suite_id,))
    return s


def _of_kind(kind: str, suite_id) -> Suite:
    if kind not in KINDS:
        raise UnknownSuite("unknown kind %r" % (kind,))
    s = get(suite_id)
    if s.kind != kind:
        raise UnknownSuite("suite %r is a %s suite, not %s" % (s.id, s.kind, kind))
    return s


def check_read(kind: str, suite_id) -> Suite:
    """The suite, if data or a peer using it may be read/verified now."""
    s = _of_kind(kind, suite_id)
    if s.status == REFUSED:
        raise RefusedSuite("suite %r is refused" % s.id)
    return s


def check_write(kind: str, suite_id) -> Suite:
    """The suite, if something may still be written with it (PREFERRED or ACCEPTED)."""
    s = _of_kind(kind, suite_id)
    if s.status not in (PREFERRED, ACCEPTED):
        raise RefusedSuite("suite %r may not be written (%s)" % (s.id, s.status))
    return s


def write_suite(kind: str) -> Suite:
    """The one suite writers of this kind use."""
    found = [s for s in REGISTRY.values() if s.kind == kind and s.status == PREFERRED]
    if len(found) != 1:
        raise UnknownSuite("no single preferred suite for %r" % (kind,))
    return found[0]
