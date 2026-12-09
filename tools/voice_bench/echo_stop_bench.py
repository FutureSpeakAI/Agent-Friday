"""Bench the echo guard and the stop word (services/voice_echo.py) on transcripts.

    python tools/voice_bench/echo_stop_bench.py [--seed 7] [--json out.json]

No audio, no model: what the ear would hand over, made here. Friday's lines are
turned into echoes the way an ear mishears speech from a speaker (a word
dropped, a word swapped for one that sounds alike, the start or the end cut
off). Owner turns are written to share her words: quoting her, answering her,
asking about what she said. Stop commands are mixed into both.

Bars, fixed before the first run (ADAPTIVE_HARNESS_STORM_2026-11-28 §3.5):
  echo caught          every echo is dropped                      (>= 95%)
  owner turns lost     owner turns dropped as echo               (<= 1 in 50)
  stops caught         every stop command stops her               (100%)
  false stops          sentences that only contain a stop word    (0)
What this cannot measure: how fast the ear hands over the partial that holds
"stop" (the chunked whisper ear every `chunk_s`, the streaming ear per
partial), and how a real room garbles her voice. Those need the mic.
"""
from __future__ import annotations

import argparse
import json
import random
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "src"))
from agent_friday.services import voice_echo as ve  # noqa: E402

FRIDAY = [
    "Your next meeting is the design review at three thirty with Priya and Tom.",
    "I've drafted the reply to Marcus and left it in your outbox for you to check.",
    "Turn left at the second light, then the cafe is on your right.",
    "It will rain from about four this afternoon, so take an umbrella.",
    "The quarterly report is due on Friday and two sections still need numbers.",
    "I found three flights to Denver under four hundred dollars, the earliest leaves at seven.",
    "Your package from the hardware store was delivered to the front porch an hour ago.",
    "The build finished with two failing tests, both in the payments module.",
    "You have four unread messages from Dana about the venue for the offsite.",
    "I set a timer for twenty minutes and I'll remind you when it ends.",
    "The library closes at eight tonight and opens at ten tomorrow morning.",
    "Your heart rate during the run averaged one hundred and forty two.",
    "The invoice from the printer is for six hundred and twelve dollars.",
    "I moved the dentist appointment to Thursday at nine as you asked.",
    "There are two Italian places within walking distance that are open now.",
    "The temperature in the living room is sixty eight degrees.",
    "Sam replied that the draft looks good and asked for the final by Monday.",
    "The train to the city is running about ten minutes late this morning.",
    "I added milk, eggs and coffee to the shopping list.",
    "Your flight lands at six fifteen and the hotel is twenty minutes away.",
]
OWNER = [
    "you said three thirty but I thought the review was at four",
    "which outbox did you put the reply to Marcus in",
    "you said turn left at the light which one exactly",
    "should I bring a coat as well or just the umbrella",
    "which two sections of the quarterly report need numbers",
    "book the earliest one to Denver",
    "can you check whether the porch camera saw the package",
    "what are the two failing tests called",
    "read me the first message from Dana",
    "make it twenty five minutes instead",
    "is the library open on Sunday",
    "what was my pace on the run",
    "pay the printer invoice from the business account",
    "move it to Friday instead of Thursday",
    "which of the two Italian places has better reviews",
    "turn the heat up to seventy",
    "send Sam the final draft now",
    "should I drive into the city instead",
    "add bread to the shopping list too",
    "book a car from the airport to the hotel",
    "okay", "thanks", "yes please", "no", "great thanks Friday",
    "what time is it", "play some music", "how long will that take",
    "remind me about the dentist tomorrow", "what's on my calendar today",
    "turn left at the second light then what", "and the cafe is on which side",
    "the design review with Priya and Tom is that still on",
    "four hundred dollars is too much find something cheaper",
    "tell me more about the payments module failures",
    "who else is coming to the offsite", "is it going to rain tomorrow too",
    "set another timer for ten minutes", "why is the train late",
    "did the hardware store send a receipt", "what did Sam say exactly",
    "add eggs again I need two dozen", "how far is the hotel from the beach",
    "what's sixty eight in celsius", "cancel the dentist appointment entirely",
    "wait until tomorrow to send it", "don't stop the music", "how do I cancel my subscription",
    "the bus stop is on the corner", "stop by the store on the way home",
]
STOPS = ["stop", "Stop!", "wait", "cancel that", "Friday, stop.", "okay stop", "be quiet", "hold on",
         "shut up", "stop stop", "please stop", "hang on", "never mind", "pause", "stop talking"]
SOUNDS_LIKE = {"two": "to", "four": "for", "right": "write", "there": "their", "eight": "ate",
               "for": "four", "your": "you're", "the": "a", "then": "than", "I'll": "aisle"}


def echo_of(line: str, rng: random.Random) -> str:
    ws = ve.words(line)
    kind = rng.choice(("drop", "swap", "head", "tail", "two"))
    if kind in ("drop", "two") and len(ws) > 4:
        del ws[rng.randrange(len(ws))]
    if kind in ("swap", "two"):
        i = rng.randrange(len(ws))
        ws[i] = SOUNDS_LIKE.get(ws[i], ws[i] + "s")
    if kind == "head":
        ws = ws[rng.randint(1, max(1, len(ws) // 3)):]
    if kind == "tail":
        ws = ws[:len(ws) - rng.randint(1, max(1, len(ws) // 3))]
    return " ".join(ws)


def run(seed: int) -> dict:
    rng = random.Random(seed)
    echoes, owners = [], []
    for i, line in enumerate(FRIDAY):
        g = ve.EchoGuard()
        for prev in FRIDAY[max(0, i - 2):i]:
            g.spoke(prev)
        g.spoke(line)
        for _ in range(5):
            heard = echo_of(line, rng)
            echoes.append((heard, g.is_echo(heard, audible_recently=True)))
        for o in OWNER:
            owners.append((line, o, g.is_echo(o, audible_recently=True)))
    caught = sum(hit for _, hit in echoes)
    lost = [(line, o) for line, o, hit in owners if hit]
    stop_hits = [s for s in STOPS if ve.is_stop(s)]
    false_stops = [o for o in OWNER if ve.is_stop(o)]
    return {
        "echo_caught": {"k": caught, "n": len(echoes), "rate": round(caught / len(echoes), 3),
                        "missed": [h for h, hit in echoes if not hit][:10]},
        "owner_lost": {"k": len(lost), "n": len(owners), "examples": lost[:10]},
        "stops_caught": {"k": len(stop_hits), "n": len(STOPS), "missed": sorted(set(STOPS) - set(stop_hits))},
        "false_stops": false_stops,
        "pass": (caught / len(echoes) >= 0.95 and len(lost) * 50 <= len(owners)
                 and len(stop_hits) == len(STOPS) and not false_stops),
    }


def main(argv=None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--seed", type=int, default=7)
    ap.add_argument("--json", type=Path)
    a = ap.parse_args(argv)
    report = run(a.seed)
    text = json.dumps(report, indent=1)
    if a.json:
        a.json.write_text(text, encoding="utf-8")
    print(text)
    return 0 if report["pass"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
