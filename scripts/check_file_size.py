#!/usr/bin/env python3
"""Static check: no NEW oversized source file, and the oversized ones we have stop growing past a ceiling.

Why this exists
----------------
Files that only grow get hard to read, review and test. agent.py is over 20,000 lines and index.html over 78,000.
The Jankurai eval (ftv/program/reference/jankurai_eval_2026-12-06.md) found this was the one signal it gave that
no check of ours already gave: its "code shape" dimension. The idea is Jankurai's; this script is our own.

What it checks
---------------
Every tracked authored code file (``git ls-files``; .py .js .mjs .cjs .ts .tsx .html .css .ps1 .sh .kt, not under a
vendor/, generated/, node_modules/ or third_party/ folder, not *.min.js) is measured in lines, as ``wc -l`` would
count them, with a last line without a newline still counted.
scripts/file_size.baseline.json holds the limit and a ceiling for each file that was already over it:
  1. a file not on the list may not pass the limit;
  2. a listed file may not pass its ceiling (split it, or raise the ceiling in the same PR with the reason in the
     PR text, which the critic and the release lead see);
  3. the list only shrinks: an entry whose file is gone, or back at or under the limit, fails until it is deleted;
  4. the baseline carries a reason, an approver and an expiry, and is not past it (CODE_QUALITY Q3).
Ceilings were set when the guard was added at the file's size then plus headroom, max(250 lines, 2%), so a busy
file needs a decision about once a month or two, not on every commit.
Guarded by tests/unit/test_check_file_size.py. Standard library only; no application import.
Exit 0 and print "[file-size] OK - ..." when clean; otherwise each problem goes to stderr and the exit code is 1.
"""
from __future__ import annotations

import datetime
import json
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
BASELINE = Path(__file__).resolve().parent / "file_size.baseline.json"

_CODE_SUFFIXES = (".py", ".js", ".mjs", ".cjs", ".ts", ".tsx", ".html", ".css", ".ps1", ".sh", ".kt")
_NOT_AUTHORED_DIRS = {"vendor", "generated", "node_modules", "third_party"}


def is_authored(path: str) -> bool:
    """True for a hand-written code file; vendored, generated and minified files are not ours to shape."""
    parts = path.split("/")
    if _NOT_AUTHORED_DIRS.intersection(parts[:-1]):
        return False
    name = parts[-1]
    return name.endswith(_CODE_SUFFIXES) and not name.endswith(".min.js")


def measure(root: Path, paths) -> dict:
    """{path: line count} for each path that exists under root."""
    out = {}
    for path in paths:
        try:
            data = (root / path).read_bytes()
        except OSError:
            continue
        out[path] = data.count(b"\n") + (1 if data and not data.endswith(b"\n") else 0)
    return out


def tracked(root: Path) -> list:
    listing = subprocess.run(["git", "ls-files", "-z"], cwd=root, capture_output=True, check=True).stdout
    return [p for p in listing.decode("utf-8").split("\0") if p and is_authored(p)]


def problems(sizes: dict, baseline: dict, today: datetime.date) -> list:
    """Every way the tree and the baseline disagree, as readable lines."""
    out = []
    limit = int(baseline["limit"])
    ceilings = baseline.get("ceilings", {})
    missing = [field for field in ("reason", "approved_by", "expires") if not str(baseline.get(field, "")).strip()]
    if missing:
        out.append(f"file_size.baseline.json lacks {', '.join(missing)}")
    else:
        try:
            expires = datetime.date.fromisoformat(baseline["expires"])
        except ValueError:
            out.append("file_size.baseline.json: expires is not a date (YYYY-MM-DD)")
        else:
            if expires < today:
                out.append(f"file_size.baseline.json expired {expires}; review the list with the release lead and renew")
    for path, lines in sorted(sizes.items()):
        if path in ceilings:
            if lines > ceilings[path]:
                out.append(f"{path}: {lines} lines, past its ceiling of {ceilings[path]}; split it, or raise the "
                           f"ceiling in scripts/file_size.baseline.json and say why in the PR")
        elif lines > limit:
            out.append(f"{path}: {lines} lines, over the {limit}-line limit for a new file; split it into smaller "
                       f"modules")
    for path in sorted(ceilings):
        if path not in sizes:
            out.append(f"{path}: listed in scripts/file_size.baseline.json but gone; delete its entry")
        elif sizes[path] <= limit:
            out.append(f"{path}: {sizes[path]} lines, back under the limit; delete its entry (the list only shrinks)")
    return out


def main() -> int:
    baseline = json.loads(BASELINE.read_text(encoding="utf-8"))
    sizes = measure(ROOT, tracked(ROOT))
    found = problems(sizes, baseline, datetime.date.today())
    if found:
        print("\n".join(found), file=sys.stderr)
        return 1
    print(f"[file-size] OK - {len(sizes)} file(s) measured, none new over {baseline['limit']} lines, "
          f"{len(baseline['ceilings'])} listed under their ceilings")
    return 0


if __name__ == "__main__":
    sys.exit(main())
