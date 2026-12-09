"""The streamed local voice turn (voice-system-clean-sheet.md §4.2, §6).

One :class:`VoiceSession` per socket. The route (``routes/voice.py``) does
auth, builds the session with the proven engines from the manifest and a few
route-owned hooks, then feeds it client frames; everything about the turn
lives here so it can be tested without a socket, a model or a GPU.

The turn is overlapped end to end:

* **Ear** — the VAD endpointer opens/closes the utterance. While speech is
  open, every ``chunk_s`` (2 s) window is transcribed speculatively and sent
  as ``partial_transcript``; at close a short utterance (<= ``rejoin_s``) is
  re-transcribed whole (cheap, and the chunk seams are the accuracy risk), a
  long one transcribes only its tail and the pieces are joined.
* **Mind** — the agentic pipeline streams text deltas (``on_text_delta``)
  through :class:`DeltaFilter` (drops channel/tool-call markup) into the
  :class:`ClauseChunker`, so the first clause synthesizes while the model is
  still writing. ``prefill_tokens`` (llama-server ``timings.prompt_n``) goes
  into the receipt.
* **Mouth** — each clause is one job on the session's speaker thread (a GPU
  worker serialises its own jobs; the ``GpuQueue`` orders them against the
  ear). A clause the primary mouth fails on is spoken by Piper — the
  clause-fallback rule — announced once per session as ``error-nonfatal``.
* **Barge** — Escape (``barge`` frame) or the user talking over Friday. Talk-
  over is judged by an echo-aware detector (the route injects the Gemini Live
  bridge's ``LiveBargeDetector``) fed the mic only while her voice is playing:
  the client's ``speaking`` frames when it sends them, else an estimate from
  the audio already sent. A barge sends ``interrupted`` first (no audio of
  the turn follows it), cancels queued clauses, flags the running one, tells
  the mind to stop, and ends the turn without waiting for the mind, so the
  next turn starts at once. The receipt is marked ``aborted`` and the turn
  records only what she actually said.

Frames sent (§6.2): kept — ``status``, ``input_transcript``, ``text``,
``audio``, ``turn_end``, ``voice_turn_done``, ``interrupted``, ``hb``,
``error``, ``action``, ``context_reach``; new — ``manifest``, ``contract``,
``stage``, ``partial_transcript``, ``error-nonfatal``, ``turn_receipt``.
"""
from __future__ import annotations

import array
import base64
import logging
import math
import queue
import re
import threading
import time
import unicodedata
import uuid

log = logging.getLogger("friday.voice_session")

ASR_RATE = 16000
PLAYBACK_RATE = 24000
PLAYBACK_CHUNK_BYTES = 9600
#: Friday's playback is mono PCM16: two bytes per sample.
PLAYBACK_BYTES_PER_S = PLAYBACK_RATE * 2
#: Refractory period between talk-over barges (the Live bridge's value).
BARGE_COOLDOWN_S = 1.5

# The first-token deadline (same ethos as the cloud path's 5 s slow-warn and
# 20 s hard limit). Spoken lines are fixed text, never an exception string.
#: Said once when the mind has not produced a word by the filler deadline.
FILLER_LINE = "Hang on."
#: Said when the mind has produced nothing by the abort deadline; the
#: generation is cancelled and the receipt records ``deadline_hit``.
DEADLINE_LINE = ("That's taking my local mind too long, so I've stopped it. "
                 "Ask me again, or switch me to cloud voice.")
#: Said when the mind fails outright (a dead or refused seat).
MIND_FAILED_LINE = ("My local voice brain didn't answer that. Give me a second, "
                    "or switch me to cloud voice.")

STATES = ("idle", "proving", "ready", "refused", "listening", "hearing",
          "thinking", "acting", "speaking")


# ═══════════════════════════════════════════════════════════════════════════
#  Text plumbing
# ═══════════════════════════════════════════════════════════════════════════

_CLAUSE_END = ".!?;:"
_MARKUP_OPEN = "<|"
_MARKUP_CLOSE = "|>"
#: The opening phrase of a fence around untrusted content, matched on normalised text (compatibility forms and
#: invisible characters removed) at the start of a "[" candidate.
_FENCE_OPEN = re.compile(
    r"\[\s*(?:(?:document|web[\s_\-]*page)[\s_\-]*content[\s_\-]*below"
    r"|end[\s_\-]*of[\s_\-]*(?:(?:document|web[\s_\-]*page)[\s_\-]*)?content)", re.I)
#: A "[" candidate that is still only letters and spaces and could yet become an opener.
_FENCE_PREFIX = re.compile(r"\[[a-z\s_\-]*", re.I)
_FENCE_PROBE = 48
_FENCE_INVISIBLE = re.compile("[\u00ad\u200b-\u200f\u202a-\u202e\u2060-\u2064\ufeff]")


class DeltaFilter:
    """Drop channel / tool-call markup from a token stream.

    The gemma4 e-series emits tool calls and thoughts inside the assistant
    text (``<|tool_call>call:…<tool_call|>``, ``<|channel>…<channel|>``).
    Everything from an opening ``<|`` to the matching ``|>`` is withheld; a
    marker split across deltas is handled by holding a trailing ``<``.
    Text BEFORE the first marker (the announcement sentence) passes through,
    which is exactly what the choreography wants audible before the tool.
    """

    def __init__(self):
        self._hold = ""
        self._in_markup = False
        self._fence_hold = ""
        self._in_fence = False
        self._fence_depth = 0

    def feed(self, delta: str) -> str:
        return self._fence(self._markup(delta))

    def _fence(self, s: str) -> str:
        """Mute the fence wording around untrusted content ("[document content below ... ]", "[web page content
        below ... ]", "[end of ... content ...]") from its opening phrase to its matching closing bracket, whatever
        the delta split. The clause chunker would cut that wording into clauses that each look innocent; here it is
        withheld whole. Linear in the input (indices, no re-slicing). Held by
        tests/unit/test_voice_wrapper_text_is_never_spoken.py."""
        s = self._fence_hold + s
        self._fence_hold = ""
        out = []
        n, p = len(s), 0
        while p < n:
            if self._in_fence:
                while p < n and self._fence_depth > 0:       # nested brackets inside the fence close in pairs
                    if s[p] == "[":
                        self._fence_depth += 1
                    elif s[p] == "]":
                        self._fence_depth -= 1
                    p += 1
                if self._fence_depth > 0:
                    break
                self._in_fence = False
                continue
            i = s.find("[", p)
            if i < 0:
                out.append(s[p:])
                break
            out.append(s[p:i])
            probe = _FENCE_INVISIBLE.sub("", unicodedata.normalize("NFKC", s[i:i + _FENCE_PROBE]))
            if _FENCE_OPEN.match(probe):
                self._in_fence = True
                self._fence_depth = 1
                p = i + 1
                continue
            if n - i < _FENCE_PROBE and "]" not in s[i:] and _FENCE_PREFIX.fullmatch(probe):
                self._fence_hold = s[i:]         # may still become an opener: wait for more text
                break
            out.append("[")
            p = i + 1
        return "".join(out)

    def _markup(self, delta: str) -> str:
        s = self._hold + (delta or "")
        self._hold = ""
        out = []
        while s:
            if self._in_markup:
                j = s.find(_MARKUP_CLOSE)
                if j < 0:
                    # keep the last char in case "|" arrives before ">"
                    self._hold = s[-1:] if s.endswith("|") else ""
                    return "".join(out)
                s = s[j + len(_MARKUP_CLOSE):]
                self._in_markup = False
                continue
            i = s.find(_MARKUP_OPEN)
            if i < 0:
                if s.endswith("<"):
                    out.append(s[:-1])
                    self._hold = "<"
                else:
                    out.append(s)
                return "".join(out)
            out.append(s[:i])
            s = s[i + len(_MARKUP_OPEN):]
            self._in_markup = True
        return "".join(out)

    def flush(self) -> str:
        h = self._hold
        self._hold = ""
        tail = self._fence("" if self._in_markup else h)
        held, self._fence_hold = self._fence_hold, ""
        return tail if self._in_fence else tail + held


class ClauseChunker:
    """Cut a token stream into speakable clauses (§4.2 mouth contract).

    Boundaries: ``. ! ? ; :`` (followed by whitespace or end), ``,`` after at
    least ``comma_words`` words, and a hard cut at ``hard_words`` words. Never
    yields an empty clause; ``flush()`` returns the remainder.
    """

    def __init__(self, comma_words: int = 18, hard_words: int = 48):
        self.comma_words = comma_words
        self.hard_words = hard_words
        self._buf = ""

    @staticmethod
    def _words(s: str) -> int:
        return len(s.split())

    def feed(self, delta: str) -> list[str]:
        self._buf += delta or ""
        out = []
        while True:
            cut = self._find_cut(self._buf)
            if cut is None:
                break
            clause, self._buf = self._buf[:cut].strip(), self._buf[cut:]
            # Preserve an available paragraph boundary for the mouth's breath
            # pause, while the returned words remain one natural phrase.
            paragraph = re.match(r"[ \t]*\n[ \t]*\n", self._buf)
            if paragraph and clause:
                clause += "\n\n"
                self._buf = self._buf[paragraph.end():]
            if clause:
                out.append(clause)
        return out

    def _find_cut(self, s: str):
        # A boundary is trusted only once the character AFTER it has arrived,
        # so "3.5", "10:30" and "e.g." do not cut mid-token; flush() takes the
        # remainder at the end of the stream.
        n = len(s)
        for i, ch in enumerate(s):
            nxt = s[i + 1] if i + 1 < n else None
            if ch in _CLAUSE_END:
                if nxt is None:
                    break
                if nxt.isspace():
                    return i + 1
                if ch in ".:" and nxt.isdigit():
                    continue                      # 3.5 / 10:30
                if ch == ".":
                    continue                      # e.g. / U.S. — wait for a space
                return i + 1
            if ch == ",":
                if nxt is not None and nxt.isspace() \
                        and self._words(s[:i]) >= self.comma_words:
                    return i + 1
        # Hard cut at hard_words, on a whitespace boundary, only when more
        # words have already arrived (so a clause at the limit still ends at its
        # punctuation rather than one word early).
        if self._words(s) > self.hard_words:
            k = 0
            for m in re.finditer(r"\S+", s):
                k += 1
                if k == self.hard_words:
                    return m.end()
        return None

    def flush(self) -> str | None:
        rest, self._buf = self._buf.strip(), ""
        return rest or None


def _pcm_rms(pcm: bytes) -> float:
    """RMS amplitude (0..32768) of mono PCM16 bytes."""
    samples = array.array("h")
    samples.frombytes(pcm[: len(pcm) - (len(pcm) % 2)])
    if not samples:
        return 0.0
    return math.sqrt(sum(s * s for s in samples) / len(samples))


# ═══════════════════════════════════════════════════════════════════════════
#  The session
# ═══════════════════════════════════════════════════════════════════════════

class VoiceSession:
    """See the module docstring.

    Parameters (all injectable; the route supplies the real ones):

    * ``send(obj) -> bool`` — one JSON frame to the client.
    * ``ear`` / ``mouth`` — engines (voice_workers ABCs); ``fallback_mouth``
      is Piper (or None) for the clause-fallback rule.
    * ``vad`` — a VADEndpointer-like object with ``feed``/``flush``/``_buf``.
    * ``generate(user_text, on_text_delta, cancel) -> str`` — the mind. The
      route binds ``_generate_agent`` with the prefix-stable system prompt.
    * ``hooks`` — optional callables: ``persist(user, agent, conversation_id)``,
      ``distill(turn_log)``, ``actions(user_text) -> list``,
      ``receipt() -> TurnReceipt | None``, ``timings() -> dict | None``.
    * ``manifest_snapshot`` — the dict sent as the ``manifest`` frame.
    * ``gpu_queue`` — a GpuQueue (or None to run every job on the speaker
      thread directly).
    * ``barge_detector`` — talk-over detector with ``reset_turn(now)``,
      ``feed(rms, chunk_ms, now) -> bool`` and ``sustained``; None turns
      talk-over off (Escape still barges). ``rms(pcm) -> float`` is the level
      it was tuned against.
    """

    def __init__(self, send, *, ear, mouth, vad, generate, fallback_mouth=None,
                 hooks=None, manifest_snapshot=None, contract=None,
                 gpu_queue=None, session_id=None, chunk_s: float = 2.0,
                 rejoin_s: float = 8.0, clock=time.monotonic,
                 barge_detector=None, rms=None,
                 barge_cooldown_s: float = BARGE_COOLDOWN_S,
                 first_token_filler_s: float | None = None,
                 first_token_abort_s: float | None = None,
                 stream_ear=None, delivery_session=None):
        self.send = send
        self.ear = ear
        self.mouth = mouth
        self.fallback_mouth = fallback_mouth
        self.vad = vad
        self.generate = generate
        self.hooks = dict(hooks or {})
        self.manifest_snapshot = manifest_snapshot
        self.contract = contract or {}
        self.gpu_queue = gpu_queue
        self.session_id = session_id or uuid.uuid4().hex[:8]
        self.chunk_s = float(chunk_s)
        self.rejoin_s = float(rejoin_s)
        self._clock = clock
        self.state = "idle"
        self.done = threading.Event()
        self.turn_log: list = []
        # What she last said aloud, as heard (after a barge, only the heard
        # part): "say that again" speaks it again with no model call.
        self.last_spoken: str = ""
        self._heard_confs: list = []
        self.last_heard_confidence = None
        self.conversation_id = None
        self.delivery_session = delivery_session if delivery_session is not None else {}
        from agent_friday.services.voice_delivery import initialize_session_preferences
        # The route supplies its settings snapshot; direct injectable sessions
        # use adaptive defaults and never resolve providers during construction.
        initialize_session_preferences(self.delivery_session, {})
        self._turn_lock = threading.Lock()
        self._turn_seq = 0
        self._current_turn = None       # dict per turn
        self._notified: set = set()
        self._fallback_announced = False
        self._speak_q: "queue.Queue" = queue.Queue()
        self._speaker = threading.Thread(target=self._speak_loop, daemon=True,
                                         name=f"voice-speaker-{self.session_id}")
        self._speaker.start()
        # chunked ear state
        self._chunk_bytes = int(self.chunk_s * ASR_RATE * 2)
        self._chunk_pos = 0
        self._partials: list = []
        self._hearing = False
        self.stage_state = {"ear": "idle", "mind": "idle", "mouth": "idle"}
        self.last_receipt: dict | None = None
        # Talk-over. Only the receive thread feeds or resets the detector.
        self.barge_detector = barge_detector
        self._rms = rms or _pcm_rms
        self.barge_cooldown_s = float(barge_cooldown_s)
        self._last_barge = None
        # When each barge landed, and what each finished turn fully sent to
        # the client: `line_delivered` answers whether a fixed line was
        # emitted whole and not cut (the voice card readback, routes/voice.py).
        self._barge_times: list = []
        self._turn_records: dict = {}
        # The playback window: the client's own `speaking` reports once it
        # has sent one, else an estimate from the audio bytes already sent.
        self._client_signal_seen = False
        self._client_playing = False
        self._est_play_end = 0.0
        self._est_window_open = False
        # Her own words coming back through the mic, and "stop" while she
        # speaks (services/voice_echo.py). `_audible_end` is when the client
        # last reported her playback ending.
        from agent_friday.services.voice_echo import EchoGuard
        self.echo = EchoGuard()
        self._audible_end = 0.0
        # A stop that barged on a partial: the same utterance's final transcript
        # is that stop again, and starts no turn.
        self._stop_barged = False
        # Held while an audio frame is checked and sent, and while a barge
        # cancels the turn and sends `interrupted`: the client reopens its
        # playback gate on `interrupted`, so a later frame of the turn would
        # play.
        self._audio_lock = threading.Lock()
        # First-token deadline: a filler line, then an honest abort. None or
        # 0 turns each off.
        self.first_token_filler_s = float(first_token_filler_s or 0) or None
        self.first_token_abort_s = float(first_token_abort_s or 0) or None
        # The streaming ear (voice_ear_stream.StreamingEar) when there is one:
        # true partials while the owner speaks, the final at the endpoint.
        # Without it, the whisper ear's 2-second windows stand in.
        self.stream_ear = stream_ear
        self._speculating = threading.Lock()
        # Results that finish after the turn that asked for them (a delegated
        # task, the deeper mind's answer) arrive over services/
        # voice_live_channel and are spoken between turns, never over one.
        self._inject_q: "queue.Queue" = queue.Queue()
        # The Local AI queue (services/background_gate). An open call is a
        # "voice-call": the owner is here, so deferrable work (wiki notes and
        # the like) waits for the call to end and for idle. Each TURN is a
        # "voice" interaction (see run_turn): while one is in progress no
        # background job starts and a running one pauses before its next
        # model call. Between turns, time-bound jobs and work handed off in
        # this call may use the seat, one at a time.
        try:
            import weakref as _weakref
            from agent_friday.services import background_gate as _bg
            _me = _weakref.ref(self)

            def _alive():
                s = _me()
                return s is not None and not s.done.is_set()
            _bg.interactive_begin("voice-session:" + str(self.session_id),
                                  _bg.KIND_VOICE_CALL, alive=_alive)
        except Exception:
            pass

    # ── frames ───────────────────────────────────────────────────────────

    def _status(self, text: str) -> None:
        self.send({"type": "status", "text": text})

    def _set_state(self, state: str) -> None:
        self.state = state

    def stage(self, stage: str, state: str, detail: str = "") -> None:
        self.stage_state[stage] = state
        self.send({"type": "stage", "stage": stage, "state": state, "detail": detail})

    def notify_once(self, code: str, message: str, action=None) -> None:
        """§6.2 ``error-nonfatal``: one notice per code per session."""
        if code in self._notified:
            return
        self._notified.add(code)
        self.send({"type": "error-nonfatal", "code": code, "message": message,
                   "action": action})

    def start(self) -> None:
        """Session-start frames: manifest, contract (+ context_reach alias)."""
        if self.manifest_snapshot is not None:
            self.send({"type": "manifest", **self.manifest_snapshot})
        c = dict(self.contract)
        self.send({"type": "contract", "engine": "local", **c})
        self.send({"type": "context_reach", "engine": "local",
                   "tool_capable": bool(c.get("tools")),
                   "tools": len(c.get("tools") or []) or None,
                   "knowledge_graph": bool(c.get("knowledge_graph")),
                   "memory": bool(c.get("memory")),
                   "full_context": bool(c.get("knowledge_graph")) and bool(c.get("memory")),
                   "notice": ""})
        for k in ("ear", "mind", "mouth"):
            self.stage(k, "idle")
        self._set_state("listening")
        self._status("Ready")

    # ── client → server ──────────────────────────────────────────────────

    def handle(self, msg: dict) -> None:
        if self.done.is_set():
            return
        t = msg.get("type")
        if t == "audio" and msg.get("data"):
            try:
                pcm = base64.b64decode(msg["data"])
            except Exception:
                return
            self.feed_audio(pcm)
        elif t == "barge":
            self.barge("escape")
        elif t == "speaking":
            self._client_speaking(bool(msg.get("on")))
        elif t == "conversation":
            target = (msg.get("id") or "").strip() or None
            if target == self.conversation_id:
                return
            # The initial handshake may supply the chat before any words or
            # results arrive. Once a call has an owner or context, switching
            # ends it; mutable callbacks and queued work must keep that owner.
            pristine = (self.conversation_id is None and not self._turn_seq
                        and not self._hearing and not self._partials
                        and self._inject_q.empty() and not self.turn_log
                        and not getattr(self.vad, "_buf", None))
            if not pristine:
                self.done.set()
                self.barge("conversation")
                self.delivery_session["delivery_preferences"] = {}
                self._partials.clear()
                self._hearing = False
                self._chunk_pos = 0
                try:
                    self.vad.reset()
                except Exception:
                    pass
                try:
                    while True:
                        self._inject_q.get_nowait()
                except queue.Empty:
                    pass
                self.send({"type": "error", "error":
                           "Voice call ended because you changed chats. Start voice again in this chat to continue."})
                return
            self.conversation_id = target
            rt = self.hooks.get("retarget")
            if rt is not None and self.conversation_id:
                try:
                    rt(self.conversation_id)
                except Exception:
                    pass
        elif t == "text" and msg.get("text"):
            self.spawn_turn(str(msg["text"]))
        elif t == "end":
            utt = self.vad.flush()
            if utt:
                text, ms = self._final_transcript(utt)
                if text:
                    self.run_turn(text, audio_ms=ms, confidence=self.last_heard_confidence)
            self.done.set()

    # ── ear ──────────────────────────────────────────────────────────────

    def _transcribe(self, pcm: bytes) -> str:
        if self.gpu_queue is not None and getattr(self.ear, "device", "") == "cuda":
            d = self.gpu_queue.submit(("ear", self.session_id),
                                      lambda cancel: self.ear.transcribe(pcm))
            d.wait()
            if d.error:
                raise d.error
            out = d.result or ""
        else:
            out = self.ear.transcribe(pcm)
        # How sure the ear was, when it says (NS-22.2-6): kept per utterance, partials included.
        if (out or "").strip():
            conf = getattr(self.ear, "last_confidence", None)
            self._heard_confs.append(conf if isinstance(conf, (int, float)) else None)
        return out

    # ── talk-over ────────────────────────────────────────────────────────

    def _client_speaking(self, on: bool) -> None:
        """The client's playback transition: the precise barge window. Its
        start is where Friday's voice starts reaching the mic, so the bleed
        baseline is relearned from there."""
        self._client_signal_seen = True
        det = self.barge_detector
        if det is not None:
            if on and not self._client_playing:
                det.reset_turn(self._clock())
            if not on:
                det.sustained = 0.0
        if not on and self._client_playing:
            self._audible_end = self._clock()
        self._client_playing = on

    def _audible_recently(self, now: float) -> bool:
        """She is audible now, or stopped less than voice_echo.TAIL_S ago."""
        from agent_friday.services.voice_echo import TAIL_S
        return (self._play_window_open(now)
                or now - max(self._audible_end, self._est_play_end) <= TAIL_S)

    def _owner_stop(self, text: str) -> bool:
        """A stop command in the owner's words: not her own stop phrase heard back."""
        from agent_friday.services.voice_echo import is_stop
        return is_stop(text) and not self.echo.said(text)

    def _taken_while_audible(self, text: str) -> bool:
        """A final transcript heard while she is audible that starts no turn:
        a stop command (she stops) or her own voice (dropped, receipted).
        The final of a stop that already barged on a partial is consumed here,
        so "stop" never becomes a turn of its own."""
        barged, self._stop_barged = self._stop_barged, False
        if barged and self._owner_stop(text):
            return True
        if not self._audible_recently(self._clock()):
            return False
        if self._owner_stop(text):
            self.barge("stop-word")
            return True
        from agent_friday.services.voice_echo import is_stop
        own_stop = is_stop(text) and self.echo.said(text)   # her "Hang on." heard back
        if not own_stop and not self.echo.is_echo(text, audible_recently=True):
            return False
        log.info("dropped a transcript of Friday's own voice (%d words)", len(text.split()))
        r = self._new_receipt()
        if r is not None:
            r.done(outcome="silent", code="local_voice_echo_dropped",
                   detail="the transcript was Friday's own last line, heard through the mic")
        return True

    def _on_partial(self, text: str) -> None:
        """A stop command heard while she is audible stops her at once,
        without waiting for the utterance to end. Her own stop phrase heard
        back is not one."""
        if self._stop_barged or not self._owner_stop(text):
            return
        if self._audible_recently(self._clock()):
            self._stop_barged = True
            self.barge("stop-word")

    def _play_window_open(self, now: float) -> bool:
        if self._client_signal_seen:
            return self._client_playing
        return now < self._est_play_end

    def _watch_talk_over(self, pcm: bytes) -> None:
        """Feed one mic chunk to the detector while Friday is audible; barge
        when it confirms the user is talking over her."""
        det = self.barge_detector
        if det is None:
            return
        now = self._clock()
        if not self._play_window_open(now):
            self._est_window_open = False
            return
        if not self._client_signal_seen and not self._est_window_open:
            self._est_window_open = True
            det.reset_turn(now)
        if self._last_barge is not None and now - self._last_barge <= self.barge_cooldown_s:
            return
        # PCM16 at 16 kHz is 32 bytes per millisecond.
        if det.feed(self._rms(pcm), len(pcm) / 32.0, now=now):
            self.barge("talk-over")

    def feed_audio(self, pcm: bytes) -> None:
        self._watch_talk_over(pcm)
        utterance = self.vad.feed(pcm)
        buf = getattr(self.vad, "_buf", None)
        in_speech = bool(getattr(self.vad, "_in_speech", False))
        if utterance is None and in_speech and buf is not None:
            if not self._hearing:
                self._hearing = True
                self._chunk_pos = 0
                self._partials = []
                self._set_state("hearing")
                self.stage("ear", "busy", "hearing")
                h = self.hooks.get("hearing")
                if h is not None:
                    try:
                        h()
                    except Exception:
                        pass
                if self.stream_ear is not None:
                    # The endpointer's buffer holds the pre-roll before the
                    # onset; the streaming ear hears it too.
                    self._stream_feed(bytes(buf))
                    return
            if self.stream_ear is not None:
                self._stream_feed(pcm)
                return
            # Speculative chunked transcription while speech continues.
            if len(buf) - self._chunk_pos >= self._chunk_bytes:
                window = bytes(buf[self._chunk_pos:self._chunk_pos + self._chunk_bytes])
                self._chunk_pos += self._chunk_bytes
                try:
                    part = self._transcribe(window)
                except Exception as e:
                    log.warning("partial transcription failed: %s", e)
                    part = ""
                if part:
                    self._partials.append(part)
                    self._hint_endpointer(" ".join(self._partials))
                    self.send({"type": "partial_transcript",
                               "text": " ".join(self._partials)})
                    self._on_partial(" ".join(self._partials))
            return
        if utterance:
            text, ms = self._final_transcript(utterance)
            self._hearing = False
            if not text:
                # The utterance ended with nothing heard: a stop that barged on its partial
                # has no final to consume, so the next utterance starts with no stop pending.
                self._stop_barged = False
            if text:
                if not self._taken_while_audible(text):
                    self.spawn_turn(text, audio_ms=ms, confidence=self.last_heard_confidence)
            else:
                r = self._new_receipt()
                if r is not None:
                    r.done(outcome="silent", code="local_voice_empty_transcript",
                           detail="VAD endpointed an utterance; ASR returned no text")
            self.stage("ear", "idle")

    def _hint_endpointer(self, text) -> None:
        """Tell the endpointer what has been heard so far: a finished sentence
        ends the turn sooner than one the owner is still building."""
        try:
            self.vad.transcript_hint = text
        except Exception:
            pass

    def _stream_feed(self, pcm: bytes) -> None:
        """One chunk to the streaming ear; a changed partial goes to the
        client, a stable one to the speculative prefill (single-flight: a
        prefill still running is never queued behind)."""
        try:
            ev = self.stream_ear.feed(pcm)
        except Exception as e:
            log.warning("streaming ear failed on a chunk: %s", e)
            return
        if not ev:
            return
        text, stable = ev
        self._hint_endpointer(text)
        self.send({"type": "partial_transcript", "text": text})
        self._on_partial(text)
        spec = self.hooks.get("speculate")
        if stable and spec is not None and self._speculating.acquire(blocking=False):
            def _run():
                try:
                    spec(text)
                except Exception as e:
                    log.debug("speculative prefill failed: %s", e)
                finally:
                    self._speculating.release()
            threading.Thread(target=_run, daemon=True,
                             name=f"voice-speculate-{self.session_id}").start()

    def _final_transcript(self, utterance: bytes):
        """§4.2: re-do a short utterance whole; join the tail of a long one.
        With a streaming ear, the final is its flush (the utterance was heard
        as it was spoken); the whisper ear re-hears it only if that is empty."""
        ms = (len(utterance) / 2) / ASR_RATE * 1000.0
        t0 = self._clock()
        self.last_heard_confidence = None
        if self.stream_ear is not None:
            try:
                text = self.stream_ear.finish()
            except Exception as e:
                log.error("streaming ear final failed: %s: %s", type(e).__name__, e)
                text = ""
            if text:
                self._chunk_pos = 0
                self._partials = []
                self._heard_confs = []
                self.last_ear_ms = (self._clock() - t0) * 1000.0
                return text.strip(), ms
        try:
            if ms <= self.rejoin_s * 1000.0 or not self._partials:
                self._heard_confs = []
                text = self._transcribe(utterance)
            else:
                tail = utterance[self._chunk_pos:]
                tail_text = self._transcribe(tail) if len(tail) > ASR_RATE * 2 * 0.15 else ""
                text = " ".join([*self._partials, tail_text]).strip()
        except Exception as e:
            log.error("ASR failed: %s: %s", type(e).__name__, e)
            r = self._new_receipt()
            if r is not None:
                r.done(outcome="error", code="local_voice_asr_failed",
                       detail=f"{type(e).__name__}: {e}")
            text = ""
        self._chunk_pos = 0
        self._partials = []
        # The words are as sure as their least sure part (a joined utterance: its partials and its tail).
        known = [c for c in self._heard_confs if c is not None]
        self.last_heard_confidence = (round(min(known), 2) if known and len(known) == len(self._heard_confs)
                                      else None)
        self._heard_confs = []
        self.last_ear_ms = (self._clock() - t0) * 1000.0
        return (text or "").strip(), ms

    # ── mind + mouth ─────────────────────────────────────────────────────

    def _new_receipt(self):
        fn = self.hooks.get("receipt")
        if fn is None:
            return None
        try:
            return fn()
        except Exception:
            return None

    def spawn_turn(self, user_text: str, audio_ms: float | None = None,
                   confidence: float | None = None) -> None:
        threading.Thread(target=self.run_turn, args=(user_text, audio_ms),
                         kwargs={"confidence": confidence}, daemon=True).start()

    def deliver(self, text: str, kind: str = "result") -> None:
        """Queue a late result (already introduced as not from the user) to
        be spoken at the next quiet moment."""
        if not self.done.is_set() and text and str(text).strip():
            self._inject_q.put((str(text), str(kind or "result")))
            self._maybe_inject()

    def _maybe_inject(self) -> None:
        """Speak one queued result if nobody is talking and no turn runs."""
        if self.done.is_set() or self._current_turn is not None or self._hearing:
            return
        try:
            text, _kind = self._inject_q.get_nowait()
        except queue.Empty:
            return
        threading.Thread(target=self.run_turn, args=(text, None, True), daemon=True,
                         name=f"voice-inject-{self.session_id}").start()

    def barge(self, source: str = "escape") -> None:
        """Stop Friday now (Escape, or the user talking over her)."""
        self._last_barge = self._clock()
        self._barge_times = (self._barge_times + [self._last_barge])[-8:]
        t = self._current_turn
        with self._audio_lock:
            if t is not None:
                t["aborted"] = True
                t["barge"] = source
                t["cancel"].set()
                t["mind_cancel"].set()
            self.send({"type": "interrupted"})
        # The client flushes its player on `interrupted`; the window closes
        # with it and reopens on the next turn's first audio.
        self._client_playing = False
        self._est_play_end = 0.0
        if self.barge_detector is not None:
            self.barge_detector.sustained = 0.0
        if t is not None:
            if self.gpu_queue is not None:
                self.gpu_queue.cancel_turn(t["id"])
            try:
                while True:
                    qt, _clause, _r = self._speak_q.get_nowait()
                    self._clause_done(qt)
            except queue.Empty:
                pass
            self._wake(t)
        log.info("barge-in (%s): turn %s stopped", source, t["id"] if t else "-")
        self._status("listening")
        self._set_state("listening")

    @staticmethod
    def _wake(turn: dict) -> None:
        with turn["cv"]:
            turn["cv"].notify_all()

    @staticmethod
    def _await(turn: dict, done) -> None:
        """Block until ``done()`` holds or the turn is cancelled."""
        with turn["cv"]:
            turn["cv"].wait_for(lambda: done() or turn["cancel"].is_set())

    def _await_mind(self, turn: dict, streamed: dict, receipt) -> None:
        """Block until the mind returns, a barge lands, or the first-token
        deadline aborts the turn.

        Until the first token: at ``first_token_filler_s`` one filler line is
        spoken (so the owner hears she is working), and at
        ``first_token_abort_s`` the generation is cancelled (``mind_cancel``,
        which closes the seat's stream) and ``deadline_hit`` becomes "abort".
        Once a token has arrived the turn waits for the mind without a limit:
        a reply that is speaking is not stuck.
        """
        filler_s, abort_s = self.first_token_filler_s, self.first_token_abort_s
        with turn["cv"]:
            while not (turn["mind_done"] or turn["cancel"].is_set()):
                if streamed["first"] or not (filler_s or abort_s):
                    turn["cv"].wait(timeout=0.5)
                    continue
                elapsed = self._clock() - turn["t0"]
                if abort_s and elapsed >= abort_s:
                    turn["deadline_hit"] = "abort"
                    turn["mind_cancel"].set()
                    break
                if filler_s and elapsed >= filler_s and turn["deadline_hit"] is None:
                    turn["deadline_hit"] = "filler"
                    # Not the answer: it neither counts as a clause nor
                    # stamps first_clause_ms.
                    self._enqueue_clause(turn, FILLER_LINE, receipt, filler=True)
                nxt = [t for t in (filler_s if turn["deadline_hit"] is None else None,
                                   abort_s) if t]
                wait = (min(nxt) - elapsed) if nxt else 0.5
                turn["cv"].wait(timeout=max(0.02, min(wait, 0.5)))
        if receipt is not None and turn["deadline_hit"]:
            receipt.set(deadline_hit=turn["deadline_hit"])

    def _clause_done(self, turn: dict) -> None:
        with turn["cv"]:
            turn["pending"] -= 1
            turn["cv"].notify_all()

    def run_turn(self, user_text: str, audio_ms: float | None = None,
                 injected: bool = False, confidence: float | None = None) -> None:
        """One turn, registered as an interactive voice turn for its whole
        length (the mind's answer, its tool calls and the spoken reply): the
        Local AI queue starts no background job during it, and a running one
        pauses before its next model call (services/background_gate)."""
        if not (user_text or "").strip() or self.done.is_set():
            return self._run_turn(user_text, audio_ms, injected, confidence)
        tag = "voice-turn:%s:%s" % (self.session_id, uuid.uuid4().hex[:8])
        try:
            from agent_friday.services import background_gate as _bg
            _bg.interactive_begin(tag, "voice")
        except Exception:
            _bg = None
        try:
            return self._run_turn(user_text, audio_ms, injected, confidence)
        finally:
            if _bg is not None:
                _bg.interactive_end(tag)

    def _run_turn(self, user_text: str, audio_ms: float | None = None,
                  injected: bool = False, confidence: float | None = None) -> None:
        """One turn. ``injected`` marks a late result handed to the mind
        between turns: it is not the owner's words, so it is never shown or
        stored as something they said."""
        user_text = (user_text or "").strip()
        if not user_text or self.done.is_set():
            return
        with self._turn_lock:
            if self.done.is_set():
                return
            from agent_friday.services import voice_delivery
            if not injected:
                voice_delivery.update_session_preferences(
                    self.delivery_session, user_text, self.conversation_id)
            delivery = voice_delivery.session_preferences(self.delivery_session, self.conversation_id)
            self._turn_seq += 1
            turn = {"id": f"{self.session_id}-{self._turn_seq}", "cancel": threading.Event(),
                    # Stops the MIND only (the first-token deadline); `cancel`
                    # (a barge) stops the mind and the mouth.
                    "mind_cancel": threading.Event(), "deadline_hit": None,
                    "aborted": False, "barge": "", "clauses": 0, "first_clause_ms": None,
                    "first_audio_ms": None, "t0": self._clock(), "spoken": [],
                    "audio_bytes": 0, "fallback_used": False, "delivery": delivery,
                    # (clause, estimated end of its playback) for every clause
                    # whose audio was sent in full.
                    "sent": [],
                    "conversation_id": self.conversation_id,
                    # `cv` wakes run_turn when the mind returns, a clause
                    # finishes (`pending` counts queued ones) or a barge lands.
                    "cv": threading.Condition(), "pending": 0, "mind_done": False}
            self._current_turn = turn
            # A chat switch can close the call while delivery preferences are
            # being prepared, before barge() can see this turn. Publishing the
            # turn first makes every later close visible to its cancel event.
            if self.done.is_set():
                turn["cancel"].set()
                turn["mind_cancel"].set()
                self._current_turn = None
                return
            if self.gpu_queue is not None:
                self.gpu_queue.clear_turn(turn["id"])
            receipt = self._new_receipt()
            if receipt is not None:
                receipt.mark("vad_open")
                receipt.mark("vad_close")
                receipt.mark("input_complete", audio_ms=audio_ms)
            # How sure the ear was of these words (None when it does not say, or they were typed):
            # the chat shows it, and offers to put a mishearing right (NS-22.2-6, NS-22.4-3).
            # (Not `heard`: AX6's "say that again" below uses that name for the words she said.)
            heard_conf = confidence if isinstance(confidence, (int, float)) else None
            if not injected:
                self.send({"type": "input_transcript", "text": user_text, "confidence": heard_conf})
            self._status("thinking")
            self._set_state("thinking")
            self.stage("mind", "busy", "thinking")
            chunker = ClauseChunker()
            dfilter = DeltaFilter()
            streamed = {"chars": 0, "first": False}

            def on_delta(piece: str):
                if turn["cancel"].is_set() or turn["mind_cancel"].is_set():
                    return
                if not streamed["first"]:
                    streamed["first"] = True
                    if receipt is not None:
                        receipt.mark("first_brain_token")
                    self._set_state("speaking")
                clean = dfilter.feed(piece)
                if not clean:
                    return
                streamed["chars"] += len(clean)
                for clause in chunker.feed(clean):
                    self._enqueue_clause(turn, clause, receipt)

            mind = {"reply": "", "error": None}

            def think():
                try:
                    if self.done.is_set() or turn["mind_cancel"].is_set():
                        return
                    from agent_friday.services import voice_repeat
                    if not injected and voice_repeat.is_repeat_request(user_text):
                        # "Say that again": her last words again, word for
                        # word, with no model call (NS-33.3-2).
                        mind["reply"] = voice_repeat.repeat_reply(self.last_spoken)
                        turn["repeat"] = True
                        return
                    with voice_delivery.using_preferences(turn["delivery"]):
                        mind["reply"] = self.generate(user_text, on_delta,
                                                      turn["mind_cancel"]) or ""
                except Exception as e:
                    mind["error"] = e
                finally:
                    with turn["cv"]:
                        turn["mind_done"] = True
                        turn["cv"].notify_all()

            threading.Thread(target=think, daemon=True,
                             name=f"voice-mind-{turn['id']}").start()
            # A barge does not wait for the mind: the turn ends here and the
            # mind, already told to stop, finishes on its own thread. Neither
            # does a missed first-token deadline.
            self._await_mind(turn, streamed, receipt)
            reply = ""
            if not turn["cancel"].is_set() and turn["deadline_hit"] == "abort":
                reply = DEADLINE_LINE
                log.warning("voice turn %s: no first token in %.0f s; stopped",
                            turn["id"], self.first_token_abort_s or 0)
                self._enqueue_clause(turn, DEADLINE_LINE, receipt)
            elif not turn["cancel"].is_set():
                if mind["error"] is not None:
                    e = mind["error"]
                    # The owner hears a plain sentence, never an exception;
                    # what the mind had already said stays said.
                    said_so_far = " ".join(c for c in turn["spoken"] if c != FILLER_LINE)
                    lead = (said_so_far + " ") if said_so_far else ""
                    mind["reply"] = lead + MIND_FAILED_LINE
                    if streamed["chars"]:
                        # The streamed words are already queued; the failure
                        # line follows them (an unstreamed reply is spoken
                        # whole below).
                        self._enqueue_clause(turn, MIND_FAILED_LINE, receipt)
                    log.error("brain call failed: %s: %s", type(e).__name__, e)
                    if receipt is not None:
                        receipt.set(brain_failed=True)
                elif receipt is not None and not streamed["first"]:
                    receipt.mark("first_brain_token")
                reply = (mind["reply"] or "").strip()
                tail = dfilter.flush()
                if tail:
                    streamed["chars"] += len(tail)
                    for clause in chunker.feed(tail):
                        self._enqueue_clause(turn, clause, receipt)
                if streamed["chars"] == 0 and reply:
                    # Non-streaming leg (or a reply the streaming filter withheld whole): speak the reply through a
                    # fresh filter and the chunker. The reply is never fed to the chunker raw.
                    refilter = DeltaFilter()
                    for clause in chunker.feed(refilter.feed(reply) + refilter.flush()):
                        self._enqueue_clause(turn, clause, receipt)
                rest = chunker.flush()
                if rest:
                    self._enqueue_clause(turn, rest, receipt)
            self.stage("mind", "idle")
            if reply:
                self.send({"type": "text", "text": reply})
                if receipt is not None:
                    receipt.count_text_out(len(reply))
            # Wait for the mouth to drain this turn's clauses, or a barge.
            self._await(turn, lambda: turn["pending"] <= 0)
            if turn["cancel"].is_set():
                # Barged (or the call closed): the turn is what she actually
                # said; the unheard rest of the reply never reached the user.
                reply = " ".join(turn["spoken"])
            heard = (" ".join(c for c in turn["spoken"] if c != FILLER_LINE)
                     if turn["cancel"].is_set() else reply)
            # A repeat cut short leaves the whole reply to be asked for again.
            if (heard or "").strip() and not turn.get("repeat"):
                self.last_spoken = heard.strip()
            prefill = None
            try:
                tf = self.hooks.get("timings")
                tm = tf() if tf else None
                prefill = (tm or {}).get("prompt_n")
            except Exception:
                prefill = None
            if receipt is not None:
                try:
                    receipt.set(prefill_tokens=prefill, clauses=turn["clauses"],
                                first_clause_ms=turn["first_clause_ms"])
                except Exception:
                    pass
                receipt.done(outcome=("aborted" if turn["aborted"] else
                                      "timeout" if turn["deadline_hit"] == "abort" else None),
                             detail=(f"barge ({turn['barge']})" if turn["aborted"] else
                                     "no first token by the deadline"
                                     if turn["deadline_hit"] == "abort" else ""))
            rec = {"type": "turn_receipt", "turn_id": turn["id"],
                   "barge": turn["barge"] or None,
                   "prefill_tokens": prefill, "clauses": turn["clauses"],
                   "deadline_hit": turn["deadline_hit"],
                   "first_clause_ms": turn["first_clause_ms"],
                   "first_audio_ms": turn["first_audio_ms"],
                   "audio_bytes_out": turn["audio_bytes"],
                   "outcome": "aborted" if turn["aborted"] else
                   "timeout" if turn["deadline_hit"] == "abort" else
                   ("served" if turn["audio_bytes"] else "silent"),
                   "ear_ms": int(getattr(self, "last_ear_ms", 0) or 0),
                   "engines": {"ear": getattr(self.ear, "name", "?"),
                               "mouth": getattr(self.mouth, "name", "?")
                               + (" (+piper fallback)" if turn["fallback_used"] else "")},
                   "gpu_queue_depth": self.gpu_queue.depth() if self.gpu_queue else 0}
            self.last_receipt = rec
            self.send(rec)
            self.send({"type": "turn_end"})
            said = "" if injected else user_text
            self.send({"type": "voice_turn_done", "user_text": said,
                       "agent_text": reply, "confidence": None if injected else heard_conf})
            # A turn spoken off the record never reaches the call's summary,
            # even if off-record ends before the call does.
            try:
                from agent_friday.services import off_record as _off
                _unsaved = _off.active()
            except Exception:
                _unsaved = False
            # A repeat ("say that again") adds nothing to keep: the words are
            # already in the conversation in the form it keeps them (a card
            # read aloud as its neutral line, off-record words not at all), so
            # it is neither summarised nor stored again.
            _repeat = bool(turn.get("repeat"))
            if not _unsaved and not _repeat:
                self.turn_log.append((said, reply))
            try:
                p = None if _repeat else self.hooks.get("persist")
                if p:
                    got = p(said, reply, turn["conversation_id"])
                    if (isinstance(got, str) and got and not _unsaved and self.turn_log
                            and self.turn_log[-1] == (said, reply)):
                        # The turn read a card aloud or asked a question built from the screen: the call's
                        # summary (which may run on a cloud model) gets the neutral line the conversation keeps.
                        self.turn_log[-1] = (said, got)
            except Exception:
                pass
            try:
                a = self.hooks.get("actions")
                acts = a(user_text) if (a and not injected) else None
                if acts:
                    self.send({"type": "action", "actions": acts})
            except Exception:
                pass
            if not turn["aborted"]:
                self._status("listening")
                self._set_state("listening")
            self._turn_records[turn["id"]] = {
                "sent": list(turn["sent"]), "t0": turn["t0"],
                "cut": bool(turn["cancel"].is_set() or turn["aborted"])}
            for _old in list(self._turn_records)[:-6]:
                self._turn_records.pop(_old, None)
            self._current_turn = None
        # A late result that arrived during this turn is spoken now.
        self._maybe_inject()

    def current_turn_id(self):
        """The id of the turn being run now, or None between turns."""
        t = self._current_turn
        return t["id"] if t is not None else None

    def line_delivered(self, turn_id, line: str) -> bool:
        """True only when ``line`` was sent to the client whole, in that
        finished turn, and nothing cut Friday off before it could have
        finished playing. A turn that is unknown, barged, or never sent the
        line is False: what cannot be shown to have been heard was not."""
        rec = self._turn_records.get(turn_id)
        want = " ".join(str(line or "").split())
        if not rec or rec["cut"] or not want:
            return False
        sent = [c for c, _end in rec["sent"]]
        if want not in " ".join(" ".join(sent).split()):
            return False
        end = rec["sent"][-1][1] if rec["sent"] else 0.0
        return not any(rec["t0"] <= b <= end for b in self._barge_times)

    def _enqueue_clause(self, turn: dict, clause: str, receipt, filler=False) -> None:
        if turn["cancel"].is_set():
            return
        if not filler:
            if turn["first_clause_ms"] is None:
                turn["first_clause_ms"] = int((self._clock() - turn["t0"]) * 1000)
            turn["clauses"] += 1
        with turn["cv"]:
            turn["pending"] += 1
        self._speak_q.put((turn, clause, receipt))

    def _synth(self, engine, clause: str, cancel, turn_id=None, delivery=None):
        # A clause is one engine call (Kokoro and Piper synthesize it whole),
        # so a barge cannot cut one mid-synthesis: the queue drops the turn's
        # waiting jobs, the running one is flagged, and its audio is never
        # sent.
        from agent_friday import brand
        from agent_friday.services.voice_spoken import speakable
        # Markdown is never read aloud, whoever wrote the clause; a clause
        # that was only markup ("**", "---") is not spoken at all.
        clause = speakable(clause)
        if not clause.strip():
            return []
        clause = brand.spoken(clause)
        from agent_friday.services.voice_delivery import using_preferences
        def synthesize(job_cancel):
            with using_preferences(delivery):
                return list(engine.synthesize_stream(clause, job_cancel))
        if self.gpu_queue is not None and getattr(engine, "device", "") == "cuda":
            out = []
            d = self.gpu_queue.submit(turn_id,
                                      lambda c: out.extend(synthesize(c)) or True)
            d.wait()
            if d.error:
                raise d.error
            return out
        return synthesize(cancel)

    def _speak_loop(self) -> None:
        while not self.done.is_set():
            try:
                turn, clause, receipt = self._speak_q.get(timeout=0.5)
            except queue.Empty:
                continue
            try:
                if turn["cancel"].is_set():
                    continue
                self.stage("mouth", "busy", clause[:40])
                chunks = None
                from agent_friday.services.voice_delivery import session_preferences
                delivery = session_preferences(self.delivery_session, turn["conversation_id"])
                try:
                    chunks = self._synth(self.mouth, clause, turn["cancel"], turn["id"], delivery)
                except Exception as e:
                    log.error("mouth failed on a clause (%s): %s", type(e).__name__, e)
                    if receipt is not None:
                        receipt.set(tts_error=True)
                    if self.fallback_mouth is not None and self.fallback_mouth is not self.mouth:
                        turn["fallback_used"] = True
                        self.notify_once(
                            "local_voice_clause_fallback",
                            f"Friday's {getattr(self.mouth, 'name', 'voice')} engine failed on "
                            f"a phrase; Piper is speaking the phrases it cannot. "
                            f"({type(e).__name__})")
                        try:
                            chunks = self._synth(self.fallback_mouth, clause,
                                                 turn["cancel"], turn["id"], delivery)
                        except Exception as e2:
                            log.error("fallback mouth failed too: %s", e2)
                            chunks = None
                if not chunks:
                    continue
                pcm = b"".join(chunks)
                whole = True
                for off in range(0, len(pcm), PLAYBACK_CHUNK_BYTES):
                    piece = pcm[off:off + PLAYBACK_CHUNK_BYTES]
                    with self._audio_lock:
                        if turn["cancel"].is_set() or self.done.is_set():
                            whole = False
                            break
                        self.send({"type": "audio",
                                   "data": base64.b64encode(piece).decode("ascii")})
                        now = self._clock()
                        self._est_play_end = (max(self._est_play_end, now)
                                              + len(piece) / PLAYBACK_BYTES_PER_S)
                    if turn["first_audio_ms"] is None:
                        turn["first_audio_ms"] = int((self._clock() - turn["t0"]) * 1000)
                    if off == 0:
                        turn["spoken"].append(clause)
                        self.echo.spoke(clause)
                    turn["audio_bytes"] += len(piece)
                    if receipt is not None:
                        receipt.mark("first_audio_out")
                        receipt.count_audio_out(len(piece))
                if whole and not turn["cancel"].is_set():
                    turn["sent"].append((clause, self._est_play_end))
            finally:
                self.stage("mouth", "idle")
                self._clause_done(turn)

    # ── lifecycle ────────────────────────────────────────────────────────

    def close(self) -> None:
        self.done.set()
        # The call is over: background local-model work may have the seat
        # again (and this session's own distillation is queued below).
        try:
            from agent_friday.services import background_gate as _bg
            _bg.interactive_end("voice-session:" + str(self.session_id))
        except Exception:
            pass
        t = self._current_turn
        if t is not None:
            t["cancel"].set()
            t["mind_cancel"].set()
            self._wake(t)
        if self.turn_log:
            try:
                d = self.hooks.get("distill")
                if d:
                    # The session names its own distillation job: its
                    # conversation and this session's id (a conversation such
                    # as Main is shared by many calls).
                    import inspect as _inspect
                    try:
                        takes_key = "session_key" in _inspect.signature(d).parameters
                    except (TypeError, ValueError):
                        takes_key = False
                    if takes_key:
                        d(self.turn_log, session_key="%s:%s" % (
                            self.conversation_id or "main", self.session_id))
                    else:
                        d(self.turn_log)
            except Exception:
                pass
