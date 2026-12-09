"""services/voice_echo.py and its two uses in voice_session.

Echo: while Friday is audible, or just after, a transcript made of the words she
just said is her own voice coming back through the mic, and it starts no turn.
A short reply, or the owner quoting her and adding words of their own, is the
owner, and it does.

Stop: a whole utterance of "stop", "wait", "cancel" and the like, heard while she
is audible, stops her at the first partial that carries it, before the endpoint.
"""
from __future__ import annotations

import re

import pytest

from agent_friday.services import voice_echo as ve

SAID = "Turn left at the second light, then the cafe is on your right."


def _guard():
    g = ve.EchoGuard()
    g.spoke(SAID)
    return g


@pytest.mark.parametrize("heard", [
    "turn left at the second light then the cafe is on your right",
    "left at the second light then the cafe",            # the ear caught the middle
    "turn left at the second lights then the cafe is on you right",   # misheard words
])
def test_her_own_words_coming_back_are_echo(heard):
    assert _guard().is_echo(heard, audible_recently=True)


@pytest.mark.parametrize("heard", [
    "you said turn left at the light which one exactly",   # the owner quoting her, with words of their own
    "okay",                                                # a short reply is never echo
    "thanks",
    "what time does the cafe close",
    "",
])
def test_the_owner_is_not_echo(heard):
    assert not _guard().is_echo(heard, audible_recently=True)


def test_nothing_is_echo_once_she_has_been_quiet_a_while():
    assert not _guard().is_echo("turn left at the second light then the cafe", audible_recently=False)


def test_only_recent_lines_count():
    g = ve.EchoGuard(keep=2)
    g.spoke(SAID)
    g.spoke("Second line.")
    g.spoke("Third line.")
    assert not g.is_echo("turn left at the second light then the cafe", audible_recently=True)


@pytest.mark.parametrize("heard", ["stop", "Stop!", "wait", "cancel that", "Friday, stop.", "okay stop",
                                   "be quiet", "hold on", "shut up", "stop stop"])
def test_a_stop_word_is_a_stop(heard):
    assert ve.is_stop(heard)


@pytest.mark.parametrize("heard", ["don't stop the music", "wait until tomorrow to send it",
                                   "how do I cancel my subscription", "stopwatch", "", "the bus stop"])
def test_a_sentence_that_contains_a_stop_word_is_not_a_stop(heard):
    assert not ve.is_stop(heard)


# ── in the voice session ────────────────────────────────────────────────────

class _Sent(list):
    def __call__(self, msg):
        self.append(msg)


class _VAD:
    _buf = bytearray()
    _in_speech = False

    def __init__(self):
        self.next = None

    def feed(self, pcm):
        out, self.next = self.next, None
        return out


class _Ear:
    def __init__(self, text):
        self.text = text

    def transcribe(self, pcm, **k):
        return self.text


@pytest.fixture
def session(monkeypatch):
    from agent_friday.services import voice_session as vs
    sent = _Sent()
    s = vs.VoiceSession(sent, ear=_Ear(""), mouth=None, vad=_VAD(), generate=lambda *a, **k: "")
    turns = []
    monkeypatch.setattr(s, "spawn_turn", lambda text, **k: turns.append(text))
    barges = []
    monkeypatch.setattr(s, "barge", lambda source="escape": barges.append(source))
    yield s, sent, turns, barges
    s.done.set()


def _hear(s, text):
    s.ear.text = text
    s.vad.next = b"\x00\x00" * 16000      # one second, endpointed
    s.feed_audio(b"")


def test_an_echo_starts_no_turn_and_the_owner_still_does(session):
    s, sent, turns, _ = session
    s.echo.spoke(SAID)
    s._client_speaking(True)
    _hear(s, "turn left at the second light then the cafe is on your right")
    assert turns == []
    _hear(s, "what time does the cafe close")
    assert turns == ["what time does the cafe close"]


def test_a_stop_while_she_speaks_barges_and_starts_no_turn(session):
    s, sent, turns, barges = session
    s._client_speaking(True)
    _hear(s, "stop")
    assert barges == ["stop-word"] and turns == []


def test_a_stop_in_a_partial_barges_before_the_endpoint(session):
    s, sent, turns, barges = session
    s._client_speaking(True)
    s._on_partial("wait")
    assert barges == ["stop-word"]
    s._client_speaking(False)
    s._audible_end = -1e9
    s._on_partial("wait")
    assert barges == ["stop-word"], "when she is silent, 'wait' is just a word"



@pytest.fixture
def real_barge(monkeypatch):
    """The session with its REAL barge(): what a stop does to the rest of the utterance."""
    from agent_friday.services import voice_session as vs
    sent = _Sent()
    s = vs.VoiceSession(sent, ear=_Ear(""), mouth=None, vad=_VAD(), generate=lambda *a, **k: "")
    turns = []
    monkeypatch.setattr(s, "spawn_turn", lambda text, **k: turns.append(text))
    yield s, sent, turns
    s.done.set()


def test_a_stop_that_barged_on_a_partial_is_not_a_turn_when_its_final_arrives(real_barge):
    s, sent, turns = real_barge
    s._client_speaking(True)
    s._on_partial("stop")
    _hear(s, "stop")
    assert turns == [], "Friday stopped; 'stop' must not then be answered"
    assert any(m.get("type") == "interrupted" for m in sent if isinstance(m, dict))
    _hear(s, "what is next on my list")
    assert turns == ["what is next on my list"]


def test_after_a_stop_the_owner_s_next_words_still_start_a_turn(real_barge):
    s, sent, turns = real_barge
    s._client_speaking(True)
    s._on_partial("stop")
    _hear(s, "stop and tell me the weather instead")
    assert turns == ["stop and tell me the weather instead"]


@pytest.mark.parametrize("line, heard", [("Hang on.", "hang on"), ("Okay, wait.", "okay wait"),
                                         ("Never mind.", "never mind")])
def test_her_own_stop_phrase_heard_back_does_not_stop_her(session, line, heard):
    s, sent, turns, barges = session
    s.echo.spoke(line)
    s._client_speaking(True)
    s._on_partial(heard)
    _hear(s, heard)
    assert barges == [] and turns == []


def test_the_owner_s_stop_still_stops_her_after_she_said_a_stop_phrase(session):
    s, sent, turns, barges = session
    s.echo.spoke("Hang on.")
    s._client_speaking(True)
    s._on_partial("stop")
    assert barges == ["stop-word"]


def test_a_stop_through_the_streaming_ear_barges_at_its_first_partial(session):
    s, sent, turns, barges = session

    class _StreamEar:
        def feed(self, pcm):
            return ("stop", False)
    s.stream_ear = _StreamEar()
    s._client_speaking(True)
    s._stream_feed(b"\x00\x00" * 160)
    assert barges == ["stop-word"]


def test_her_words_in_another_order_are_not_her_echo():
    g = ve.EchoGuard()
    g.spoke("turn left at the second light then the cafe is on your right")
    assert g.is_echo("turn left at the second light", audible_recently=True)
    assert not g.is_echo("light second the at left turn", audible_recently=True)
    assert not g.is_echo("right your on is cafe the then", audible_recently=True)


def test_said_matches_only_a_run_of_her_words_in_her_order():
    g = ve.EchoGuard()
    g.spoke("Hang on, I'll check.")
    assert g.said("hang on") and g.said("I'll check")
    assert not g.said("on hang") and not g.said("stop") and not g.said("")


# ── a stop is hers only when it is one of her whole clauses ─────────────────

@pytest.mark.parametrize("line, heard", [("Tell me when to stop.", "stop"),
                                         ("Let me know if you want me to wait.", "wait"),
                                         ("Say cancel and I'll drop it.", "cancel")])
def test_the_owner_s_stop_counts_even_when_her_line_used_that_word(session, line, heard):
    s, sent, turns, barges = session
    s.echo.spoke(line)
    s._client_speaking(True)
    s._on_partial(heard)
    assert barges == ["stop-word"]


def test_an_empty_final_after_a_stop_leaves_no_stop_pending(real_barge):
    s, sent, turns = real_barge
    s._client_speaking(True)
    s._on_partial("stop")
    _hear(s, "")                      # the stop's own utterance comes back with no words
    s._client_speaking(False)
    s._audible_end = -1e9
    _hear(s, "stop")                  # a new utterance: the owner's real "stop" is a turn again
    assert turns == ["stop"]


def _clauses(line):
    return [ve.words(p) for p in re.split(r"[.,!?;:]+", line) if ve.words(p)]


def test_every_small_case_of_her_lines_what_is_heard_and_audibility(monkeypatch):
    """A partial barges exactly when she is audible, it is a stop, and it is not one of
    her own whole clauses, over every combination of these lines, phrases and states."""
    from agent_friday.services import voice_session as vs
    lines = ["Hang on.", "Okay, wait.", "Never mind.", "Tell me when to stop.",
             "Let me know if you want me to wait.", "Hang on, I'll check.", "Here is the plan."]
    heard = ["stop", "wait", "hang on", "never mind", "okay wait", "cancel",
             "tell me when to stop", "here is the plan", "hello there"]
    checked = 0
    for said in [[]] + [[l] for l in lines] + [[a, b] for a in lines for b in lines if a != b]:
        for h in heard:
            for audible in (False, True):
                s = vs.VoiceSession(_Sent(), ear=_Ear(""), mouth=None, vad=_VAD(), generate=lambda *a, **k: "")
                barges = []
                monkeypatch.setattr(s, "barge", lambda source="escape": barges.append(source))
                for l in said:
                    s.echo.spoke(l)
                s._client_speaking(audible)
                if not audible:
                    s._audible_end = -1e9
                s._on_partial(h)
                hw = ve.words(h)
                hers = any(sum(cl[i:j], []) == hw for l in said for cl in [_clauses(l)]
                           for i in range(len(cl)) for j in range(i + 1, len(cl) + 1))
                want = audible and ve.is_stop(h) and not hers
                assert (barges == ["stop-word"]) == want, (said, h, audible)
                s.done.set()
                checked += 1
    assert checked > 700
