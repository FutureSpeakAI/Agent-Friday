#!/usr/bin/env python3
"""A change may not add a stub where code belongs, or a to-do note with no expiry.

Reads the Python lines a change adds (`git diff <base> HEAD`; in CI the pull request's merge
commit, so HEAD~1 is the base) and reports, on added lines only:

  * a TODO, FIXME or XXX note, unless the same line carries its expiry, "until YYYY-MM-DD",
    and that date has not passed (the rule CODE_QUALITY item 6 sets for every exception);
  * a function whose whole body (after its docstring) is `pass`, `...` or
    `raise NotImplementedError`, or that is a docstring and nothing else. Not counted:
    abstract methods and properties, overloads, members of a Protocol class (generic or
    not), and an exception class's `pass`. Under tests/ only a `test_` function counts,
    since a fake's empty method is the fake.

Notes are matched in any case; an expiry that is not a real date is itself a finding.

Warn-only: exits 0 and prints each finding. `--enforce` exits 1 on any finding, and 2 when
the diff could not be read (a bad --base checks nothing, so it is never reported as clean).

Held by tests/unit/test_check_placeholders.py.

    python scripts/check_placeholders.py [--base origin/main] [--enforce]

Stdlib only.
"""
from __future__ import annotations

import argparse
import ast
import datetime as dt
import io
import re
import subprocess
import sys
import tokenize
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
NOTE = re.compile(r"\b(TODO|FIXME|XXX)\b", re.I)
EXPIRY = re.compile(r"\buntil\s+(\d{4}-\d{2}-\d{2})\b")
HUNK = re.compile(r"^@@ -\S+ \+(\d+)(?:,(\d+))? @@")


def added_lines(diff: str) -> dict:
    """{path: {line numbers in the new file}} for the .py files a unified diff adds lines to."""
    out: dict = {}
    path, line = None, 0
    for raw in diff.splitlines():
        if raw.startswith("+++ "):
            name = raw[4:].strip()
            if name.startswith('"') and name.endswith('"'):
                name = name[1:-1]
            path = name[2:] if name.startswith("b/") else None
            if path and not path.endswith(".py"):
                path = None
            continue
        m = HUNK.match(raw)
        if m:
            line = int(m.group(1))
            continue
        if path is None or raw.startswith(("diff ", "--- ", "index ")):
            continue
        if raw.startswith("+"):
            out.setdefault(path, set()).add(line)
            line += 1
        elif raw.startswith(" "):
            line += 1
    return out


def _comments(source: str):
    """(line, text) for every comment token: a note inside a string is not a note."""
    try:
        for tok in tokenize.generate_tokens(io.StringIO(source).readline):
            if tok.type == tokenize.COMMENT:
                yield tok.start[0], tok.string
    except (tokenize.TokenError, IndentationError, SyntaxError):
        return


def _decorator_names(fn) -> set:
    names = set()
    for d in fn.decorator_list:
        d = d.func if isinstance(d, ast.Call) else d
        names.add(d.attr if isinstance(d, ast.Attribute) else getattr(d, "id", ""))
    return names


def _is_protocol(cls) -> bool:
    """A Protocol class, generic or not (Protocol, typing.Protocol, Protocol[T])."""
    for b in cls.bases:
        b = b.value if isinstance(b, ast.Subscript) else b
        if (b.attr if isinstance(b, ast.Attribute) else getattr(b, "id", "")) == "Protocol":
            return True
    return False


def _empty_kind(fn):
    """'pass', '...', 'raise NotImplementedError' or 'docstring only' when that is the whole
    body, else None."""
    body = list(fn.body)
    if body and isinstance(body[0], ast.Expr) and isinstance(body[0].value, ast.Constant) \
            and isinstance(body[0].value.value, str):
        body = body[1:]
        if not body:
            return "docstring only"
    if len(body) != 1:
        return None
    s = body[0]
    if isinstance(s, ast.Pass):
        return "pass"
    if isinstance(s, ast.Expr) and isinstance(s.value, ast.Constant) and s.value.value is Ellipsis:
        return "..."
    if isinstance(s, ast.Raise) and s.exc is not None:
        exc = s.exc.func if isinstance(s.exc, ast.Call) else s.exc
        if getattr(exc, "id", "") == "NotImplementedError":
            return "raise NotImplementedError"
    return None


def findings(path: str, source: str, added: set, today: dt.date) -> list:
    """[(line, why)] for one file's added lines."""
    out = []
    for ln, text in _comments(source):
        m = NOTE.search(text)
        if not m or ln not in added:
            continue
        exp = EXPIRY.search(text)
        note = m.group(1).upper()
        if not exp:
            out.append((ln, "to-do note with no expiry: %s" % note))
            continue
        try:
            until = dt.date.fromisoformat(exp.group(1))
        except ValueError:
            out.append((ln, "to-do note with a bad expiry date %s: %s" % (exp.group(1), note)))
            continue
        if until < today:
            out.append((ln, "to-do note past its expiry %s: %s" % (exp.group(1), note)))
    try:
        tree = ast.parse(source)
    except SyntaxError:
        return sorted(out)
    in_tests = path.replace("\\", "/").startswith("tests/")

    def visit(node, protocol=False):
        for child in ast.iter_child_nodes(node):
            if isinstance(child, ast.ClassDef):
                visit(child, protocol=_is_protocol(child))
            elif isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef)):
                kind = _empty_kind(child)
                span = set(range(child.lineno, (child.end_lineno or child.lineno) + 1))
                if kind and span & added and not protocol \
                        and not _decorator_names(child) & {"abstractmethod", "abstractproperty", "overload"} \
                        and (not in_tests or child.name.startswith("test_")):
                    out.append((child.lineno, "%s() has no body (%s)" % (child.name, kind)))
                visit(child)
    visit(tree)
    return sorted(out)


def main(argv=None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--base", default="HEAD~1", help="the commit the change is measured from")
    ap.add_argument("--enforce", action="store_true", help="exit 1 on any finding")
    a = ap.parse_args(argv)
    got = subprocess.run(["git", "-C", str(REPO), "-c", "core.quotepath=off", "diff", "-U0", a.base, "HEAD",
                          "--", "*.py"], capture_output=True, text=True, encoding="utf-8", errors="replace")
    if got.returncode != 0:
        # A diff that could not be read checked nothing: never report that as clean.
        print("check_placeholders: could not diff %s..HEAD: %s" % (a.base, (got.stderr or "").strip()[:300]))
        return 2 if a.enforce else 0
    diff = got.stdout
    today = dt.date.today()
    found = []
    for path, lines in sorted(added_lines(diff).items()):
        f = REPO / path
        if f.exists():
            found += [(path, ln, why) for ln, why in
                      findings(path, f.read_text(encoding="utf-8-sig", errors="replace"), lines, today)]
    for path, ln, why in found:
        print("%s:%d  %s" % (path, ln, why))
    if not found:
        print("check_placeholders: no stubs or open to-do notes in the added lines")
    return 1 if (found and a.enforce) else 0


if __name__ == "__main__":
    sys.exit(main())
