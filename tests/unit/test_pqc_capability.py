"""PQC-0: the runtime really has ML-KEM-768, ML-DSA-65 and the hybrid HPKE KEM, every place that
installs Friday pins a cryptography that has them, and the Doctor says so (no network).
"""
from __future__ import annotations

import re
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]


@pytest.fixture
def cap():
    try:
        from agent_friday.security.pqc import capability as c
    except ImportError:
        pytest.fail("no PQC capability check (agent_friday.security.pqc.capability)")
    return c


def test_this_runtime_is_quantum_capable(cap):
    p = cap.probe()
    assert p["mlkem768"] and p["mldsa65"] and p["hpke_mlkem768x25519"], p
    assert cap.missing() == []
    cap.require()                                           # no exception


def test_require_names_what_is_missing(cap, monkeypatch):
    monkeypatch.setattr(cap, "probe", lambda: {"cryptography": "44.0.0", "openssl": "OpenSSL 3.0.16",
                                               "mlkem768": False, "mldsa65": True, "hpke_mlkem768x25519": False})
    with pytest.raises(cap.PQCUnavailable) as e:
        cap.require()
    msg = str(e.value)
    assert "mlkem768" in msg and "hpke_mlkem768x25519" in msg and "mldsa65" not in msg.split("missing")[-1]
    assert "cryptography>=48" in msg and "44.0.0" in msg


def test_a_broken_backend_counts_as_missing_not_a_crash(cap, monkeypatch):
    def boom():
        raise RuntimeError("backend exploded")
    monkeypatch.setattr(cap, "_try_mlkem", boom)
    assert cap.probe()["mlkem768"] is False


def _min_version(spec_line: str) -> tuple:
    m = re.search(r"cryptography\s*>=\s*(\d+)", spec_line)
    assert m, spec_line
    return (int(m.group(1)),)


@pytest.mark.parametrize("rel", ["requirements.txt", "pyproject.toml", "packaging/windows/requirements/core.txt"])
def test_every_install_path_pins_cryptography_48_or_newer(rel):
    text = (ROOT / rel).read_text(encoding="utf-8")
    lines = [ln for ln in text.splitlines() if re.search(r"""^\s*["']?cryptography\s*>=""", ln)]
    assert lines, "%s does not pin cryptography" % rel
    for ln in lines:
        assert _min_version(ln) >= (48,), (rel, ln)


def test_the_lock_records_the_same_floor():
    lock = (ROOT / "uv.lock").read_text(encoding="utf-8")
    specs = re.findall(r'\{ name = "cryptography", specifier = "([^"]+)" \}', lock)
    assert specs, "uv.lock lists no cryptography specifier"
    for s in specs:
        assert _min_version("cryptography" + s) >= (48,), s


def test_the_doctor_reports_it(cap, monkeypatch):
    from agent_friday.services import doctor
    fn = getattr(doctor, "_c_pqc", None)
    if fn is None:
        pytest.fail("the Doctor shows no post-quantum check")
    assert ("pqc", "key and credential availability", fn) in doctor.CHECKS
    assert fn() == ("healthy", "pqc_ready")
    monkeypatch.setattr(cap, "missing", lambda: ["mlkem768", "mldsa65"])
    assert fn() == ("degraded", "pqc_missing:mlkem768,mldsa65")
