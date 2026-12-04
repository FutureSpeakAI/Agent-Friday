"""Friday's own voice coming back through the mic, and "stop" while she speaks.

The mic stays open while Friday speaks, so talk-over can stop her
(voice_session `_watch_talk_over`). Over speakers that also means the ear can
transcribe her own words and start a turn on them. Two rules, both by words:

  * ECHO: while she is audible, or within TAIL_S of it, a transcript of at
    least MIN_ECHO_WORDS words is echo when nearly all of its words are among
    the lines she has just said (ECHO_WORDS) and they come in her order
    (ECHO_PAIRS of its word pairs are hers). A short reply is never echo, and
    the owner quoting her with words of their own is not echo either.
  * STOP: a whole utterance that is only a stop command ("stop", "wait",
    "cancel that", "Friday, stop"), heard while she is audible, stops her. A
    sentence that merely contains one of those words is not a command.

Held by tests/unit/test_voice_echo.py.
"""
from __future__ import annotations

import collections
import re

TAIL_S = 1.0
KEEP_LINES = 4
MIN_ECHO_WORDS = 3
ECHO_WORDS = 0.8
ECHO_PAIRS = 0.5

STOPS = frozenset({
    "stop", "wait", "cancel", "quiet", "be quiet", "hold on", "hang on", "shut up", "pause",
    "enough", "shush", "stop talking", "never mind", "nevermind",
})
_LEAD = frozenset({"hey", "friday", "okay", "ok", "oh", "no", "please", "um", "uh", "just"})
_TAIL = frozenset({"please", "friday", "now", "that", "it", "there"})
_CLAUSE = re.compile(r"[.,!?;:\u2014\u2013]+|\s-\s")
_WORD = re.compile(r"[a-z0-9']+")


def words(text: str) -> list:
    return _WORD.findall(str(text or "").lower().replace("’", "'"))


def _pairs(ws: list) -> set:
    return set(zip(ws, ws[1:]))


def is_stop(text: str) -> bool:
    """The whole utterance is a stop command."""
    said = words(text)
    ws = [w for i, w in enumerate(said) if i == 0 or w != said[i - 1]]     # "stop stop" is "stop"
    while ws and ws[0] in _LEAD:
        ws = ws[1:]
    while len(ws) > 1 and ws[-1] in _TAIL:
        ws = ws[:-1]
    return " ".join(ws) in STOPS


class EchoGuard:
    """The last few lines Friday said aloud, and whether a transcript is them."""

    def __init__(self, keep: int = KEEP_LINES):
        self._lines = collections.deque(maxlen=max(1, int(keep)))
        # Each kept line's clauses (split at . , ! ? ; : and dashes), as words.
        self._clauses = collections.deque(maxlen=max(1, int(keep)))

    def spoke(self, line: str) -> None:
        ws = words(line)
        if ws:
            self._lines.append(ws)
            self._clauses.append([c for c in (words(part) for part in _CLAUSE.split(str(line))) if c])

    def is_echo(self, heard: str, *, audible_recently: bool) -> bool:
        if not audible_recently:
            return False
        h = words(heard)
        if len(h) < MIN_ECHO_WORDS or not self._lines:
            return False
        said = [w for line in self._lines for w in line]
        vocab, pairs = set(said), set().union(*(_pairs(line) for line in self._lines))
        in_words = sum(w in vocab for w in h) / len(h)
        hp = list(zip(h, h[1:]))
        in_pairs = sum(p in pairs for p in hp) / len(hp)
        return in_words >= ECHO_WORDS and in_pairs >= ECHO_PAIRS

    def said(self, heard: str) -> bool:
        """True when `heard` is whole clauses of a line she just said, one or several in a
        row ("Hang on." in "Hang on, I'll check."; "okay wait" from "Okay, wait."): her own
        short phrase heard back is not the owner's stop. A word inside a longer clause
        ("stop" in "Tell me when to stop.") is not hers: the owner saying it is a stop."""
        h = words(heard)
        if not h:
            return False
        for cl in self._clauses:
            for i in range(len(cl)):
                run = []
                for c in cl[i:]:
                    run = run + c
                    if run == h:
                        return True
                    if len(run) >= len(h):
                        break
        return False
