"""Tool-answer pairs: the answer to the owner's question is IN the tool result.

Live 12-07, FridayWeaver 2.0 on the owner's machine with real tool calls:
"how many items are on my Desktop?" -> search_files -> "20" (the row cap; there
were 18), and "how many lines is stand_down.py?" -> "4,961" (it has 260). The
model cannot quote a number the result does not contain, and a capped list
invites counting rows. Each pair below is one question, the real tool call a
model makes for it, and the exact words of the true answer; the pair passes
only when those words are in what the tool returns. On main before this
change 11 of the 12 fail. The live model half of the eval (does FW2 then quote
them) is scripts/eval_grounded_answers.py. Synthetic files only.
"""
from __future__ import annotations

import json
import os
from pathlib import Path

import pytest

from agent_friday.paths import friday_home
from agent_friday.services import agent
from agent_friday.services import file_search as fs


@pytest.fixture
def world(tmp_path, monkeypatch):
    roots = {k: tmp_path / k.capitalize() for k in ("documents", "downloads", "desktop", "creations")}
    vault = tmp_path / ".friday" / "vault"
    for d in (*roots.values(), vault):
        d.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(fs, "_home_roots", lambda: dict(roots))
    monkeypatch.setattr(fs, "_configured_roots", lambda: dict(roots))
    monkeypatch.setattr(fs, "_vault_root", lambda: vault)

    desk = roots["desktop"]
    for i in range(12):
        (desk / f"note-{i:02d}.txt").write_text("x", encoding="utf-8")
    for i in range(6):
        sub = desk / f"project-{i}"
        sub.mkdir()
        for j in range(2):
            (sub / f"draft-{j}.txt").write_text("y", encoding="utf-8")
    (desk / ".hidden-cache").write_text("z", encoding="utf-8")
    if os.name == "nt":
        ini = desk / "desktop.ini"
        ini.write_text("[.ShellClassInfo]", encoding="utf-8")
        os.system(f'attrib +h +s "{ini}" >NUL 2>&1')

    down = roots["downloads"]
    for i in range(25):
        (down / f"statement-{i:02d}.pdf").write_bytes(b"%PDF-1.4")
    (down / "photo.jpg").write_bytes(b"\xff\xd8")

    docs = roots["documents"]
    for i in range(7):
        (docs / f"invoice-{2026 - i}.md").write_text("Invoice\nTotal 10", encoding="utf-8")
    for i in range(9):
        (docs / f"meeting-{i}.md").write_text("Agenda", encoding="utf-8")
    for i in range(3):
        (docs / f"brief-{i}.txt").write_text(f"Partner brief {i}: the Halvorsen merger closes in March.",
                                             encoding="utf-8")

    # read_file may open Friday's own tool-output folder (path_policy), so the
    # files it reads live there.
    reads = friday_home() / "tool-output" / "grounding-eval"
    reads.mkdir(parents=True, exist_ok=True)
    texts = {
        "stand_down.py": "\n".join(f"line {i}" for i in range(1, 261)),
        "one.txt": "only line",
        "shopping.txt": "\n".join(f"item {i}" for i in range(1, 13)),
        "log.txt": "\n".join(f"event {i:05d} " + "x" * 20 for i in range(1, 3001)),
    }
    for name, body in texts.items():
        (reads / name).write_text(body, encoding="utf-8")
    yield {"reads": reads}
    for p in reads.iterdir():
        p.unlink()
    reads.rmdir()


def _search(**kw) -> str:
    return agent._tool_search_files(kw)


def _read(world, name) -> str:
    return agent._tool_read_file({"path": str(world["reads"] / name)})


#: (question, tool call, exact words of the true answer)
PAIRS = [
    ("How many items are on my Desktop?",
     lambda w: _search(root="desktop"), "holds 18 items directly"),
    ("How many folders are on my Desktop?",
     lambda w: _search(root="desktop"), "6 folders"),
    ("How many files are directly on my Desktop, not in folders?",
     lambda w: _search(root="desktop"), "12 files and"),
    ("How many statements are in Downloads?",
     lambda w: _search(query="statement", root="downloads"), "25 files matched"),
    ("Is that every statement, or are there more?",
     lambda w: _search(query="statement", root="downloads"), "is not the total"),
    ("How many invoices do I have in Documents?",
     lambda w: _search(query="invoice", root="documents"), "7 files matched; all 7 shown"),
    ("Show me five meeting notes and say how many there are.",
     lambda w: _search(query="meeting", root="documents", limit=5), "9 files matched; showing the first 5"),
    ("Do I have a passport scan in Documents?",
     lambda w: _search(query="passport", root="documents"), "No files matched"),
    ("Which briefs mention the Halvorsen merger, and how many?",
     lambda w: _search(root="documents", content_query="Halvorsen"), "3 files matched"),
    ("How many lines is stand_down.py?",
     lambda w: _read(w, "stand_down.py"), "Whole file: 260 lines"),
    ("How many items are on my shopping list?",
     lambda w: _read(w, "shopping.txt"), "Whole file: 12 lines"),
    ("How long is the log?",
     lambda w: _read(w, "log.txt"), "of 3,000"),
]


def test_there_are_at_least_ten_pairs():
    assert len(PAIRS) >= 10


@pytest.mark.parametrize("question,call,answer", PAIRS, ids=[q for q, _, _ in PAIRS])
def test_the_true_answer_is_in_the_tool_result(world, question, call, answer):
    out = call(world)
    assert answer in out, f"{question!r}: the result does not say {answer!r}:\n{out[:1500]}"


def test_a_folder_count_leaves_out_hidden_files_and_the_rows_stay_capped(world):
    out = json.loads(_search(root="desktop"))
    here = out["in_this_folder"]
    assert (here["items"], here["files"], here["folders"]) == (18, 12, 6)
    # The rows walk into the subfolders and are capped; the count is not the rows.
    # (The walk itself still lists hidden files, so it matches 24 or more.)
    assert out["matched"] >= 24 and out["shown"] == 20 and len(out["results"]) == 20
    assert "not the total" in out["count"]


def test_a_one_line_file_is_one_line(world):
    assert "Whole file: 1 line." in _read(world, "one.txt")


def test_a_search_of_every_root_has_no_folder_count(world):
    assert "in_this_folder" not in json.loads(_search(query="invoice"))


def test_a_folder_the_walk_may_not_enter_is_not_counted(world, monkeypatch):
    """The count obeys the walk's rule (path_policy): a root that resolves into
    application data or Friday's own state says nothing about what is in it."""
    from agent_friday.services import path_policy
    monkeypatch.setattr(path_policy, "off_limits_reason", lambda p, op: "application data")
    out = json.loads(_search(root="desktop"))
    assert "in_this_folder" not in out and out["matched"] == 0


# ── a path as the owner says it is in the owner's home ──────────────────────

def test_a_relative_path_is_read_from_the_owners_folder_not_fridays(world, monkeypatch, tmp_path):
    """Offline acceptance checks 3b and 5 (live 12-07): FW2 asked read_file for
    'Documents/MVP Fixtures/notes.txt' and search_files for root
    'Documents/MVP Fixtures/Invoices'; both were judged against the server's
    working folder and came back off limits."""
    docs = fs._configured_roots()["documents"]
    sub = docs / "MVP Fixtures"
    sub.mkdir()
    (sub / "notes.txt").write_text("first\nsecond\nThe third line, exactly.\n", encoding="utf-8")
    out = agent._tool_read_file({"path": "Documents/MVP Fixtures/notes.txt"})
    assert "The third line, exactly." in out, out
    found = json.loads(_search(query="notes", root="Documents/MVP Fixtures"))
    assert found["matched"] == 1 and found["results"][0]["name"] == "notes.txt", found


@pytest.mark.parametrize("placeholder", ["path/to/notes.md", "<path to the file>", "your_file.txt"])
def test_a_placeholder_path_still_gets_the_verifiers_hint(world, placeholder):
    """Critic MOBILE-PARITY 15:54 (#1251 @ adc8137d2): the home rewrite turned
    'path/to/notes.md' into C:\\...\\path\\to\\notes.md before the call verifier,
    so the model got a sandbox refusal instead of [VERIFIER FIX] and its hint."""
    agent._hooks.reset_rate_limiter()
    ctx = {"authenticated": True, "session_id": "s-gr", "confirmation_key": "s-gr",
           "taint_key": "s-gr", "confirm_turn": "turn-1"}
    out = agent._execute_tool("read_file", {"path": placeholder}, session_ctx=ctx)
    assert out.startswith("[VERIFIER FIX]") and "placeholder" in out, out


def test_home_relative_leaves_absolute_and_home_paths_alone():
    for p in ("C:/Users/x/a.txt", "~/a.txt", r"\\server\share\a", "//server/share/a"):
        assert fs.home_relative(p) == p


def test_a_bare_name_with_one_owner_is_that_file_and_two_owners_is_none(world):
    docs = fs._configured_roots()["documents"]
    (docs / "only-one.txt").write_text("x", encoding="utf-8")
    assert fs.unique_by_name("only-one.txt") == docs / "only-one.txt"
    assert fs.unique_by_name("ONLY-ONE.TXT") == docs / "only-one.txt"
    (fs._configured_roots()["desktop"] / "only-one.txt").write_text("y", encoding="utf-8")
    assert fs.unique_by_name("only-one.txt") is None, "two files of that name: a question, not a guess"
    assert fs.unique_by_name("missing.txt") is None
    for not_bare in ("a/b.txt", "C:x.txt", ".."):
        assert fs.unique_by_name(not_bare) is None
