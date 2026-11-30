"""scripts/check_placeholders.py: a change may not add a stub where code belongs, or a
to-do note with no expiry.

Flagged in added lines only: a TODO/FIXME/XXX note, and a function whose whole body is
`pass`, `...` or `raise NotImplementedError` (in tests, only a `test_` function: a fake's
empty method is the fake). Not flagged: abstract methods, overloads, Protocol members,
and a note that carries its expiry on the same line ("until YYYY-MM-DD", not yet past).
"""
from __future__ import annotations

import datetime as dt
import importlib.util
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
_spec = importlib.util.spec_from_file_location("check_placeholders", ROOT / "scripts" / "check_placeholders.py")
cp = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(cp)

TODAY = dt.date(2026, 11, 28)


def _found(path: str, source: str, added=None) -> list:
    lines = source.splitlines()
    added = set(range(1, len(lines) + 1)) if added is None else set(added)
    return [why for _ln, why in cp.findings(path, source, added, TODAY)]


def test_a_stub_function_in_src_is_flagged():
    src = ("def send(msg):\n"
           "    pass\n"
           "def plan(x):\n"
           "    '''Make the plan.'''\n"
           "    ...\n"
           "def run():\n"
           "    raise NotImplementedError('later')\n")
    assert _found("src/agent_friday/services/x.py", src) == [
        "send() has no body (pass)", "plan() has no body (...)", "run() has no body (raise NotImplementedError)"]


def test_a_note_with_no_expiry_is_flagged_and_one_with_an_expiry_is_not():
    src = ("x = 1  # TODO: implement the retry\n"
           "y = 2  # FIXME wire this up\n"
           "z = 3  # XXX until 2026-12-31: the old reader still writes this\n"
           "w = 4  # TODO until 2026-11-01: expired\n"
           "label = 'TODO list'\n")
    assert _found("src/agent_friday/a.py", src) == [
        "to-do note with no expiry: TODO", "to-do note with no expiry: FIXME",
        "to-do note past its expiry 2026-11-01: TODO"]


def test_what_is_meant_to_have_no_body_is_not_flagged():
    src = ("import abc\n"
           "from typing import Protocol, overload\n"
           "class Store(Protocol):\n"
           "    def get(self, k): ...\n"
           "class Base(abc.ABC):\n"
           "    @abc.abstractmethod\n"
           "    def run(self):\n"
           "        raise NotImplementedError\n"
           "@overload\n"
           "def f(x: int) -> int: ...\n"
           "class Boom(Exception):\n"
           "    pass\n")
    assert _found("src/agent_friday/a.py", src) == []


def test_in_tests_only_an_empty_test_is_flagged():
    src = ("class FakeProc:\n"
           "    def terminate(self):\n"
           "        pass\n"
           "def test_the_seat_comes_back():\n"
           "    pass\n")
    assert _found("tests/unit/test_x.py", src) == ["test_the_seat_comes_back() has no body (pass)"]


def test_only_added_lines_count():
    src = ("def old():\n"
           "    pass\n"
           "def new():\n"
           "    pass\n"
           "x = 1  # TODO: old note\n")
    assert _found("src/agent_friday/a.py", src, added={3, 4}) == ["new() has no body (pass)"]


def test_the_diff_is_read_into_added_line_numbers():
    diff = ("diff --git a/src/a.py b/src/a.py\n"
            "--- a/src/a.py\n"
            "+++ b/src/a.py\n"
            "@@ -1,0 +2,2 @@\n"
            "+def new():\n"
            "+    pass\n"
            "@@ -9 +11 @@\n"
            "-x = 1\n"
            "+x = 2  # TODO\n"
            "diff --git a/README.md b/README.md\n"
            "+++ b/README.md\n"
            "@@ -1,0 +1 @@\n"
            "+TODO\n")
    assert cp.added_lines(diff) == {"src/a.py": {2, 3, 11}}


# ── critic, 11-29: warn-only never fails the step; the exit contract is held ──

def test_a_bad_expiry_date_is_a_finding_not_a_crash():
    got = _found("src/a.py", "y = 2  # TODO until 2026-13-45: x\n")
    assert got and "bad expiry date 2026-13-45" in got[0]


def test_a_note_in_any_case_is_a_note():
    assert _found("src/a.py", "y = 2  # todo tidy this\n")


def test_a_docstring_with_no_body_is_a_stub():
    assert any("no body (docstring only)" in w for w in _found("src/a.py", 'def f():\n    """Later."""\n'))


def test_members_of_a_generic_protocol_and_abstract_properties_are_not_stubs():
    src = ("from typing import Protocol, TypeVar\nimport abc\nT = TypeVar('T')\n"
           "class Box(Protocol[T]):\n    def get(self) -> T: ...\n"
           "class Base(abc.ABC):\n    @abc.abstractproperty\n    def size(self): ...\n")
    assert _found("src/a.py", src) == []


@pytest.fixture
def repo(monkeypatch, tmp_path):
    """main() on a fake diff of a scratch repo: one finding in src/a.py."""
    import subprocess
    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "a.py").write_text("y = 2  # TODO\n", encoding="utf-8")
    monkeypatch.setattr(cp, "REPO", tmp_path)

    class _Got:
        def __init__(self, code=0, out="", err=""):
            self.returncode, self.stdout, self.stderr = code, out, err
    box = {"got": _Got(0, "+++ b/src/a.py\n@@ -0,0 +1,1 @@\n+y = 2  # TODO\n")}
    monkeypatch.setattr(subprocess, "run", lambda *a, **k: box["got"])
    box["fail"] = lambda: box.update(got=_Got(128, "", "fatal: bad revision 'nosuchref'"))
    box["clean"] = lambda: box.update(got=_Got(0, ""))
    return box


def test_findings_exit_zero_when_warning_and_one_when_enforcing(repo, capsys):
    assert cp.main([]) == 0
    assert "to-do note with no expiry" in capsys.readouterr().out
    assert cp.main(["--enforce"]) == 1


def test_a_clean_change_exits_zero_either_way(repo):
    repo["clean"]()
    assert cp.main([]) == 0 and cp.main(["--enforce"]) == 0


def test_a_diff_that_cannot_be_read_is_never_reported_clean(repo, capsys):
    repo["fail"]()
    assert cp.main(["--base", "nosuchref"]) == 0
    out = capsys.readouterr().out
    assert "could not diff" in out and "no stubs" not in out
    assert cp.main(["--base", "nosuchref", "--enforce"]) == 2
