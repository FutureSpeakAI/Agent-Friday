"""Does this runtime really have the post-quantum primitives? Probe by doing, not by version.

A pip wheel can be new while its OpenSSL is old (or a distro build lacks ML-KEM), so each check is a
tiny real round trip. `require()` raises with a plain reason; the Doctor shows `missing()`.
No network, no files, no keys kept.
"""
from __future__ import annotations

NEEDS = ("mlkem768", "mldsa65", "hpke_mlkem768x25519")
PIN = "cryptography>=48 on OpenSSL>=3.5"


class PQCUnavailable(RuntimeError):
    pass


def _try_mlkem() -> bool:
    from cryptography.hazmat.primitives.asymmetric import mlkem
    k = mlkem.MLKEM768PrivateKey.generate()
    ss, ct = k.public_key().encapsulate()
    return k.decapsulate(ct) == ss


def _try_mldsa() -> bool:
    from cryptography.hazmat.primitives.asymmetric import mldsa
    k = mldsa.MLDSA65PrivateKey.generate()
    k.public_key().verify(k.sign(b"probe", context=b"friday-pqc-probe"), b"probe", context=b"friday-pqc-probe")
    return True


def _try_hpke() -> bool:
    """Seal and open with the exact suite the registry prefers for `kem`. pyca builds the hybrid key
    from its two halves (there is no generate())."""
    from cryptography.hazmat.primitives import hpke
    from cryptography.hazmat.primitives.asymmetric import mlkem, x25519
    k = hpke.MLKEM768X25519PrivateKey(mlkem.MLKEM768PrivateKey.generate(), x25519.X25519PrivateKey.generate())
    s = hpke.Suite(hpke.KEM.MLKEM768_X25519, hpke.KDF.HKDF_SHA256, hpke.AEAD.CHACHA20_POLY1305)
    return s.decrypt(s.encrypt(b"probe", k.public_key(), info=b"friday-pqc-probe"), k, info=b"friday-pqc-probe") == b"probe"


def _ok(fn) -> bool:
    try:
        return bool(fn())
    except Exception:            # ImportError, UnsupportedAlgorithm, a broken backend: all "missing"
        return False


def probe() -> dict:
    try:
        import cryptography
        version = cryptography.__version__
    except Exception:
        version = "absent"
    try:
        from cryptography.hazmat.backends.openssl.backend import backend
        ossl = backend.openssl_version_text()
    except Exception:
        ossl = "unknown"
    return {"cryptography": version, "openssl": ossl,
            "mlkem768": _ok(_try_mlkem), "mldsa65": _ok(_try_mldsa), "hpke_mlkem768x25519": _ok(_try_hpke)}


def missing() -> list:
    p = probe()
    return [n for n in NEEDS if not p.get(n)]


def require() -> None:
    p = probe()
    gone = [n for n in NEEDS if not p.get(n)]
    if gone:
        raise PQCUnavailable("post-quantum crypto unavailable: need %s; have cryptography %s / %s; missing: %s"
                             % (PIN, p["cryptography"], p["openssl"], ", ".join(gone)))
