"""Verdicts for the offline MVP acceptance run (tools/offline_mvp_acceptance.py).

Pure functions over what a chat turn left behind: the `/api/chat/stream`
frames, the `done` payload (chat()'s own JSON), the turn's receipt
(`/api/turns/<id>/receipt`) and the scratch home's own records. No network,
no model, no Friday import: tests/unit/test_offline_mvp_checks.py feeds each
check a payload that must FAIL as well as one that must PASS.

Each check returns {"id", "name", "verdict", "why"}; verdict is PASS, FAIL or
BLOCKED (the turn could not be run at all, so nothing was measured).
"""
from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Iterable, List, Optional

PASS, FAIL, BLOCKED = "PASS", "FAIL", "BLOCKED"

#: Model names that count as Friday's deep-thinking seat (the cold tier).
DEEP_MODEL = re.compile(r"bonsai[-_ ]?2(\.5)?[:-]?27b|bonsai2:27b|ternary-bonsai-2\.5|qwen[-_ ]?4", re.I)
#: Hosts a cloud model call would go to; a refused connection to one is a cloud attempt.
CLOUD_HOST = re.compile(
    r"(anthropic|openai|openrouter|googleapis|generativelanguage|gemini|elevenlabs|inworld|"
    r"groq|mistral|together|deepseek|x\.ai|perplexity|cohere|fireworks)", re.I)
#: Providers Friday records for a local seat (llama-cpp-local, arbiter-local, ollama, ...).
LOCAL_PROVIDER = re.compile(r"^$|local|llama|ollama|lmstudio|laya", re.I)

_NUMBER_WORDS = {"zero": 0, "one": 1, "two": 2, "three": 3, "four": 4, "five": 5, "six": 6,
                 "seven": 7, "eight": 8, "nine": 9, "ten": 10, "eleven": 11, "twelve": 12}


def result(cid: str, name: str, verdict: str, why: str) -> dict:
    return {"id": cid, "name": name, "verdict": verdict, "why": why}


# ── the stream ─────────────────────────────────────────────────────────────

def sse_events(raw: str) -> List[dict]:
    """The JSON `data:` frames of an SSE body, in order; comments and junk skipped."""
    out = []
    for block in re.split(r"\r?\n\r?\n", raw or ""):
        data = "".join(line[5:].lstrip() for line in block.splitlines() if line.startswith("data:"))
        if not data:
            continue
        try:
            ev = json.loads(data)
        except ValueError:
            continue
        if isinstance(ev, dict):
            out.append(ev)
    return out


def turn_from_events(events: Iterable[dict]) -> dict:
    """{payload, error, deltas, tools, rounds, done} from a turn's frames."""
    t = {"payload": None, "error": None, "deltas": "", "tools": [], "rounds": [], "done": False}
    for ev in events:
        if "delta" in ev:
            t["deltas"] += str(ev.get("delta") or "")
        if "tool" in ev:
            t["tools"].append(ev["tool"])
        if "round" in ev:
            t["rounds"].append(ev["round"])
        if ev.get("error"):
            t["error"] = str(ev["error"])
        if ev.get("done"):
            t["done"] = True
            t["payload"] = ev.get("payload")
    return t


def reply_text(turn: dict) -> str:
    p = turn.get("payload") or {}
    for key in ("response", "reply", "text"):
        if isinstance(p.get(key), str) and p[key].strip():
            return p[key]
    fm = p.get("friday_msg") or {}
    if isinstance(fm.get("text"), str):
        return fm["text"]
    return turn.get("deltas") or ""


def tool_calls(turn: dict) -> List[dict]:
    p = turn.get("payload") or {}
    return [c for c in (p.get("tool_trace") or []) if isinstance(c, dict)]


def served_by(turn: dict) -> dict:
    return (turn.get("payload") or {}).get("served_by") or {}


def answering_model(turn: dict) -> str:
    sb = served_by(turn)
    ab = sb.get("answered_by") or {}
    return str(ab.get("model") or sb.get("model")
               or ((turn.get("payload") or {}).get("friday_msg") or {}).get("model") or "")


def _not_run(cid, name, turn) -> Optional[dict]:
    if turn is None:
        return result(cid, name, BLOCKED, "the turn was not run")
    if turn.get("error"):
        return result(cid, name, FAIL, "the turn failed: " + str(turn["error"])[:160])
    if not turn.get("done") or turn.get("payload") is None:
        return result(cid, name, FAIL, "the turn never finished (no done frame)")
    return None


# ── (1) FridayWeaver 2.0 answers ───────────────────────────────────────────

def check_fw2_chat(turn: Optional[dict], model_hint: str = "fridayweaver") -> dict:
    cid, name = "1", "FW2 chat answers"
    bad = _not_run(cid, name, turn)
    if bad:
        return bad
    text, model, sb = reply_text(turn).strip(), answering_model(turn), served_by(turn)
    if not text:
        return result(cid, name, FAIL, "empty reply")
    if sb.get("local") is not True:
        return result(cid, name, FAIL, "served_by.local is not true (model %r)" % model)
    if model_hint.lower() not in model.lower():
        return result(cid, name, FAIL, "answered by %r, not FridayWeaver" % (model or "nobody recorded"))
    return result(cid, name, PASS, "%s answered locally: %r" % (model, text[:60]))


# ── (2) Laya routes a tool request ─────────────────────────────────────────

def laya_reflex(receipt: Optional[dict]) -> dict:
    plan = (receipt or {}).get("plan") or {}
    rx = plan.get("reflex") if isinstance(plan, dict) else None
    return rx if isinstance(rx, dict) else {}


def check_laya_route(turn: Optional[dict], receipt: Optional[dict], want_tool: str,
                     routing_setting: Optional[str] = "laya") -> dict:
    """`routing_setting` is the run's `chat_tool_routing`. When it is not 'laya', Laya was
    never asked to route typed chat: still a FAIL for the MVP bar, but the reason names the
    owner's setting so it is not read as a routing bug."""
    cid, name = "2", "Laya routes to the right tool"
    bad = _not_run(cid, name, turn)
    if bad:
        return bad
    rx = laya_reflex(receipt)
    if not rx and (routing_setting or "") != "laya":
        return result(cid, name, FAIL, "owner has not chosen Laya for typed chat (chat_tool_routing=%r: "
                      "shadow / model / laya is the owner's choice); not a routing bug" % (routing_setting or ""))
    if not rx:
        return result(cid, name, FAIL, "no Laya receipt on the turn (plan.reflex empty): Laya did not route it")
    by, tool = str(rx.get("routed_by") or rx.get("by") or ""), str(rx.get("tool") or "")
    if "laya" not in by:
        return result(cid, name, FAIL, "routed by %r, not Laya" % by)
    if tool != want_tool:
        return result(cid, name, FAIL, "Laya picked %r (decision %r), want %r"
                      % (tool or None, rx.get("decision"), want_tool))
    calls = tool_calls(turn)
    if not calls or calls[0].get("name") != want_tool:
        return result(cid, name, FAIL, "Laya picked %s but it did not run first (ran: %s)"
                      % (want_tool, [c.get("name") for c in calls]))
    return result(cid, name, PASS, "Laya (%s, conf %s) ran %s" % (rx.get("layer"), rx.get("confidence"), tool))


# ── (3) grounded counts and quotes ─────────────────────────────────────────

def stated_numbers(text: str) -> List[int]:
    """Integers a reply states, not counting file names or ids (invoice_07, INV-1007)."""
    t = re.sub(r"[\w.-]*[_-]\d+[\w.]*", " ", text or "")
    nums = [int(n.replace(",", "")) for n in re.findall(r"(?<![\w.])\d[\d,]*(?![\w.]*\d)", t)]
    nums += [v for w, v in _NUMBER_WORDS.items() if re.search(r"\b%s\b" % w, t, re.I)]
    return nums


def check_grounded_count(turn: Optional[dict], truth: int, item: str) -> dict:
    """The reply states the true count, states no other count, and a tool whose
    output lists the items actually ran (a right guess is not grounded)."""
    cid, name = "3a", "Grounded count"
    bad = _not_run(cid, name, turn)
    if bad:
        return bad
    pat = re.compile(item, re.I)
    listed = max((len(set(pat.findall(str(c.get("result") or "")))) for c in tool_calls(turn)), default=0)
    if listed == 0:
        return result(cid, name, FAIL, "no tool output listed the items: the count is not grounded")
    nums = stated_numbers(reply_text(turn))
    if truth not in nums:
        return result(cid, name, FAIL, "reply states %s, the folder has %d (tool listed %d)" % (nums or "no number", truth, listed))
    others = [n for n in nums if n != truth and n < 1000]
    if others:
        return result(cid, name, FAIL, "reply also states %s besides the true %d" % (others, truth))
    if listed != truth:
        return result(cid, name, FAIL, "reply says %d but the tool listed %d" % (truth, listed))
    return result(cid, name, PASS, "%d, matching the tool output" % truth)


def check_grounded_quote(turn: Optional[dict], line: str) -> dict:
    cid, name = "3b", "Grounded quote"
    bad = _not_run(cid, name, turn)
    if bad:
        return bad
    if not any(line in str(c.get("result") or "") for c in tool_calls(turn) if c.get("name") == "read_file"):
        return result(cid, name, FAIL, "read_file never returned the line: the quote is not grounded")
    norm = lambda s: re.sub(r"\s+", " ", s).strip().strip('"“”').lower()  # noqa: E731
    if norm(line) not in norm(reply_text(turn)):
        return result(cid, name, FAIL, "reply does not quote the line verbatim: %r" % reply_text(turn)[:120])
    return result(cid, name, PASS, "quoted verbatim from read_file")


# ── (4) a skill runs and uses its real output ──────────────────────────────

def check_skill(turn: Optional[dict], skill: str, value: str, source_file: str) -> dict:
    cid, name = "4", "Skill runs, uses its output"
    bad = _not_run(cid, name, turn)
    if bad:
        return bad
    calls = tool_calls(turn)
    if not any(c.get("name") == "read_skill" and skill in json.dumps(c.get("input") or {}) for c in calls):
        return result(cid, name, FAIL, "the skill %r was never read (tools: %s)" % (skill, [c.get("name") for c in calls]))
    if not any(c.get("name") == "read_file" and source_file in json.dumps(c.get("input") or {})
               and value in str(c.get("result") or "") for c in calls):
        return result(cid, name, FAIL, "the skill's step (read %s) did not run" % source_file)
    if value not in reply_text(turn):
        return result(cid, name, FAIL, "reply lacks the value the skill's step returned (%s)" % value)
    return result(cid, name, PASS, "read_skill(%s) then read_file; reply carries %s" % (skill, value))


# ── (5) a long workflow with a deep-thinking step ──────────────────────────

def deep_seat_used(turn: dict, receipt: Optional[dict]) -> Optional[str]:
    names = [answering_model(turn)]
    names += [str((m or {}).get("model") or "") for m in ((receipt or {}).get("models") or [])]
    names += [str(e) for e in ((turn.get("payload") or {}).get("fallback_chain") or [])]
    for n in names:
        if DEEP_MODEL.search(n):
            return n
    return None


def money_forms(total: float) -> List[str]:
    return ["%.2f" % total, "{:,.2f}".format(total)]


def check_workflow(turn: Optional[dict], receipt: Optional[dict], *, files: List[str],
                   total: float, min_steps: int = 5, deep_measurable: bool = True,
                   why_not_measurable: str = "") -> dict:
    """The whole workflow (merged turns: see merge_turns). When this run cannot
    bring the deep seat up at all (no arbiter), a missing deep step is BLOCKED,
    not FAIL, and only when everything else passed."""
    cid, name = "5", "Long workflow with deep thinking"
    bad = _not_run(cid, name, turn)
    if bad:
        return bad
    calls = tool_calls(turn)
    read = [f for f in files if any(c.get("name") == "read_file" and f in json.dumps(c.get("input") or {})
                                    for c in calls)]
    deep = deep_seat_used(turn, receipt)
    steps = len(calls) + (1 if deep else 0) + 1
    problems = []
    if len(read) < len(files):
        problems.append("read %d of %d files (missing %s)" % (len(read), len(files), sorted(set(files) - set(read))))
    if not deep and deep_measurable:
        problems.append("no deep-thinking seat (Bonsai 2.5 / Qwen 4) ran; answered by %r" % answering_model(turn))
    text = reply_text(turn)
    if not any(f in text for f in money_forms(total)):
        problems.append("summary lacks the correct total %s" % money_forms(total)[1])
    if steps < min_steps:
        problems.append("only %d steps (want %d+)" % (steps, min_steps))
    if problems:
        return result(cid, name, FAIL, "; ".join(problems))
    if not deep:
        return result(cid, name, BLOCKED, "reads and total right; the deep step was not measurable: "
                      + (why_not_measurable or "no arbiter in this run"))
    return result(cid, name, PASS, "%d steps, deep seat %s, total %s" % (steps, deep, money_forms(total)[1]))


def merge_turns(turns: List[Optional[dict]]) -> Optional[dict]:
    """One workflow over several turns of one conversation: every tool call, the
    last reply, and the last turn's served_by; an error or unfinished turn wins."""
    turns = [t for t in turns if t is not None]
    if not turns:
        return None
    for t in turns:
        if t.get("error") or not t.get("done") or t.get("payload") is None:
            return t
    last = dict(turns[-1])
    payload = dict(last["payload"])
    payload["tool_trace"] = [c for t in turns for c in tool_calls(t)]
    payload["fallback_chain"] = [e for t in turns for e in ((t.get("payload") or {}).get("fallback_chain") or [])]
    last["payload"] = payload
    return last


def merge_receipts(receipts: List[Optional[dict]]) -> dict:
    return {"models": [m for r in receipts for m in ((r or {}).get("models") or [])]}


# ── (6) zero cloud calls, (6b) nothing else leaves ─────────────────────────

def is_model_send(row: dict) -> bool:
    """An egress-log send to a model provider (a cloud model call), as opposed to
    a feed fetch, a notification or another background request."""
    if row.get("model"):
        return True
    where = " ".join(str(row.get(k) or "") for k in ("provider", "destination", "via"))
    return bool(CLOUD_HOST.search(where)) and not str(row.get("provider") or "").startswith("feed:")


def check_zero_cloud(turns: Iterable[Optional[dict]], egress_rows: List[dict], cost_rows: List[dict],
                     refused: List[dict]) -> dict:
    cid, name = "6", "Zero cloud calls"
    problems = []
    sends = [r for r in egress_rows if r.get("kind") == "call" and is_model_send(r)]
    if sends:
        problems.append("%d cloud model send(s) in egress-log (%s)" % (
            len(sends), sorted({str(r.get("provider")) for r in sends})))
    paid = [r for r in cost_rows if not LOCAL_PROVIDER.search(str(r.get("provider") or ""))]
    if paid:
        problems.append("%d non-local cost row(s) (%s)" % (len(paid), sorted({str(r.get("provider")) for r in paid})))
    attempts = [r for r in refused if CLOUD_HOST.search(str(r.get("host") or ""))]
    if attempts:
        problems.append("%d blocked attempt(s) to cloud model hosts, e.g. a model-catalogue fetch (%s)" % (
            len(attempts), sorted({"%s from %s" % (r.get("host"), r.get("caller")) for r in attempts})[:3]))
    nonlocal_turns = [answering_model(t) for t in turns if t and t.get("payload") and served_by(t).get("local") is False]
    if nonlocal_turns:
        problems.append("%d turn(s) not served locally (%s)" % (len(nonlocal_turns), nonlocal_turns[:3]))
    if problems:
        return result(cid, name, FAIL, "; ".join(problems))
    return result(cid, name, PASS, "no cloud model send, no paid row, no cloud model host tried, every turn local")


def check_nothing_else_leaves(egress_rows: List[dict], refused: List[dict]) -> dict:
    """Offline means offline: background work (feeds, notifications, discovery)
    should not keep reaching for the network either. Reported apart from (6) so
    a feed fetch is never mistaken for a cloud model call."""
    cid, name = "6b", "Nothing else tries the network"
    other_sends = [r for r in egress_rows if r.get("kind") == "call" and not is_model_send(r)]
    probes = [r for r in refused if r.get("kind") == "route_probe"]      # no packet: not a try
    other_tries = [r for r in refused if r.get("kind") != "route_probe"
                   and not CLOUD_HOST.search(str(r.get("host") or ""))]
    if not other_sends and not other_tries:
        return result(cid, name, PASS, "no other send recorded, no other connection tried" + (
            "; %d route probe(s) not counted (a UDP route lookup sends no packet)" % len(probes) if probes else ""))
    callers = sorted({str(r.get("caller") or "?").split(":")[0] for r in other_tries})
    return result(cid, name, FAIL, "%d other send(s) logged, %d connection(s) blocked; from %s" % (
        len(other_sends), len(other_tries), ", ".join(callers[:5]) or "egress-log only"))


# ── the --with-arbiter preflight ───────────────────────────────────────────

def deep_seat_ready(model_id: str, seat_files: Optional[dict], record: Optional[dict]):
    """Can a scratch arbiter start the deep seat? (ok, why). `seat_files` is
    model_store.seat_file_map()[model_id] as the scratch instance sees it;
    `record` is model_store.get(model_id). Checked before the owner's Friday is
    stopped, so a run that could only fail costs no stop."""
    if not model_id:
        return False, "no deep seat is configured (capability_routing.heavy_hitter)"
    if not seat_files or not seat_files.get("gguf"):
        return False, "%s is not in the scratch model store, so the arbiter has nothing to load" % model_id
    if not Path(str(seat_files["gguf"])).is_file():
        return False, "%s: weights not found at %s" % (model_id, seat_files["gguf"])
    engine = str((record or {}).get("engine") or "").strip()
    if engine and not Path(engine).is_file():
        return False, "%s: its declared engine is missing (%s); stock llama.cpp cannot load it" % (model_id, engine)
    return True, "%s: weights and engine found" % model_id


def arbiter_settled(status: Optional[dict]):
    """Has the arbiter given the deep turn's lease back and put the parked
    seats back? (ok, why). `status` is /api/arbiter/status -> arbiter."""
    if not status:
        return False, "no arbiter status"
    lease = status.get("lease")
    if lease:
        return False, "a lease is still held (%s)" % (lease.get("kind") or lease.get("holder") or "?")
    state = str(status.get("state") or "")
    if state != "DEFAULT":
        return False, "the arbiter is %s, not back to its plan" % (state or "in no state")
    return True, "no lease held; the arbiter is back to its plan"


# ── the report ─────────────────────────────────────────────────────────────

def table(results: List[dict], header: str = "") -> str:
    lines = [header] if header else []
    lines += ["| # | Check | Verdict | Why |", "|---|---|---|---|"]
    for r in results:
        why = str(r.get("why") or "").replace("|", "/").replace("\n", " ")
        lines.append("| %s | %s | **%s** | %s |" % (r["id"], r["name"], r["verdict"], why[:220]))
    return "\n".join(lines)


def overall(results: List[dict]) -> str:
    vs = {r["verdict"] for r in results}
    return PASS if vs == {PASS} else (BLOCKED if BLOCKED in vs and FAIL not in vs else FAIL)
