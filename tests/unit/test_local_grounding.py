"""A local tool turn is told to answer from its results, and holds read_skill
when a skill matched (services/local_grounding). Synthetic prompts only."""
from __future__ import annotations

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
