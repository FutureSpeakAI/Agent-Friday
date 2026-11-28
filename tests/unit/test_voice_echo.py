"""services/voice_echo.py and its two uses in voice_session.

Echo: while Friday is audible, or just after, a transcript made of the words she
just said is her own voice coming back through the mic, and it starts no turn.
A short reply, or the owner quoting her and adding words of their own, is the
owner, and it does.

Stop: a whole utterance of "stop", "wait", "cancel" and the like, heard while she
is audible, stops her at the first partial that carries it, before the endpoint.
"""
from __future__ import annotations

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
