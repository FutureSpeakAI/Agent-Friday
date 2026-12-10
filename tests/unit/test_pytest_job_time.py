"""The pytest matrix job has room for the whole suite on a Windows runner.

The Windows legs took about 45 minutes and grow with every batch; at 60 minutes
the py3.11 leg was cancelled after its last test, during pytest's temp-dir
clean-up, with every test passed, which reads as a red check on every PR.
By 12-08 main's Windows py3.11 leg took 78 minutes and PR heads hit the next
cap (90) mid-integration, so the limit is now set per OS from the matrix.
"""
from __future__ import annotations

import re
from pathlib import Path

WORKFLOW = Path(__file__).resolve().parents[2] / ".github" / "workflows" / "tests.yml"


def _pytest_job_timeout() -> str:
    wf = WORKFLOW.read_text(encoding="utf-8")
    job = wf[wf.index("  pytest:"):]
    job = job[:job.index("\n    strategy:")]
    m = re.search(r"^\s*timeout-minutes: (.+)$", job, re.MULTILINE)
    assert m, "the pytest job has no timeout-minutes"
    return m.group(1).strip()


def _minutes_for(value: str, os_name: str) -> int:
    """Resolve a plain number or `${{ matrix.os == 'X' && A || B }}` for one OS."""
    if value.isdigit():
        return int(value)
    m = re.fullmatch(
        r"\$\{\{\s*matrix\.os\s*==\s*'([\w.-]+)'\s*&&\s*(\d+)\s*\|\|\s*(\d+)\s*\}\}", value
    )
    assert m, f"timeout-minutes is neither a number nor the per-OS form: {value!r}"
    os_match, when_match, otherwise = m.group(1), int(m.group(2)), int(m.group(3))
    return when_match if os_name == os_match else otherwise


def test_the_pytest_job_has_an_hour_and_a_half():
    assert _minutes_for(_pytest_job_timeout(), "ubuntu-latest") >= 90


def test_the_windows_legs_have_room_past_main_s_own_run_time():
    # main's Windows py3.11 leg took 78 min on 12-08; leave real headroom.
    assert _minutes_for(_pytest_job_timeout(), "windows-latest") >= 120
