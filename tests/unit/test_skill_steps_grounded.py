"""A local seat that reads a skill answers from the skill's steps, or says it
didn't run them. Live 12-09 11:29, FridayWeaver 2.0, "Go ahead and start my
day, please.": read_skill(start_my_day) was the only tool that ran, and the
reply listed a calendar, four unread emails and a "live" news search that
never happened. Synthetic fixtures only."""
from __future__ import annotations

import json
from types import SimpleNamespace

from agent_friday.services import local_grounding as lg

CHAIN = ["read_file", "run_command", "find_calendar_events", "search_email",
         "search_news", "navigate_to"]
# Long enough that the trace's 2,000-character clip loses the tool_chain, as
# the real start_my_day does; a templated read_file path that must not be opened.
BODY = ("Run the fixture morning routine:\n\n"
        "0. read_file the newest C:/Users/me/.friday/front_pages/YYYY-MM-DD-morning.json.\n"
        "1. CALENDAR: find_calendar_events for today.\n"
        "2. EMAIL: search_email, unread only.\n"
        "3. NEWS: search_news for the owner's topics.\n" + "Keep it short. " * 200)
SKILL = SimpleNamespace(name="fixture_morning", body=BODY, tool_chain=CHAIN)
INVENTED = ("Calendar: nothing today.\nEmail: Fixture Sender Alpha about the fleet schedule; "
            "Invoice #0000 from Fixture Analytics.\nNews: I performed a live search.")


def _call(name, args=None, cid="c"):
    return {"id": cid, "type": "function",
            "function": {"name": name, "arguments": json.dumps(args or {})}}


def _round(content="", calls=None):
    msg = {"content": content}
    if calls:
        msg["tool_calls"] = calls
    return {"choices": [{"message": msg, "finish_reason": "tool_calls" if calls else "stop"}],
            "usage": {"prompt_tokens": 5, "completion_tokens": 2}}


def _drive(monkeypatch, rounds):
    from agent_friday import skill_registry
    from agent_friday.services import agent as ag
    from agent_friday.services import compaction
    import agent_friday.core as core
    monkeypatch.setattr(core, "_load_settings", lambda *a, **k: {})
    monkeypatch.setattr(ag, "_get_vault_control", lambda *a, **k: None, raising=False)
    monkeypatch.setattr(compaction, "compress_new_output", lambda m, s, **k: m)
    monkeypatch.setattr(compaction, "maybe_compact", lambda m, **k: m)
    monkeypatch.setattr(skill_registry, "get_skill",
                        lambda n, dirs=None: SKILL if n == SKILL.name else None)
    ran = []

    def execute(name, args, **k):
        ran.append(name)
        if name == "read_skill":
            return json.dumps({"found": True, "name": SKILL.name, "procedure": BODY,
                               "tool_chain": CHAIN})
        return "[fixture %s: 0 results]" % name

    monkeypatch.setattr(ag, "_execute_tool", execute)
    sent = []

    def send_fn(convo, tools, **over):
        sent.append([dict(m) for m in convo])
        return rounds[min(len(sent), len(rounds)) - 1]

    tools = [{"type": "function", "function": {"name": n, "parameters": {"type": "object", "properties": {}}}}
             for n in ["read_skill", *CHAIN]]
    text, trace = ag._oai_agentic_loop([{"role": "user", "content": "start my day"}], tools, send_fn,
                                       provider="local", model="m", session_ctx={})
    return text, trace, sent, ran


def test_a_skill_read_and_nothing_else_run_is_not_answered_from_memory(monkeypatch):
    """Today's behaviour, replayed: read_skill, then an invented briefing, twice."""
    text, _trace, sent, ran = _drive(monkeypatch, [
        _round(calls=[_call("read_skill", {"name": SKILL.name})]),
        _round(INVENTED), _round(INVENTED)])
    assert ran == ["read_skill"]
    assert "Fixture Sender Alpha" not in text and "live search" not in text
    assert "didn't run any of its steps" in text
    for name in ("find_calendar_events", "search_email", "search_news"):
        assert name in text
    nudges = [m for m in sent[-1] if m.get("role") == "user" and lg.SKILL_NUDGE_MARK in str(m.get("content"))]
    assert len(nudges) == 1, "sent back to the steps once, not in a loop"


def test_the_seat_that_runs_the_steps_after_the_nudge_answers_from_them(monkeypatch):
    text, _trace, _sent, ran = _drive(monkeypatch, [
        _round(calls=[_call("read_skill", {"name": SKILL.name})]),
        _round(INVENTED),
        _round(calls=[_call("read_file", {"path": "C:/Users/me/.friday/front_pages/2026-12-09-morning.json"}, cid="f"),
                      _call("find_calendar_events", cid="a"), _call("search_email", cid="b"),
                      _call("search_news", cid="d")]),
        _round("No events, no unread mail, no news today.")])
    assert ran == ["read_skill", "read_file", "find_calendar_events", "search_email", "search_news"]
    assert text == "No events, no unread mail, no news today."


def test_a_source_it_never_checked_is_named_under_the_answer(monkeypatch):
    text, _trace, _sent, _ran = _drive(monkeypatch, [
        _round(calls=[_call("read_skill", {"name": SKILL.name})]),
        _round(calls=[_call("find_calendar_events")]),
        _round("No events today."), _round("No events today.")])
    assert text.startswith("No events today.")
    assert "Not checked this turn: read_file, search_email, search_news" in text


def test_a_turn_that_follows_the_skill_is_left_alone(monkeypatch):
    text, _trace, sent, _ran = _drive(monkeypatch, [
        _round(calls=[_call("read_skill", {"name": SKILL.name})]),
        _round(calls=[_call("read_file", {"path": "C:/Users/me/.friday/front_pages/2026-12-09-morning.json"}, cid="f"),
                      _call("find_calendar_events", cid="a"), _call("search_email", cid="b"),
                      _call("search_news", cid="d")]),
        _round("All quiet.")])
    assert text == "All quiet."
    assert not any(lg.SKILL_NUDGE_MARK in str(m.get("content")) for m in sent[-1])


# ── the helpers on their own ──────────────────────────────────────────────

def _trace_with_skill(*names, result=None):
    read = {"name": "read_skill", "input": {"name": SKILL.name},
            "result": result if result is not None else json.dumps({"found": True})[:2000]}
    return [read, *({"name": n, "input": {}, "result": "ok"} for n in names)]


def test_the_skill_is_looked_up_again_because_the_trace_is_clipped(monkeypatch):
    from agent_friday import skill_registry
    monkeypatch.setattr(skill_registry, "get_skill", lambda n, dirs=None: SKILL)
    gap = lg.skill_sources_not_run(_trace_with_skill())
    assert gap == {"skill": SKILL.name, "ran_any": False,
                   "missing": ["read_file", "find_calendar_events", "search_email", "search_news"]}


def test_friday_prefetch_does_not_count_as_following_the_skill(monkeypatch):
    from agent_friday import skill_registry
    monkeypatch.setattr(skill_registry, "get_skill", lambda n, dirs=None: SKILL)
    trace = _trace_with_skill() + [{"name": "read_file", "input": {}, "result": "x", "prefetched": True}]
    assert lg.skill_sources_not_run(trace)["ran_any"] is False


def test_no_skill_or_no_source_steps_means_no_gap(monkeypatch):
    from agent_friday import skill_registry
    assert lg.skill_sources_not_run([]) is None
    monkeypatch.setattr(skill_registry, "get_skill",
                        lambda n, dirs=None: SimpleNamespace(name="w", body="", tool_chain=["send_email"]))
    assert lg.skill_sources_not_run(_trace_with_skill()) is None


def test_a_templated_path_in_a_skill_is_not_opened_as_written(monkeypatch):
    from agent_friday import skill_registry
    monkeypatch.setattr(skill_registry, "get_skill", lambda n, dirs=None: SKILL)
    assert lg.skill_step_file(_trace_with_skill()) is None


# ── Voice: its own tool loop (voice_front.run_turn / Gemini Live), checked
# when the spoken turn is flushed (voice_engine.guard_voice_reply).

def _voice_session(monkeypatch, names):
    from agent_friday import skill_registry
    from agent_friday.services import voice_engine as ve
    monkeypatch.setattr(skill_registry, "get_skill",
                        lambda n, dirs=None: SKILL if n == SKILL.name else None)
    session = {}
    ve._note_voice_receipts(session, [
        {"name": n, "input": {"name": SKILL.name} if n == "read_skill" else {},
         "result": (json.dumps({"found": True, "name": SKILL.name, "procedure": BODY})
                    if n == "read_skill" else "[fixture %s: 0 results]" % n)}
        for n in names])
    return ve, session


def test_a_spoken_start_my_day_from_memory_is_saved_honestly_and_corrected_aloud(monkeypatch):
    ve, session = _voice_session(monkeypatch, ["read_skill"])
    text, findings, _receipts = ve.guard_voice_reply(session, INVENTED)
    assert "Fixture Sender Alpha" not in text and "didn't run any of its steps" in text
    gap = [f for f in findings if f.get("kind") == "skill_steps_not_run"]
    assert len(gap) == 1 and "wasn't checked" in gap[0]["rewrite"]


def test_voice_tools_for_the_same_source_count_as_the_step(monkeypatch):
    ve, session = _voice_session(monkeypatch, ["read_skill", "read_file", "query_calendar",
                                               "check_email", "get_briefing"])
    text, findings, _receipts = ve.guard_voice_reply(session, "Calendar is clear; no unread mail.")
    assert text == "Calendar is clear; no unread mail."
    assert not [f for f in findings if f.get("kind") == "skill_steps_not_run"]
