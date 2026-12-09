"""A local tool turn is told to answer from its results, and holds read_skill
when a skill matched (services/local_grounding). Synthetic prompts only."""
from __future__ import annotations

import json

from agent_friday.services import local_grounding as lg

TOOLS = [{"name": "search_files", "input_schema": {"type": "object", "properties": {}}},
         {"name": "read_file", "input_schema": {"type": "object", "properties": {}}}]
SKILLS = "core prompt\n== MATCHED SKILLS (follow when relevant) ==\n### weekly-review\nLoad the complete procedure with read_skill(name='weekly-review') before using it."


def _names(tools):
    return [t["name"] for t in tools]


def test_the_note_says_to_quote_counts_and_not_to_count_rows():
    system, tools = lg.prepare("core prompt", TOOLS)
    assert system.startswith("core prompt") and lg.NOTE_MARK + lg.NOTE in system
    assert "never count the rows" in lg.NOTE and "Whole file: N lines" in lg.NOTE
    assert _names(tools) == ["search_files", "read_file"], "no skill matched: nothing added"


def test_the_note_goes_on_once_across_the_rounds_of_a_turn():
    once, tools = lg.prepare("core prompt", TOOLS)
    twice, tools2 = lg.prepare(once, tools)
    assert twice == once and twice.count(lg.NOTE_MARK) == 1
    assert _names(tools2) == _names(tools)


def test_a_matched_skill_puts_read_skill_in_hand_once():
    system, tools = lg.prepare(SKILLS, TOOLS)
    assert _names(tools) == ["search_files", "read_file", "read_skill"]
    assert tools[-1]["input_schema"]["required"] == ["name"]
    _, again = lg.prepare(system, tools)
    assert _names(again).count("read_skill") == 1


def test_an_openai_shaped_read_skill_is_recognised():
    shaped = TOOLS + [{"type": "function", "function": {"name": "read_skill"}}]
    _, tools = lg.prepare(SKILLS, shaped)
    assert len(tools) == 3


def test_a_turn_without_tools_is_left_alone():
    assert lg.prepare("core prompt", []) == ("core prompt", [])
    assert lg.prepare(None, None) == ("", [])


def test_the_callers_list_is_not_changed_in_place():
    mine = list(TOOLS)
    lg.prepare(SKILLS, mine)
    assert _names(mine) == ["search_files", "read_file"]


# ── a matched skill is read before a local seat answers ─────────────────────

CONVO = [{"role": "system", "content": SKILLS}, {"role": "user", "content": "run the weekly review"}]


def _call(name, args="{}"):
    return {"id": "c1", "type": "function", "function": {"name": name, "arguments": args}}


def test_the_matched_skill_is_read_first_whatever_the_model_chose():
    """Offline acceptance check 4 (live 12-07): matched, offered, never read; FW2
    called read_wiki twice instead. Its calls are set aside for the read."""
    for chose in ([], [_call("read_wiki"), _call("read_wiki")]):
        forced = lg.forced_skill_call(CONVO, chose, [])
        assert forced["function"]["name"] == "read_skill"
        assert json.loads(forced["function"]["arguments"]) == {"name": "weekly-review"}


def test_it_is_read_once_and_never_when_the_model_already_reads_it():
    assert lg.forced_skill_call(CONVO, [], [{"name": "read_skill", "input": {"name": "weekly-review"}}]) is None
    assert lg.forced_skill_call(CONVO, [_call("read_skill", '{"name": "weekly-review"}')], []) is None


def test_no_matched_skill_no_forced_read():
    assert lg.forced_skill_call([{"role": "system", "content": "core prompt"}], [], []) is None
    # The words "read_skill(name='x')" outside the MATCHED SKILLS block do not count.
    assert lg.forced_skill_call([{"role": "system", "content": "read_skill(name='x') core"}], [], []) is None


def test_the_best_matched_skill_is_the_one_read():
    two = SKILLS + "\n\n### other\nLoad the complete procedure with read_skill(name='other') before using it."
    assert lg.matched_skill([{"role": "system", "content": two}]) == "weekly-review"


# ── a file the owner names is opened before a local seat answers ────────────

CTX = ("[CONTEXT FOR THIS TURN — retrieved by Friday, not written by the user]\n"
       "wiki: see Documents/context-only.txt\n[END OF CONTEXT]\n")


def _asked(words):
    return [{"role": "system", "content": "core"}, {"role": "user", "content": CTX + words}]


def test_a_named_file_is_read_when_the_seat_answered_without_opening_it():
    """Offline acceptance check 3b (live 12-07): no tool call, an invented quote."""
    f = lg.forced_file_read(_asked("What is the exact third line of Documents/MVP Fixtures/notes.txt? Quote it."),
                            [], [])
    assert f["function"]["name"] == "read_file"
    assert json.loads(f["function"]["arguments"]) == {"path": "Documents/MVP Fixtures/notes.txt"}
    win = lg.forced_file_read(_asked(r"summarise C:\Users\me\a b\report.md please"), [], [])
    assert json.loads(win["function"]["arguments"]) == {"path": r"C:\Users\me\a b\report.md"}


def test_no_forced_read_when_the_seat_called_a_tool_or_already_read_or_no_file_was_named():
    words = _asked("quote Documents/notes.txt")
    assert lg.forced_file_read(words, [_call("search_files")], []) is None
    assert lg.forced_file_read(words, [], [{"name": "read_file", "input": {}}]) is None
    assert lg.forced_file_read(_asked("how are you?"), [], []) is None
    assert lg.forced_file_read(_asked("see documents/v1.2 notes"), [], []) is None


def test_a_path_in_fridays_context_block_is_not_the_owners_request():
    assert lg.forced_file_read(_asked("what changed today?"), [], []) is None


# ── a skill's own read_file step is taken (offline check 4, live 12-08) ─────

SKILL_BODY = ("# fixture-ledger-check\n\nWhen asked for the ledger check:\n\n"
              "1. Call read_file on `Documents/MVP Fixtures/ledger_seed.txt` in the user's home.\n"
              "2. Answer with the value after `CHECK:`.\n")


def _skill_read(body=SKILL_BODY):
    return [{"name": "read_skill", "input": {"name": "fixture-ledger-check"}, "result": body}]


def test_the_skills_read_file_step_is_taken_when_the_seat_answered_without_it():
    """b206 check 4: read_skill was forced, then FridayWeaver answered with a
    value that is not in the file."""
    f = lg.forced_file_read(_asked("Run the ledger check."), [], _skill_read())
    assert f["function"]["name"] == "read_file"
    assert json.loads(f["function"]["arguments"]) == {"path": "Documents/MVP Fixtures/ledger_seed.txt"}


def test_a_skill_step_is_not_forced_when_the_seat_acted_or_already_read():
    words = _asked("Run the ledger check.")
    assert lg.forced_file_read(words, [_call("read_file")], _skill_read()) is None
    read = _skill_read() + [{"name": "read_file", "input": {}, "result": "CHECK: x"}]
    assert lg.forced_file_read(words, [], read) is None


def test_a_file_a_skill_mentions_in_passing_is_not_a_step():
    passing = "Keep notes in `Documents/notes.txt` if you like.\nAnswer from memory.\n"
    assert lg.forced_file_read(_asked("Run the ledger check."), [], _skill_read(passing)) is None
    assert lg.skill_step_file([]) is None
    assert lg.skill_step_file([{"name": "read_skill", "input": {}, "result": None}]) is None


def test_the_owners_named_file_wins_over_the_skills_step():
    f = lg.forced_file_read(_asked("quote Documents/notes.txt"), [], _skill_read())
    assert json.loads(f["function"]["arguments"]) == {"path": "Documents/notes.txt"}


# ── a page of a file carries its line numbers for a local seat ──────────────

def test_a_whole_file_is_numbered_from_one():
    out = lg.number_lines("alpha\nbeta\nThe third line.\n[Whole file: 3 lines.]".replace("\n[Whole", "\n[Whole"))
    assert out == "1| alpha\n2| beta\n3| The third line.\n[Whole file: 3 lines.]"


def test_a_later_page_is_numbered_from_its_first_line():
    page = "\n".join(f"row {i}" for i in range(9, 13)) + "\n[Showing lines 9-12 of 40 (300 chars). Continue with read_file offset=13.]"
    out = lg.number_lines(page)
    assert out.splitlines()[0] == " 9| row 9" and out.splitlines()[3] == "12| row 12"
    assert out.endswith("Continue with read_file offset=13.]")


def test_anything_that_is_not_a_plain_page_comes_back_unchanged():
    for text in ("File not found: C:/x.txt.", "a\nb\n[Whole file: 5 lines.]", None, 7):
        assert lg.number_lines(text) == text


def test_the_forced_read_log_line_names_the_tool_and_never_the_path(capsys):
    """Critic MOBILE-PARITY / CodeQL on #1251 @ 82db9b300: the loop printed the
    forced call's arguments, an owner file path, to the server log."""
    import inspect
    from agent_friday.services import agent
    loop = inspect.getsource(agent._oai_agentic_loop_run)
    assert "print(_lgr.forced_log_line(_forced)" in loop, "the loop logs through the helper"
    assert '_forced["function"]["arguments"]' not in loop, "and never formats the arguments itself"
    capsys.readouterr()  # importing agent prints its startup capability notes
    f =lg.forced_file_read(_asked(r"summarise C:\Users\me\Private Docs\salary-2026.md please"), [], [])
    s = lg.forced_skill_call([{"role": "system", "content": "== MATCHED SKILLS\nread_skill(name='fixture-ledger-check')"}],
                             [], [])
    for call, name, secrets in ((f, "read_file", ("salary-2026", "Private Docs", "Users", "\\", "/")),
                                (s, "read_skill", ("fixture-ledger-check",))):
        print(lg.forced_log_line(call))
        line = capsys.readouterr().out
        assert line.strip() == "[oai-loop] reading before answering: %s" % name, line
        for secret in secrets:
            assert secret not in line, (secret, line)
        assert call["function"]["arguments"] not in line
