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

import json
import re

NOTE_MARK = "\n[GROUNDING] "

NOTE = (
    "Answer from the tool results you received in this turn. Every number, "
    "name, date and quotation in your answer must come from them, copied "
    "exactly. When a result states a count or a total (a \"count\" field, "
    "\"N files matched\", \"Whole file: N lines\"), quote that number; never "
    "count the rows of a list yourself, because lists are cut short. If the "
    "results do not contain the answer, say you could not find it, and do not "
    "estimate. Never say a file or an item cannot be found or read before you "
    "have called the tool for it in this turn: a path like Documents/notes.txt "
    "means the owner's own Documents folder. When MATCHED SKILLS lists a skill "
    "for this request, call read_skill with its name first and follow what it "
    "returns."
)

SKILLS_MARK = "== MATCHED SKILLS"
FORCED_ID = "friday-reads-the-skill"
_SKILL_CALL = re.compile(r"read_skill\(name=(['\"])(?P<name>[^'\"]+)\1\)")


def _friday_texts(convo: list) -> list:
    """The texts Friday wrote for this turn: every system message, and the
    per-turn context block that opens the newest user turn (routes/chat puts
    the matched skills there, services/turn_context). The owner's own words
    after that block are never read here, so typing a skill call names nothing."""
    from agent_friday.services.turn_context import TURN_CONTEXT_OPEN, TURN_CONTEXT_CLOSE
    out = [m["content"] for m in convo or []
           if isinstance(m, dict) and m.get("role") == "system" and isinstance(m.get("content"), str)]
    users = [m for m in convo or [] if isinstance(m, dict) and m.get("role") == "user"]
    if users and isinstance(users[-1].get("content"), str):
        head = users[-1]["content"].lstrip()
        end = head.find(TURN_CONTEXT_CLOSE)
        if head.startswith(TURN_CONTEXT_OPEN) and end > 0:
            out.append(head[:end])
    return out


def matched_skill(convo: list) -> str | None:
    """The best matched skill Friday named for this turn, or None.

    skill_registry.build_injection writes the skills best first under
    "== MATCHED SKILLS", each with "read_skill(name='...')"."""
    for text in _friday_texts(convo):
        at = text.find(SKILLS_MARK)
        if at < 0:
            continue
        hit = _SKILL_CALL.search(text, at)
        if hit:
            return hit.group("name")
    return None


def forced_skill_call(convo: list, tool_calls: list, trace: list) -> dict | None:
    """The read_skill call a local seat makes before anything else when a skill
    matched this request and it has not read one yet in this turn.

    Live 12-07 (offline acceptance check 4): the skill was matched and named in
    the prompt, read_skill was offered, and FridayWeaver called read_wiki twice
    and answered that the skill was "not loaded". A small model does not
    reliably take the hint, so Friday takes the step for it: the round's own
    calls (or its answer) are set aside, the procedure is read through the
    normal executor, so it is gated, traced and receipted like any call, and
    the model decides again with the procedure in front of it. read_skill is
    read-only (ring 0)."""
    if any((t or {}).get("name") == "read_skill" for t in trace or []):
        return None
    if any(((c or {}).get("function") or {}).get("name") == "read_skill" for c in tool_calls or []):
        return None
    name = matched_skill(convo)
    if not name:
        return None
    return {"id": FORCED_ID, "type": "function",
            "function": {"name": "read_skill", "arguments": json.dumps({"name": name})}}


FORCED_READ_ID = "friday-reads-the-named-file"
# A file the owner names: a drive, home (~) or searchable-root path ending in an
# extension. Spaces are allowed inside ("MVP Fixtures"); the name ends at the
# extension, before punctuation or the end of the text.
_NAMED_FILE = re.compile(
    r"((?:[A-Za-z]:[\\/]|~[\\/]|(?:documents|downloads|desktop|creations)[\\/])"
    r"[^\"'`?\n<>|*]*?\.[A-Za-z][A-Za-z0-9]{0,4})(?=[\s\"'`?,;:!)]|\.\s|\.$|$)", re.I)


def owner_words(convo: list) -> str:
    """The newest user turn without Friday's per-turn context block."""
    from agent_friday.services.turn_context import without_turn_context
    users = [m for m in convo or [] if isinstance(m, dict) and m.get("role") == "user"]
    if not users or not isinstance(users[-1].get("content"), str):
        return ""
    return without_turn_context(users[-1]["content"])


def forced_file_read(convo: list, tool_calls: list, trace: list) -> dict | None:
    """The read_file call a local seat makes when the owner named a file and the
    seat answered without opening it.

    Live 12-07 (offline acceptance check 3b): "What is the exact third line of
    Documents/MVP Fixtures/notes.txt? Quote it." FridayWeaver called no tool
    and quoted a line that is not in the file. Only when the round made no call
    at all and nothing was read this turn: the answer is set aside, the file is
    read through the normal executor (path_policy and every gate judge it), and
    the model answers again with the text in front of it."""
    if tool_calls:
        return None
    if any((t or {}).get("name") == "read_file" for t in trace or []):
        return None
    hit = _NAMED_FILE.search(owner_words(convo))
    path = hit.group(1).strip() if hit else skill_step_file(trace)
    if not path:
        return None
    return {"id": FORCED_READ_ID, "type": "function",
            "function": {"name": "read_file", "arguments": json.dumps({"path": path})}}


_TICKED = re.compile(r"`([^`\n]+)`")


def skill_step_file(trace: list) -> str | None:
    """The file a skill read this turn tells the seat to read_file, or None.

    Live 12-08 (offline acceptance check 4, b206): read_skill was forced and
    returned "1. Call read_file on `Documents/MVP Fixtures/ledger_seed.txt`",
    and FridayWeaver answered at once with a value that is not in the file.
    The procedure's own read_file step is taken like a file the owner named.
    Only the newest read_skill result, and only a line that names read_file:
    a skill that mentions a file in passing is not a step to run."""
    skills = [t for t in trace or [] if (t or {}).get("name") == "read_skill"]
    if not skills or not isinstance(skills[-1].get("result"), str):
        return None
    for line in skills[-1]["result"].splitlines():
        if "read_file" not in line:
            continue
        for ticked in _TICKED.findall(line):
            if _NAMED_FILE.fullmatch(ticked.strip()):
                return ticked.strip()
        hit = _NAMED_FILE.search(line)
        if hit:
            return hit.group(1).strip()
    return None


def forced_log_line(call: dict) -> str:
    """The server-log line for a forced read: the tool's name, never its
    arguments, which carry an owner file path or a skill name (CodeQL, critic
    MOBILE-PARITY on #1251 @ 82db9b300)."""
    name = _name(call) or "a tool"
    return "  [oai-loop] reading before answering: %s" % name


_WHOLE = re.compile(r"\n\[Whole file: ([\d,]+) lines?\.\]$")
_PAGE = re.compile(r"\n\[Showing lines ([\d,]+)-([\d,]+) of [^\]]*\]$")


def number_lines(text):
    """A read_file page with its line numbers, for a local seat to read.

    Live 12-07 (offline acceptance check 3b): FridayWeaver read the file and
    quoted its fourth line as "the third line". A small model does not count
    lines reliably; it can copy a number. Only a page that ends with
    read_file's own note, and whose line count agrees with that note, is
    numbered ("3| text"); anything else (a refusal, an envelope, a cut page)
    comes back unchanged. The trace and every gate keep the original text."""
    if not isinstance(text, str):
        return text
    m = _WHOLE.search(text) or _PAGE.search(text)
    if not m:
        return text
    body, note = text[:m.start()], text[m.start():]
    lines = body.split("\n")
    nums = [int(g.replace(",", "")) for g in m.groups()]
    first = 1 if len(nums) == 1 else nums[0]
    expected = nums[0] if len(nums) == 1 else nums[1] - nums[0] + 1
    if len(lines) != expected:
        return text
    width = len(str(first + len(lines) - 1))
    return "\n".join(f"{first + i:>{width}}| {ln}" for i, ln in enumerate(lines)) + note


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


def prepare(system: str | None, tools: list | None, messages: list | None = None) -> tuple[str, list]:
    """(system, tools) for a local tool turn: the grounding note added once,
    and read_skill handed over when a skill matched this request (named in the
    system text or in the newest turn's context block, see _friday_texts)."""
    system = system or ""
    tools = list(tools or [])
    if not tools:
        return system, tools
    matched = matched_skill([{"role": "system", "content": system}, *(messages or [])])
    if NOTE_MARK not in system:
        system = system + NOTE_MARK + NOTE
    if matched and "read_skill" not in {_name(t) for t in tools}:
        schema = read_skill_schema()
        if schema:
            tools.append(schema)
    return system, tools
