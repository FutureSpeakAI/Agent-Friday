"""Text chat: system one chooses the tool, the model answers (DA-0).

The same ``laya_router.route`` that routes the local voice front runs before a
typed chat turn when the owner chose it (setting ``chat_tool_routing`` =
"laya"; unchosen means the model calls its own tools, exactly as before).

  LOCAL MODEL  tool    the router's tool runs through ``agent._execute_tool``
                       (the choke point every model call takes) and its result
                       reaches the model fenced as untrusted data, so the model
                       answers from it. The model keeps its catalogue.
               ask     the router's one question is the whole turn.
               defer / no_tool
                       the model's own turn, native tool calling untouched.
  CLOUD MODEL  only a ``tool`` the router is highly sure of (fast path); the
               result is scrubbed like any cloud tool result, and the model
               still holds its full catalogue and may call more. Nothing else
               changes for a cloud turn: no ask, no downgrade.

  SHADOW       (D1, Stephen 12-07) the router routes the line and logs her pick,
               and nothing she picks runs: the model's turn is exactly as
               if the setting were off. After the model's own turn,
               ``record_shadow`` puts her pick beside the tools the model
               actually called (chat_shadow.jsonl; never the text). That row
               is the evidence for going live (ftv specs
               LAYA_SHADOW_TO_LIVE_2026-12-07, bars G1-G7).

The setting is the owner's: model -> shadow -> laya turns up only on the owner's
press on Friday's page (services/guarded_settings, core._save_settings_locked);
turning it down is always allowed, from anywhere (L2's one-step off).

The router decides; this module never builds a command as free text, and it
has no way to run a tool except the governed runner. The receipt (layer,
confidence, runner-up, whether it ran) is written into the turn's TurnPlan and
so appears in the turn receipt. Off the record the router writes no log.
"""
from __future__ import annotations

import json
import logging
import time
from dataclasses import dataclass
from typing import Callable, Optional, Sequence

_log = logging.getLogger("friday.chat_tool_routing")

SETTING = "chat_tool_routing"
MODES = ("laya", "shadow", "model")
SHADOW_LOG = "chat_shadow.jsonl"
#: At most this many of the model's tool names are kept on a shadow row.
MAX_MODEL_TOOLS = 8

#: A cloud model keeps its own judgement: the router may only save it a round
#: when it is this sure (the sealed tier-0 patterns report 0.95).
CLOUD_MIN_CONFIDENCE = 0.9

#: Router layers that read the owner's screen or item index.
_SCREEN_LAYERS = frozenset({"point_act", "resolver", "safe_write"})


def mode(settings: Optional[dict]) -> str:
    """"laya" or "shadow" only when the owner chose it; anything else, including unchosen, is "model".

    A value in settings.json is only a claim: it counts as far as the owner's own press recorded it
    (services/guarded_settings.effective), so a hand edit or a restored file that says "laya" with no
    matching record reads as "model". The read is cached in memory and never waits on the keychain."""
    raw = (settings or {}).get(SETTING) if isinstance(settings, dict) else None
    v = raw.strip().lower() if isinstance(raw, str) else ""
    v = v if v in ("laya", "shadow") else "model"
    try:
        from agent_friday.services import guarded_settings as _gs
        _gs.follow_file(SETTING, v)       # a file turned down turns the owner's record down with it
        if v == "model":
            return v
        return _gs.effective(SETTING, v)
    except Exception:
        return "model"


def enabled(settings: Optional[dict]) -> bool:
    """Laya acts on typed turns."""
    return mode(settings) == "laya"


def active(settings: Optional[dict]) -> bool:
    """The router runs on typed turns: acting (laya) or only watching (shadow)."""
    return mode(settings) in ("laya", "shadow")


@dataclass
class TurnRoute:
    route: object                 # laya_router.Route
    action: str                   # "run" | "ask" | "model" | "shadow" (nothing runs)
    cloud: bool = False
    off_record: bool = False      # nothing about this turn is counted or logged (laya_status, chat_shadow.jsonl)
    would: Optional[str] = None   # shadow: the action she would have taken ("run" | "ask" | "model")


def decide(message: str, data: Optional[dict], *, settings: Optional[dict],
           held: Sequence[str], local: bool, off_record: bool = False,
           trusted: Optional[bool] = None,
           route_fn: Optional[Callable] = None,
           conversation_id: Optional[str] = None) -> Optional[TurnRoute]:
    """Route one typed turn, or None when this path is not in play.

    None means "take today's path" and the router is never called: the setting
    is not "laya" or "shadow", or the turn is not the owner's own short line typed
    in the app on this PC (reflex_chat.trusted_surface), or the router failed.
    In shadow the route is the one she would have taken (``would``) and the
    action is "shadow": nothing runs and nothing is asked.
    """
    try:
        m = mode(settings)
        if m not in ("laya", "shadow"):
            return None
        if trusted is None:
            from agent_friday.services import reflex_chat
            trusted = reflex_chat.trusted_surface(data, message)
        if not trusted:
            return None
        from agent_friday.services import laya_router as _lr
        own_route = route_fn is None or route_fn is _lr.route
        if route_fn is None:
            if not _lr.ready():
                _lr.warm()                  # the encoder loads off the turn's path
            from agent_friday.services import laya as _laya
            route_fn = _laya.route_turn          # the contract: one deadline, a receipt, sealed rules on a hang
        r = route_fn(message, tools=list(held), surface="chat", log=not off_record,
                     trusted=bool(local), quiet=False, conversation_id=conversation_id,   # no screen rungs for a cloud seat
                     **({"safe_writes": False} if own_route else {}))
        # Safe writes ride the main composer (reflex_chat) only: never here, whatever route_fn returned.
        if local:
            action = {"tool": "run", "ask": "ask"}.get(r.decision, "model")
        else:
            # A cloud model never gets a point-and-act or resolver result: it names items on the owner's screen
            # ("opened <title>. Other matches: ..."). Those layers answer on a local seat only, as voice does.
            action = ("run" if r.decision == "tool" and r.layer not in _SCREEN_LAYERS
                      and float(r.confidence or 0.0) >= CLOUD_MIN_CONFIDENCE else "model")
        if getattr(r, "layer", "") == "safe_write":
            return None                     # never carried here, whatever a route_fn returned
        if action == "ask" and not r.question:
            action = "model"
        if m == "shadow":
            return TurnRoute(r, "shadow", cloud=not local, off_record=bool(off_record), would=action)
        return TurnRoute(r, action, cloud=not local, off_record=bool(off_record))
    except Exception as e:  # noqa: BLE001
        _log.warning("chat tool routing failed, taking the model's turn: %s", e)
        return None


#: Laya's own top-k, given to the backup when she is not sure (MODEL_TIERS §5a: recall@12 96.2%;
#: smaller lists lost the right tool far more often than they helped).
LAYA_SHORTLIST_K = 12


def _routing_mode(mode: Optional[str]) -> str:
    """The owner's routing mode, normalised by cloud_intent's own lists (an old 'smart' reads as
    local_preferred; anything unknown reads as the factory default)."""
    from agent_friday.services import cloud_intent as ci
    m = str(mode or "").strip().lower()
    m = ci.MODE_ALIASES.get(m, m)
    return m if m in ci.MODES else ci.DEFAULT_MODE


def laya_tool_plan(message: str, tools: Sequence[dict], *, mode: Optional[str]) -> Optional[dict]:
    """What Laya's ranking (services/laya_tool_ranker, S4) does to this turn's tools, by routing mode.

    {"kind", "tools" (names), "where" ("local"|"cloud"), "cloud_intent", "margin", "order" (every name,
    her order)}, or None when she has no ranking (today's path, untouched):
      pick       sure (margin >= SURE) in a local mode: only her pick, on this computer
      escalate   not sure, local_preferred: her top 12 to the cloud, intent "laya_escalation"
      shortlist  not sure, local_only: her top 12 to the local model; never the cloud
      order      cloud_only: every tool, in her order
    Names and numbers only: the owner's words never enter the plan.
    """
    try:
        from agent_friday.services import laya_tool_ranker as _ltr
        r = _ltr.rank(list(tools or []), message)
    except Exception as e:  # noqa: BLE001
        _log.debug("laya tool plan unavailable: %s", e)
        return None
    if r is None or not r.order:
        return None
    m = _routing_mode(mode)
    sure = r.margin >= _ltr.SURE
    order = list(r.order)

    def _plan(kind, tools, where, intent=None):
        return {"kind": kind, "tools": tools, "where": where, "cloud_intent": intent, "margin": r.margin,
                "order": order}

    if m == "cloud_only" or m == "cloud_preferred":
        return _plan("order", list(order), "cloud")
    if sure:
        return _plan("pick", [order[0]], "local")
    short = order[:LAYA_SHORTLIST_K]
    if m == "local_preferred":
        return _plan("escalate", short, "cloud", "laya_escalation")
    return _plan("shortlist", short, "local")


def _by_name(tools: Sequence[dict]) -> dict:
    return {str(t.get("name")): t for t in (tools or []) if isinstance(t, dict) and t.get("name")}


def local_tools(plan: Optional[dict], catalogue: Sequence[dict], *, loader: Optional[dict] = None) -> Optional[list]:
    """The tools a LOCAL seat holds under her plan: her pick or her top 12, the catalogue's own schemas in her
    order, plus the catalogue loader when there is one (anything else stays reachable on this computer).

    None means "today's list": no plan, a cloud plan ("order" is for a cloud seat), or none of her names held.
    An "escalate" plan on a local seat gives the local model her shortlist: the hand-off to the cloud is the
    owner's one tap (S4b-2), never this function.
    """
    if not plan or plan.get("kind") not in ("pick", "shortlist", "escalate"):
        return None
    held = _by_name(catalogue)
    out = [held[n] for n in plan.get("tools") or [] if n in held]
    if not out:
        return None
    return out + ([loader] if loader else [])


def cloud_tools(plan: Optional[dict], catalogue: Sequence[dict]) -> Sequence[dict]:
    """A CLOUD seat keeps every tool; with a plan they come in her order (unranked ones after, as they were)."""
    names = (plan or {}).get("order") or (plan or {}).get("tools")
    if not names:
        return catalogue
    rank = {n: i for i, n in enumerate(names)}
    base = list(enumerate(catalogue or []))
    return [t for _, t in sorted(base, key=lambda it: (rank.get(str(it[1].get("name")), len(rank)), it[0]))]


def ask_result(tr: TurnRoute) -> dict:
    """The router's one question as an instant reply: a template line (a rule
    asked, never a model) with its Laya receipt."""
    from agent_friday.services import laya_templates
    ask = laya_templates.rule_question(tr.route.question, "laya_router")
    return {"reply": ask.text, "tool_trace": [], "actions": [], "laya": ask.receipt()}


def run(tr: TurnRoute, *, session_ctx: Optional[dict], pii_lookup=None,
        run_tool: Optional[Callable[[str, dict], str]] = None) -> Optional[dict]:
    """Execute a ``run`` route through the governed runner.

    Returns the tool_trace entry {"name", "input", "result"}, or None when
    nothing ran (a runner that raised is the model's turn, not a failed one).
    The session context is the turn's own, with ``chosen_by`` naming the route
    layer, so the governance receipt says who proposed the call.
    """
    r = tr.route
    if tr.action != "run" or r.decision != "tool" or not r.tool:
        return None
    ctx = dict(session_ctx or {})
    # The owner mark (gate: ctx["owner_utterance"]) is the voice router's alone. A typed line routed here
    # never carries it, so "quiet until morning" typed in chat is a card, exactly as a model's call is.
    ctx.pop("owner_utterance", None)
    ctx["chosen_by"] = "laya_router:" + str(r.layer or "rule")
    if run_tool is None:
        def run_tool(name, args):
            from agent_friday.services import agent
            return agent._execute_tool(name, args, pii_lookup=pii_lookup, session_ctx=ctx)
    try:
        from agent_friday.services import laya_router as _lr
        result = _lr.execute(r, run_tool)
    except Exception as e:  # noqa: BLE001
        _log.warning("routed tool %s raised, taking the model's turn: %s", r.tool, e)
        return None
    return {"name": r.tool, "input": dict(r.args),
            "result": str(result if result is not None else "")}


def result_block(tr: TurnRoute, entry: dict) -> str:
    """The result as the model reads it: the voice path's fenced block."""
    from agent_friday.services import voice_front
    return voice_front.result_block(tr.route.label, entry.get("result") or "")


def attach_block(messages: list, block: str) -> bool:
    """Append ``block`` to the newest user turn. False when there is none."""
    if not messages or not block:
        return False
    last = messages[-1]
    if not isinstance(last, dict) or last.get("role") != "user":
        return False
    cur = last.get("content")
    if isinstance(cur, str):
        last["content"] = cur + block
    elif isinstance(cur, list):
        last["content"] = list(cur) + [{"type": "text", "text": block.lstrip("\n")}]
    else:
        return False
    return True


def receipt(tr: TurnRoute, *, ran: Optional[str], outcome: str) -> dict:
    """The route's receipt in the shape the voice path writes (laya_router.
    surface_receipt), plus where it was and what came of it."""
    from agent_friday.services import laya_router as _lr
    return dict(_lr.surface_receipt(tr.route, ran=ran), surface="chat", mode="laya",
                seat="cloud" if tr.cloud else "local", outcome=outcome)


def record(turn_id: Optional[str], tr: TurnRoute, *, ran: Optional[str], outcome: str) -> None:
    """Put the route's receipt in this turn's TurnPlan (and so its receipt), and count the turn for Laya's status
    readout (seat and outcome only; never off the record)."""
    if not tr.off_record:
        try:
            from agent_friday.services import laya_status
            laya_status.note_turn(tr, outcome)
        except Exception as e:
            _log.debug("chat route not counted: %s", e)
    try:
        from agent_friday.services import turn_plan as _tp
        if not turn_id:
            return
        _tp.attach_route(turn_id, receipt(tr, ran=ran, outcome=outcome),
                         "laya_router: %s (%s)" % (tr.route.decision, tr.route.layer))
    except Exception as e:  # noqa: BLE001
        _log.debug("chat route receipt not recorded: %s", e)


def shadow_path():
    from agent_friday.services import laya_router as _lr
    return _lr.log_path().parent / SHADOW_LOG


def record_shadow(tr: TurnRoute, tool_trace) -> None:
    """After the model's own turn: her pick beside the tools the model called. Names only: never the text,
    a text hash or any argument. Nothing is written for a turn off the record."""
    if tr is None or tr.action != "shadow" or tr.off_record:
        return
    try:
        names = []
        for e in tool_trace or []:
            n = e.get("name") if isinstance(e, dict) else None
            if isinstance(n, str) and n and n not in names:
                names.append(n)
        r = tr.route
        tool = getattr(r, "tool", None) if tr.would == "run" else None
        row = {"at": time.strftime("%Y-%m-%dT%H:%M:%S"), "surface": "chat",
               "seat": "cloud" if tr.cloud else "local", "would": tr.would,
               "decision": getattr(r, "decision", None), "tool": tool,
               "layer": getattr(r, "layer", None), "confidence": getattr(r, "confidence", None),
               "model_tools": names[:MAX_MODEL_TOOLS],
               "agree": (tool in names) if tr.would == "run" else None}
        p = shadow_path()
        p.parent.mkdir(parents=True, exist_ok=True)
        with open(p, "a", encoding="utf-8") as f:
            f.write(json.dumps(row) + "\n")
    except Exception as e:
        _log.debug("shadow outcome not recorded: %s", e)
