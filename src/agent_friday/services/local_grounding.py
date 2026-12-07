"""What a local seat is told about answering from its tools, every tool turn.

Live 12-07 (FridayWeaver 2.0 on the owner's machine, real tool calls):
  * asked how many items were on the Desktop, it called search_files and
    answered 20: the row cap, not the count (there were 18);
  * asked to use a skill, it never loaded the skill, called search_files twice
    and answered "4,961 lines" for a 260-line file.
The tool results were right; the answers were not taken from them. A small
model needs the rule beside the tools it is using, in plain words, and the
one tool a matched skill needs has to be in its hands, not one discovery
round away (the "MATCHED SKILLS" block names read_skill, which is not one of
the resident tools, and a local model does not go looking for it).

`prepare` is called once per request on the local path, after the tool list
is fitted to the seat. It is idempotent: the note goes on once, so the system
block stays byte-identical across the rounds of one turn (prefix cache).
"""
from __future__ import annotations

NOTE_MARK = "\n[GROUNDING] "

NOTE = (
    "Answer from the tool results you received in this turn. Every number, "
    "name, date and quotation in your answer must come from them, copied "
    "exactly. When a result states a count or a total (a \"count\" field, "
    "\"N files matched\", \"Whole file: N lines\"), quote that number; never "
    "count the rows of a list yourself, because lists are cut short. If the "
    "results do not contain the answer, say you could not find it, and do not "
    "estimate. When MATCHED SKILLS lists a skill for this request, call "
    "read_skill with its name first and follow what it returns."
)

SKILLS_MARK = "== MATCHED SKILLS"


def _name(t) -> str:
    if not isinstance(t, dict):
        return ""
    return t.get("name") or ((t.get("function") or {}).get("name")) or ""


def read_skill_schema() -> dict | None:
    try:
        from agent_friday.services.workflow_tools import TOOL_SCHEMAS
    except Exception:
        return None
    return next((dict(t) for t in TOOL_SCHEMAS if t.get("name") == "read_skill"), None)


def prepare(system: str | None, tools: list | None) -> tuple[str, list]:
    """(system, tools) for a local tool turn: the grounding note added once,
    and read_skill handed over when a skill matched this request."""
    system = system or ""
    tools = list(tools or [])
    if not tools:
        return system, tools
    if NOTE_MARK not in system:
        system = system + NOTE_MARK + NOTE
    if SKILLS_MARK in system and "read_skill" not in {_name(t) for t in tools}:
        schema = read_skill_schema()
        if schema:
            tools.append(schema)
    return system, tools
