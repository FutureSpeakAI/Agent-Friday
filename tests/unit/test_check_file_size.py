"""The file-size guard (scripts/check_file_size.py): no new oversized file, no listed file past its ceiling.

Each rule in the script's docstring has a case here that fails if the rule is removed.
"""
import datetime
import importlib.util
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / "scripts" / "check_file_size.py"
spec = importlib.util.spec_from_file_location("check_file_size", SCRIPT)
guard = importlib.util.module_from_spec(spec)
spec.loader.exec_module(guard)

TODAY = datetime.date(2026, 12, 6)
LIMIT = 1000


def baseline(ceilings=None, **over):
    data = {"limit": LIMIT, "reason": "recorded when the guard was added", "approved_by": "Dispatch",
            "expires": "2027-06-06", "ceilings": dict(ceilings or {})}
    data.update(over)
    return data


def run(sizes, data):
    return guard.problems(sizes, data, TODAY)


# Rule 1: a file not on the list may not pass the limit.
def test_unlisted_file_at_the_limit_passes():
    assert run({"src/a.py": LIMIT}, baseline()) == []


def test_unlisted_file_over_the_limit_fails():
    out = run({"src/a.py": LIMIT + 1}, baseline())
    assert len(out) == 1 and "src/a.py" in out[0] and "1001" in out[0]


# Rule 2: a listed file may not pass its ceiling.
def test_listed_file_at_its_ceiling_passes():
    assert run({"src/big.py": 5000}, baseline({"src/big.py": 5000})) == []


def test_listed_file_past_its_ceiling_fails():
    out = run({"src/big.py": 5001}, baseline({"src/big.py": 5000}))
    assert len(out) == 1 and "src/big.py" in out[0] and "5000" in out[0]


# Rule 3: the list only shrinks. An entry whose file is gone or back under the limit must be deleted.
def test_entry_for_a_deleted_file_fails():
    out = run({}, baseline({"src/gone.py": 3000}))
    assert len(out) == 1 and "src/gone.py" in out[0]


def test_entry_for_a_file_back_under_the_limit_fails():
    out = run({"src/split.py": LIMIT}, baseline({"src/split.py": 3000}))
    assert len(out) == 1 and "src/split.py" in out[0]


# Rule 4: the exception carries a reason, an approver and an expiry, and is not past it (CODE_QUALITY Q3).
@pytest.mark.parametrize("field", ["reason", "approved_by", "expires"])
def test_baseline_without_reason_approver_or_expiry_fails(field):
    assert run({}, baseline(**{field: ""}))


def test_baseline_past_its_expiry_fails():
    assert run({}, baseline(expires="2026-12-05"))


def test_baseline_with_a_bad_date_fails():
    assert run({}, baseline(expires="next summer"))


# Rule 5: only authored code counts.
@pytest.mark.parametrize("path, counted", [
    ("src/agent_friday/x.py", True),
    ("static/x.js", True),
    ("static/x.mjs", True),
    ("index.html", True),
    ("ui_parts/styles.css", True),
    ("scripts/x.ps1", True),
    ("scripts/x.sh", True),
    ("web/app.tsx", True),
    ("static/vendor/three.js", False),
    ("docs/brand/generated/FridayTokens.kt", False),
    ("node_modules/x/index.js", False),
    ("static/x.min.js", False),
    ("docs/big.md", False),
    ("data/big.json", False),
])
def test_only_authored_code_is_measured(path, counted):
    assert guard.is_authored(path) is counted


def test_lines_are_counted_like_wc(tmp_path):
    (tmp_path / "a.py").write_text("x = 1\ny = 2\n", encoding="utf-8")
    (tmp_path / "b.py").write_text("x = 1\ny = 2", encoding="utf-8")
    assert guard.measure(tmp_path, ["a.py", "b.py"]) == {"a.py": 2, "b.py": 2}


# The real tree: the committed baseline matches main.
def test_the_repository_passes():
    result = subprocess.run([sys.executable, str(SCRIPT)], cwd=ROOT, capture_output=True, text=True)
    assert result.returncode == 0, result.stderr
    assert "[file-size] OK" in result.stdout
