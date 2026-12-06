"""Versioned envelope headers: {"v", "suite", "kid"} plus a purpose that never travels.

`header_bytes` is what gets authenticated (AEAD associated data or the prefix of the signed bytes),
so version, suite, key ID and purpose can't be swapped. It is length-prefixed, so no two headers
encode the same way. The Kotlin mirror must reproduce tests/fixtures/pqc/header_vectors.json.
"""
from __future__ import annotations

import re
from dataclasses import dataclass

from . import suites

FORMAT_VERSION = 1
SUPPORTED_VERSIONS = (1,)
MAGIC = b"friday-pqc-hdr"
FIELDS = ("v", "suite", "kid")

_KID = re.compile(r"^[A-Za-z0-9._:-]{1,64}$")
_PURPOSE = re.compile(r"^[a-z0-9][a-z0-9._/-]{0,63}$")


class BadHeader(ValueError):
    """A header that is missing a field, has an extra one, or names something not allowed."""


@dataclass(frozen=True)
class Header:
    purpose: str
    suite: str
    kid: str
    v: int = FORMAT_VERSION

    def __post_init__(self):
        if not isinstance(self.purpose, str) or not _PURPOSE.match(self.purpose):
            raise BadHeader("bad purpose %r" % (self.purpose,))
        if not isinstance(self.kid, str) or not _KID.match(self.kid):
            raise BadHeader("bad key id")
        if type(self.v) is not int or self.v not in SUPPORTED_VERSIONS:
            raise BadHeader("unsupported version %r" % (self.v,))
        if not isinstance(self.suite, str) or not self.suite:
            raise BadHeader("no suite")


def _field(b: bytes) -> bytes:
    if len(b) > 0xFFFF:
        raise BadHeader("field too long")
    return len(b).to_bytes(2, "big") + b


def header_bytes(h: Header) -> bytes:
    return MAGIC + b"".join(_field(x.encode("utf-8")) for x in (h.purpose, str(h.v), h.suite, h.kid))


def to_dict(h: Header) -> dict:
    return {"v": h.v, "suite": h.suite, "kid": h.kid}


def parse_header(d, *, kind: str, purpose: str) -> Header:
    """Validate a received header for `kind` and `purpose`. Fails closed (BadHeader) on anything odd,
    including a suite the registry does not allow reading."""
    if not isinstance(d, dict):
        raise BadHeader("header is not an object")
    if set(d) != set(FIELDS):
        raise BadHeader("header fields must be exactly %s" % (FIELDS,))
    try:
        suites.check_read(kind, d["suite"])
    except (suites.UnknownSuite, suites.RefusedSuite) as e:
        raise BadHeader(str(e)) from None
    return Header(purpose=purpose, suite=d["suite"], kid=d["kid"], v=d["v"])
