import os
import io
import json
import glob
import subprocess
import base64
import secrets
import sys
import traceback
import uuid
import threading
import asyncio
import re
import html
import calendar
import time as _time
import hashlib as _hashlib
import hmac as _hmac
import queue as _queue
import contextvars as _contextvars
from agent_friday.services.reasoning_trace import current as _rt_current
from agent_friday.services import cloud_intent as _cloud_intent
from agent_friday.services.chat_tool_routing import ToolChoiceUnsure as _ToolChoiceUnsure
from agent_friday.services import off_record as _off_record_mod
from agent_friday.services import phone_outside_text as _phone_outside_text
from agent_friday.services import local_offer as _local_offer
from agent_friday.services.turn_context import TURN_CONTEXT_CLOSE, TURN_CONTEXT_OPEN
from agent_friday.services import outage_fallback as _outage_fallback
import difflib as _difflib
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, date, timedelta
from pathlib import Path
from collections import deque as _deque
from functools import wraps
from flask import (Flask, Blueprint, jsonify, request, send_from_directory,
                   send_file, session, redirect, url_for, Response, stream_with_context)
import agent_friday.core as core
from agent_friday.core import (
    ANTHROPIC_MODEL_DEFAULT,
    CHAT_HISTORY,
    FRIDAY_PASSWORD,
    _load_agent_personality,
    _load_chat_history,
    _load_settings,
    _log_context,
    _rehydrate_pii,
    _save_chat_history,
    _scrub_pii,
    _settings_system_prefix,
    get_anthropic_client,
    process_register,
    process_remove,
)  # noqa: E501
from agent_friday.services.action_policy import seal_system_prompt
from agent_friday.services.agent import (
    ACTION_PERMISSION_POLICY,
    prepare_confirmation_ctx,
    resume_confirmed_action,
    CLAUDE_TOOLS,
    _CC_PERMISSION,
    _call_claude_agent,
    _generate_agent,
    _maybe_handle_navigate_intent,
    _maybe_handle_open_intent,
    _pilot_call,
    _resolve_workspace,
)  # noqa: E501
from agent_friday.services.model_router import (
    CITATION_INSTRUCTIONS,
    _build_context_prompt,
    honest_limits_block,
    _build_emotional_tone_block,
    _build_memory_context_block,
    _build_session_continuity_block,
    _call_claude,
    _call_ollama,
    _call_openai,
    _compress_trajectory,
    _current_session_id,
    _factcheck_news_citations,
    validate_toolcall_integrity,
    _generate_text,
    _get_context_compressor,
    _get_context_pruner,
    _get_conversation_memory,
    _get_friday_system_prompt,
    _get_vault_control,
    _index_chat_turn,
    _predict_route_provider,
    _vault_cloud_fallback,
    _vault_local_only,
)  # noqa: E501
from agent_friday.services.library import cite as _library_cite
from agent_friday.services.response_provenance import (
    mark_unverified_citations as _mark_unverified_citations,
    warn_if_ungrounded_claim as _warn_if_ungrounded_claim,
)  # noqa: E501

chat_bp = Blueprint('chat', __name__)

# Chat-turn failures must survive a pythonw launch (no console): the "friday"
# logger writes to ~/.friday/friday.log, so log tracebacks there — stderr from
# traceback.print_exc() is simply lost in production.
import logging as _logging
from agent_friday.routes._errors import (api_error, error_text, exception_text,
                                         log_failure, public_result)
_LOG = _logging.getLogger("friday.chat")

#: Said in place of an image description when no Google Gemini key is
#: connected: what is missing and where to add it, not a provider exception.
_NO_VISION_KEY = ("[I can't look at images yet: no Google Gemini key is "
                  "connected. You can add one in Settings > Connections.]")


def _gemini_connected() -> bool:
    """Is a Google Gemini key available for cloud vision? Fails open, so a
    registry that cannot be read leaves the existing path (and its own
    error handling) in charge."""
    if core.GEMINI_API_KEY:
        return True
    try:
        from agent_friday.services.provider_registry import get_provider_registry
        return bool(get_provider_registry().is_provider_available("google-gemini"))
    except Exception:
        return True

# security-boundary.md §19 row 11: the vision prompt sent alongside a
# screenshot/camera frame to Gemini. Both call sites used to duplicate this
# literal inline; a single shared constant means they cannot drift apart.
# It is a fixed, self-authored string with no user data by construction —
# registered trusted below so gating it is a no-op today — but the two call
# sites now actually call the gate, so a future edit that interpolates user
# text into this prompt is protected instead of silently shipping ungated.
VISION_SCREEN_PROMPT = (
    "Briefly describe what is visible on this screen. Focus on text, UI "
    "elements, and data shown. Be concise (2-3 sentences)."
)
try:
    from agent_friday.services.egress_gate import register_trusted_text as _rvsp
    _rvsp(VISION_SCREEN_PROMPT)
except Exception:
    pass


def _gate_vision_prompt(text: str) -> str:
    """Gate the vision-screen prompt before it reaches Gemini. FAIL-CLOSED."""
    try:
        from agent_friday.services import egress_gate as _eg
    except Exception:
        return VISION_SCREEN_PROMPT
    try:
        gated = _eg._gate_text(text, "google-gemini", "vision.prompt")
        return gated if gated else VISION_SCREEN_PROMPT
    except _eg.NeverSendBlocked:
        return VISION_SCREEN_PROMPT
    except Exception:
        return VISION_SCREEN_PROMPT



# ── Conversations (docs/design/implemented/conversations-and-concurrency.md §3.1) ───────
#
# Every turn belongs to a conversation. Until now there was ONE transcript: the
# global CHAT_HISTORY list, which "+ New Chat" deleted outright. Two chats open
# at once shared it, so concurrent turns interleaved into each other's context.
#
# The legacy list is still written, deliberately, for one release: /api/chat/
# history, the voice path and several panels still read it, and changing them
# all in the same commit would make a large change unreviewable. The
# conversation store is the source of truth for CONTEXT — which is the half
# that corrupts — and the legacy list is a mirror that will be dropped.



def _cloud_tool_set(pilot=None, base=None):
    """(tools, catalogue_all) for a cloud OpenAI-format turn.

    With the catalogue on, the cloud sends the opening set (resident tools
    plus the loader) and the loop loads the rest by name or query; with it
    off, every schema goes as before. Same shape as the local-seat branch.
    `base` is the turn's catalogue (`_ag_tools_for_turn`: the always-on tools,
    the workspace's own, the hub's in a hub chat); the always-on ones without.
    """
    base = CLAUDE_TOOLS if base is None else base
    try:
        from agent_friday.services import tool_catalogue as _TCat
        if _TCat.enabled() and base:
            return _TCat.opening_set(base, pilot=pilot), base
    except Exception:
        pass
    return base, None


def _fit_tools(model_id, tools, prompt_cost=0, intent=None,
               system=None, messages=None):
    """As much of the tool registry as this seat can hold. Never raises.

    THE SINGLE AUTHORITY on what fits. `_via_ollama` and `_call_openai` also
    used to fit, independently, against a prompt this call had already grown
    with its own `[SEAT]` note — so one turn was budgeted three times and the
    trims compounded (75 -> 10 -> 8, observed). They now pass a `FittedTools`
    result straight through; this is where the decision is made.

    `system`/`messages` let the budget MEASURE the rendered prompt against the
    seat's own tokenizer instead of estimating it. `intent` is the user's
    message, so the tool the turn is obviously about outranks cheap schemas.
    """
    try:
        from agent_friday.services.tool_budget import fit_tools_to_seat
        return fit_tools_to_seat(model_id, tools, prompt_cost=prompt_cost,
                                 intent=intent, system=system,
                                 messages=messages)
    except Exception:
        return list(tools or []), None

#: The transcript is budgeted in TOKENS, not messages, and the window is only
#: allowed to move in whole steps.
#:
#: Counting messages was the original mistake. A hundred messages is anywhere
#: between 10,000 and 20,000 tokens depending on whether they are one-line
#: questions or multi-paragraph answers, and an ordinary conversation moves
#: through that whole range as short old messages age out and long new ones
#: arrive. Measured: consecutive turns carrying prompts of
#: 10,209 and then 20,092 tokens. The larger one cost forty seconds of prompt
#: evaluation on its own, and the swing between them crossed several tool
#: budget steps, which changed the tool list, which broke the prefix cache as
#: well. One unbudgeted number was doing both kinds of damage at once.
#: 8,000, and the tighter 5,000 was tried first and is worse. A smaller budget
#: means a smaller window, and a smaller window is exhausted sooner, so the
#: start index has to move more often: simulated over 200 turns, 5,000 moved
#: the window 53 times against 18 at 8,000, and left the worst turn-to-turn
#: cost swing higher rather than lower (1.59x against 1.39x).
#:
#: Which matters more is settled by measurement, not taste. The fast turns on
#: this machine were fast because the cache HIT, not because the prompt was
#: small — 3.8 seconds on a ~20,000-token prompt. A miss costs about forty
#: seconds whatever the size. So 18 misses at ~45s beats 53 at ~39s, by a
#: factor of two and a half, and the extra 3,000 tokens the larger budget
#: carries are free on every turn that hits.
_HISTORY_TOKEN_BUDGET = 8000

#: Never carry fewer than this many messages, whatever they cost. A budget that
#: can starve the transcript to nothing would answer a follow-up question with
#: no idea what it follows.
_HISTORY_MIN_MESSAGES = 12

#: Chars per token. The same rough figure `tool_budget` uses; exactness is not
#: the point here, stability is.
_CHARS_PER_TOKEN = 4

#: The window's start index moves in multiples of this and no less.
_HISTORY_STEP = 20


#: Told to a cloud model whenever this turn's private values were masked.
#: Registered as trusted Friday-authored text: it names identifier types
#: ("ssn", "cc"), and the egress gate would otherwise withhold it as sensitive
#: and send its "no local model" note instead -- the model then refused every
#: action on a masked value.
PRIVACY_PLACEHOLDERS_NOTE = (
    "== PRIVACY PLACEHOLDERS ==\n"
    "Some private values in your context appear as tags like "
    "[PII:type:hash] (types: addr, phone, email, ssn, cc, name). "
    "These are stable references to real data on the user's device. "
    "Use them in your reply EXACTLY as written when you need to "
    "reference the underlying value — they will be substituted "
    "with the real data before the user sees your response. "
    "Use them the same way in tool arguments (an address to "
    "email, a number to call): the tool runs on the user's "
    "device and receives the real value. A tag is never a "
    "reason to refuse or to ask the user to repeat the value."
)
try:
    from agent_friday.services.egress_gate import register_trusted_text as _rpn
    _rpn(PRIVACY_PLACEHOLDERS_NOTE)
except Exception:
    pass


#: The marks around the per-turn context at the top of the newest user turn
#: (see _prep_for). The opening line says who wrote it, so the clock and the
#: retrieved notes are read as Friday's context, never as the user's words.
#: Defined in services/turn_context (imported above), which kg_fastpath also reads.


def turn_context_block(tail: str) -> str:
    """The per-turn context as it opens the newest user turn.

    Each mark is a paragraph of its own. The egress gate judges message text
    paragraph by paragraph and recognises Friday's own registered text (the
    placeholder note, the clock) only as a whole paragraph: a mark on the line
    next to one fused them, and the note, which names identifier types, was
    withheld on a guarded cloud turn. Derived text cannot claim authority over
    the action policy (strip_authority_overrides)."""
    from agent_friday.services.action_policy import strip_authority_overrides
    return (TURN_CONTEXT_OPEN + "\n\n"
            + strip_authority_overrides(tail, source="/api/chat turn context").strip()
            + "\n\n" + TURN_CONTEXT_CLOSE + "\n\n")


def _scrub_messages_pii(messages, lookup) -> None:
    """Mask private values in every message for a cloud call, in place.

    Plain-string content and the text parts of block content (a turn carrying
    context or an attachment) are both masked into `lookup`. A block left raw
    sends the address to the egress gate, which withholds the whole
    paragraph, and a tool can then never be given the value.
    """
    for m in messages:
        c = m.get('content')
        if isinstance(c, str) and c:
            m['content'], sub = _scrub_pii(c)
            lookup.update(sub)
        elif isinstance(c, list):
            for block in c:
                if (isinstance(block, dict) and block.get('type') == 'text'
                        and isinstance(block.get('text'), str) and block['text']):
                    block['text'], sub = _scrub_pii(block['text'])
                    lookup.update(sub)


def _history_start(history) -> int:
    """Where this turn's transcript begins — by token cost, in whole steps.

    A SLIDING WINDOW AND A PROMPT CACHE CANNOT BOTH WORK.

    This was `CHAT_HISTORY[-100:]`. Each turn appends a user message and an
    assistant message, so the window slid by two and EVERY message changed
    position. A seat's prefix cache can only reuse text that is byte-identical
    from the first token, so a transcript where message one is a different
    message than it was last turn matches nothing — and nothing after it can
    match either.

    Measured by recording what Friday actually sent: ninety-five messages per
    turn, none of them in the same place twice, and the seat dutifully
    reprocessing the entire ~21,000-token prompt at about 500 tokens a second.
    Forty-three seconds, every turn, to rebuild something it already had. The
    same seat, given a prompt that genuinely repeated, answered in 0.43s.

    Two rules, and they do different jobs:

    The BUDGET bounds what the transcript costs. Walking back from the newest
    message until `_HISTORY_TOKEN_BUDGET` is spent gives a transcript of
    roughly constant size in the only unit the seat cares about, instead of one
    that doubles because the last few answers happened to be long.

    The STEP bounds how often the window moves. Rounding the start index UP to
    a multiple of `_HISTORY_STEP` keeps it inside the budget while letting it
    sit still for several turns at a time; when it does move it jumps, and one
    turn pays for a cache miss instead of every turn paying for one. That is
    the bargain compaction makes, and the same one
    `tool_budget._BUDGET_QUANTUM` makes for the tool list.

    Accepts the history itself rather than a count, because a count cannot be
    weighed.
    """
    rows = list(history or [])
    total = len(rows)
    if total <= _HISTORY_MIN_MESSAGES:
        return 0

    # Walk back from the newest message until the budget is spent.
    spent = 0
    kept = 0
    for msg in reversed(rows):
        if (msg or {}).get("role") == "system":
            # Never model context (B2/B5), so it must not be charged for
            # either — otherwise the budget shrinks the real transcript to pay
            # for lines the model will never see.
            kept += 1
            continue
        cost = len((msg or {}).get("text") or "") // _CHARS_PER_TOKEN
        if kept >= _HISTORY_MIN_MESSAGES and spent + cost > _HISTORY_TOKEN_BUDGET:
            break
        spent += cost
        kept += 1

    start = max(0, total - kept)
    # UP, not down: rounding down would admit more than the budget allows,
    # which is the failure this function exists to prevent.
    start = min(total, -(-start // _HISTORY_STEP) * _HISTORY_STEP)
    # ...but never past the floor.
    return max(0, min(start, total - _HISTORY_MIN_MESSAGES))


def _conv_id_from(data):
    """The conversation this request addresses; Main when unaddressed.

    Voice, channels and the scheduler predate conversations and send nothing;
    they must keep working, and their output needs a real destination.
    """
    from agent_friday.services import conversations as _conv
    return _conv.resolve(((data or {}).get('conversation_id') or '').strip() or None)


def _cloud_release_conversation(conversation_id):
    """Name this request's conversation for held-detail cards (cloud_release.set_conversation keeps it
    on the request, so a later request on the same thread does not inherit it). Never raises."""
    try:
        from agent_friday.services import cloud_release as _cr
        _cr.set_conversation(conversation_id)
    except Exception:
        pass


def _confirmed_action_response(message, session_ctx):
    """Return the observed result of a stored approval before model dispatch."""
    entry = resume_confirmed_action(session_ctx)
    if entry is None:
        return None
    result = str(entry.get("result") or "The tool returned no output.")
    # Tool output is data. A fence keeps shell output or source HTML from
    # becoming active markup in the chat renderer.
    fence = "`" * max(3, max((len(s) for s in re.findall(r"`+", result)), default=0) + 1)
    reply = f"Result of the action you approved:\n\n{fence}\n{result}\n{fence}"
    user_msg = {'id': str(uuid.uuid4()), 'timestamp': datetime.now().isoformat(),
                'role': 'user', 'text': message, 'pinned': False, 'sources': []}
    friday_msg = {'id': str(uuid.uuid4()), 'timestamp': datetime.now().isoformat(),
                  'role': 'friday', 'text': reply, 'pinned': False, 'sources': []}
    _persist_turn(session_ctx.get("conversation_id"), user_msg, friday_msg)
    _save_chat_history(CHAT_HISTORY)
    actions = []
    if entry.get("name") == "navigate":
        match = re.match(r"^NAV_OK:([^\s]+)", result)
        workspace = _resolve_workspace(match.group(1)) if match else None
        if workspace:
            actions.append({"type": "navigate", "workspace": workspace})
    return jsonify(public_result({"status": "ok", "response": reply,
                                  "user_msg": user_msg, "friday_msg": friday_msg,
                                  "sources": [], "tool_trace": [entry], "actions": actions},
                                 "Couldn't resume the approved action"))


def _served_by_no_model(kind):
    """`served_by` for a reply no model wrote (a rule, a refusal, a held turn).

    Every reply says who answered it. The turns that never reach a model used to say nothing,
    which a client cannot tell from "the server did not record it"; this says it: no model,
    and why (`kind`). `answered_by` stays absent on purpose, so nothing reads a model id out
    of it. A remote's status line shows "no model" for it, never a guessed one.
    """
    return {"model": None, "provider": "none", "local": True, "answered": False,
            "no_model": True, "kind": kind}


def _instant_response(message, result, conversation_id):
    """Answer a turn that a rule or the item resolver settled without a model.

    `result` is services/reflex_chat's {"reply", "tool_trace", "actions",
    "outcome"}. The exchange is written to the conversation like any other.
    """
    reply = result.get("reply") or ""
    # A str reply is kept as it is: one that quotes a tool's exception text is marked, and
    # public_result below swaps it. str() would drop the mark.
    reply = reply if isinstance(reply, str) else str(reply)
    # A reply that names rows from the owner's screen (a title, a sender) is shown to them live, but the
    # conversation keeps a neutral line: the next turn's model may be a cloud model that reads the history.
    kept = result.get("history_text") or reply
    kept = kept if isinstance(kept, str) else str(kept)
    user_msg = {'id': str(uuid.uuid4()), 'timestamp': datetime.now().isoformat(),
                'role': 'user', 'text': message, 'pinned': False, 'sources': []}
    friday_msg = {'id': str(uuid.uuid4()), 'timestamp': datetime.now().isoformat(),
                  'role': 'friday', 'text': kept, 'pinned': False, 'sources': []}
    _persist_turn(conversation_id, user_msg, friday_msg)
    _save_chat_history(CHAT_HISTORY)
    return jsonify(public_result({"status": "ok", "response": reply,
                                  "user_msg": user_msg, "friday_msg": friday_msg,
                                  "sources": [], "tool_trace": result.get("tool_trace") or [],
                                  "actions": result.get("actions") or [],
                                  "instant": True,
                                  "served_by": _served_by_no_model("rule"),
                                  "laya": result.get("laya")},
                                 "Couldn't finish that without a model"))


try:
    # The brain's seat warms its prompt head the moment it is ready
    # (services/seat_warm); registered here because the chat routes are
    # loaded by every server and the hook must exist before the first seat.
    from agent_friday.services import seat_warm as _seat_warm
    _seat_warm.install()
except Exception:
    pass


#: Stands in for the reply a stored message never got, so the next turn's model
#: sees the message, sees that it was not answered, and the roles still alternate.
_NO_REPLY_NOTE = "[No reply was given to this message: the turn did not complete.]"

#: A user row whose turn has not (yet) produced a reply.
_UNANSWERED_STATUSES = ("received", "unanswered")

#: Stands in for a turn forget-person took out of Friday's memory
#: (services/forget_derived): the owner's history still shows it, the model
#: does not read it again, and the roles still alternate. One text for every
#: replay path (chat, voice, Crew): conversation_fts.FORGOTTEN_NOTE.
from agent_friday.services.conversation_fts import FORGOTTEN_NOTE as _FORGOTTEN_NOTE  # noqa: E402


def _forgotten_ids(rows):
    """The ids among `rows` that forget-person took out (conversation_fts's
    `forgotten` list). Empty when it cannot be read: the turn is replayed as
    before rather than the chat failing."""
    try:
        from agent_friday.services import conversation_fts as _fts
        # by its own id or, for a line copied into a branch, the turn it came from (meta.copied_from)
        return _fts.forgotten_messages(rows)
    except Exception:
        return set()


def _conv_context(cid, limit=None, exclude_id=None):
    """This conversation's replayable turns — never another conversation's.

    The window starts where `_history_start` says: by token budget, in whole
    20-message steps, over the stored rows. A fixed `[-100:]` slice moved the
    start by two rows on every turn past 100 messages, so the seat's prefix
    cache matched nothing and the whole history was re-read (measured 43 s
    against 0.43 s when the prefix held). The budget walks back from the
    newest row and the start is deterministic in the stored rows, so it is
    the same after a restart. `limit` is an optional hard cap on top.

    `exclude_id` is the running turn's own user row (stored when the turn was
    accepted); the caller appends that message itself. A user row whose turn
    never produced a reply stays in the context, followed by `_NO_REPLY_NOTE`.
    """
    from agent_friday.services import conversations as _conv
    rows = _conv.messages(cid)
    rows = rows[_history_start(rows):]
    if limit:
        rows = rows[-int(limit):]
    # System lines (seat changes, interruption notices) are transparency
    # surfaces, not conversation, and are never replayed into model context.
    rows = [m for m in rows if m.get('role') not in ('system', 'system_report')
            and not (exclude_id and m.get('id') == exclude_id)]
    gone = _forgotten_ids(rows)
    out = []
    for i, m in enumerate(rows):
        role = 'user' if m.get('role') == 'user' else 'assistant'
        text = m.get('text') or ''
        forgotten = bool(text and gone and str(m.get('id')) in gone)
        if forgotten:
            # Forget-person took this turn out of Friday's memory: the owner
            # still sees it, the model gets only the placeholder (no receipts).
            out.append({"role": role, "content": _FORGOTTEN_NOTE})
        elif text:
            if role == 'assistant' and (m.get('meta') or {}).get('library'):
                # A reply that read the Library is recognised wherever history is replayed or summarised.
                _library_cite.remember_library_reply(text)
            if role == 'assistant':
                text = _with_receipts(text, (m.get('meta') or {}).get('receipts'))
            if role == 'assistant' and _posted_result(m.get('meta') or {}):
                # Work that ran outside this chat (an approved card, a task, a workflow) posted
                # its outcome here. It is stored as the owner saw it and replayed as data, never
                # as something Friday or the owner said (services/untrusted_input).
                from agent_friday.services.untrusted_input import wrap as _data_envelope
                text = _data_envelope(text)
            if m.get('imported_from'):
                # A turn brought in from another assistant's history (services/ai_history_import)
                # is a record of what was said there: replayed as data, never as Friday's own
                # words nor as the owner asking anything now.
                from agent_friday.services.untrusted_input import wrap as _data_envelope
                who = 'the owner' if role == 'user' else 'that assistant'
                text = _data_envelope('From the owner\'s %s, %s said: %s'
                                      % (m.get('via') or 'imported AI history', who, text))
            if (m.get('meta') or {}).get('local_only'):
                # A result the local model produced on this PC: replayed with
                # the mark the egress gate withholds from every cloud model.
                from agent_friday.services.egress_gate import mark_local_only
                text = mark_local_only(text)
            out.append({"role": role, "content": text})
        if forgotten or text:
            nxt = rows[i + 1] if i + 1 < len(rows) else None
            if (role == 'user'
                    and (m.get('meta') or {}).get('status') in _UNANSWERED_STATUSES
                    and (nxt is None or nxt.get('role') == 'user')):
                out.append({"role": "assistant", "content": _NO_REPLY_NOTE})
    return out


#: Transcript rows written by work that ran outside the chat turn (approval
#: executors, background tasks, workflows), not by the turn's own model.
_POSTED_RESULT_KINDS = frozenset({"approval_result", "task_result", "crew_result", "crew_dialogue"})


def _posted_result(meta) -> bool:
    return meta.get("kind") in _POSTED_RESULT_KINDS or bool(meta.get("workflow_run_id"))


def _with_receipts(text, receipts):
    """An earlier assistant turn as the model reads it: the one-line record of
    what its tools actually did, then what it said. Without the line a later
    turn sees only the words, and cannot tell "I added it" from a refused
    write (services/completion_receipts.receipt_line)."""
    try:
        from agent_friday.services.completion_receipts import receipt_line
        line = receipt_line(receipts)
    except Exception:
        line = ""
    return (line + "\n" + text) if line else text


def _turn_receipts(*traces, pii_lookup=None):
    """The compact receipts this turn keeps in its assistant message's meta:
    every tool call of every attempt, each once."""
    seen, merged = set(), []
    for trace in traces:
        for entry in (trace or []):
            if id(entry) in seen:
                continue
            seen.add(id(entry))
            merged.append(entry)
    try:
        from agent_friday.services.completion_receipts import compact_receipts
        clean = (lambda t: _rehydrate_pii(t, pii_lookup)) if pii_lookup else None
        return compact_receipts(merged, clean=clean)
    except Exception:
        return []


def _offer_turn_response(message, text, offer, *, conversation_id, workspace='',
                         model='', seat_events=None, flags=None):
    """A turn the local model could not finish: the choice, not the cloud.

    Persists the exchange (the owner's words and what Friday said) and returns the
    chat response with `local_fallback`: the offer the page renders as three
    buttons, nothing preselected. Nothing here calls a model.
    """
    user_msg = {
        'id': str(uuid.uuid4()), 'timestamp': datetime.now().isoformat(),
        'role': 'user', 'text': message, 'pinned': False, 'sources': [],
        'workspace': workspace,
    }
    friday_msg = {
        'id': str(uuid.uuid4()), 'timestamp': datetime.now().isoformat(),
        'role': 'friday', 'text': text, 'pinned': False, 'sources': [],
    }
    _persist_turn(conversation_id, user_msg, friday_msg)
    _save_chat_history(CHAT_HISTORY)
    body = {
        "status": "ok", "response": text, "user_msg": user_msg,
        "friday_msg": friday_msg, "sources": [], "tool_trace": [],
        "model": model, "seat": "local", "local_fallback": offer,
        # Truthful: the local model named here did NOT answer, and nothing else did.
        "served_by": {"model": model, "provider": "local", "local": True,
                      "answered": False},
        "seat_events": seat_events or [],
    }
    body.update(flags or {})
    return jsonify(body)


#: The user row a request stored when its turn was accepted. On the WSGI
#: environ for the same reason as _PASTED_KEYS_ENV: /api/chat/stream runs
#: chat() on a worker thread under a copied request context, which shares the
#: request's environ but not flask.g.
_ACCEPTED_ENV = "friday.accepted_user_msg"

#: The paired phone or tablet a turn came from, set on the environ by tv_gateway/owner_turn (an in-process caller);
#: an HTTP request cannot set an environ key like this, whatever headers it sends (NS-42.1-2).
_DEVICE_ENV = "friday.device"


def _device_from_environ(environ) -> dict:
    """{device_id, device_kind} for the tool context when the turn came from a paired device; {} otherwise. Read by
    provenance.requested(), so what the turn makes names the device and its member."""
    dev = (environ or {}).get(_DEVICE_ENV)
    if not isinstance(dev, dict) or not dev.get("id"):
        return {}
    return {"device_id": str(dev["id"])[:80], "device_kind": str(dev.get("kind") or "device")[:40]}

_CLIENT_ID_UNSAFE = re.compile(r"[^A-Za-z0-9_.:-]")


def _client_message_id(data):
    """The stored id of the owner's message, from the client's own id.

    `client_msg_id` when the client sends one, else its `turn_id`; the client
    reuses the id when it resends the same message, which is what lets the
    store recognise a resend. None when the client sent neither.
    """
    data = data or {}
    raw = str(data.get('client_msg_id') or data.get('turn_id') or '').strip()
    safe = _CLIENT_ID_UNSAFE.sub('', raw)[:80]
    return ('u-' + safe) if safe else None


def _accepted_turn():
    try:
        return request.environ.get(_ACCEPTED_ENV)
    except Exception:
        return None


def _accept_user_message(data):
    """Store the owner's words the moment the turn is accepted.

    The user row is written before any model runs, with meta.status
    "received", so a turn that fails, or a process that dies mid-turn, still
    leaves the message in the conversation and in the next turn's context.
    `_persist_turn` completes the same row ("answered") instead of writing a
    second one; `_settle_accepted_turn` marks it "unanswered" when the turn
    ends without a reply.

    A resend is not a second message: the same client id, or the same text
    as the conversation's last message when that one was never answered,
    reuses the stored row. Idempotent per request.
    """
    env = request.environ
    if _ACCEPTED_ENV in env:
        return env[_ACCEPTED_ENV]
    data = data or {}
    message = data.get('message')
    if not isinstance(message, str) or not message.strip():
        return None
    from agent_friday.services import conversations as _conv
    from agent_friday.services import conversation_provenance as _prov
    cid = _conv_id_from(data)
    mid = _client_message_id(data)
    try:
        existing = _conv.find(cid, mid) if mid else None
        if existing is None:
            last = next((m for m in reversed(_conv.messages(cid))
                         if m.get('role') not in ('system', 'system_report')), None)
            if (last is not None and last.get('role') == 'user'
                    and (last.get('meta') or {}).get('status') in _UNANSWERED_STATUSES
                    and (last.get('text') or '') == message and last.get('id')):
                existing = last
        if existing is not None:
            mid = existing['id']
            _conv.set_meta(cid, mid, status="received")
            for _m in reversed(CHAT_HISTORY):
                if _m.get('id') == mid:
                    _m['status'] = 'received'
                    break
        else:
            mid = mid or str(uuid.uuid4())
            _settings = _load_settings() or {}
            _outside_turn = bool(_phone_outside_text.from_chat_body(data))
            _pmeta = _prov.chat_turn_meta(bool(_settings.get('off_record')) or _outside_turn)
            _conv.append(cid, {"id": mid, "role": "user", "text": message,
                               "pinned": False,
                               "meta": dict(_pmeta, kind="turn", status="received")})
            _mirror = {'id': mid, 'timestamp': datetime.now().isoformat(),
                       'role': 'user', 'text': message, 'pinned': False,
                       'sources': [], 'workspace': data.get('workspace', '') or '',
                       'conversation_id': cid, 'status': 'received'}
            if _prov.stops_storage(_settings) or _outside_turn:
                _mirror['off_record'] = True
            CHAT_HISTORY.append(_mirror)
            try:
                _save_chat_history(CHAT_HISTORY)
            except Exception:
                pass
    except Exception as _e:
        print(f"  [conversations] could not store the message on accept in {cid}: {_e}")
        return None
    rec = {"cid": cid, "id": mid, "answered": False,
           "resent": existing is not None}
    env[_ACCEPTED_ENV] = rec
    return rec


def _settle_accepted_turn():
    """The turn ended without `_persist_turn`: its message stays, "unanswered"."""
    rec = _accepted_turn()
    if not rec or rec.get("answered") or rec.get("settled"):
        return
    rec["settled"] = True
    try:
        from agent_friday.services import conversations as _conv
        _conv.set_meta(rec["cid"], rec["id"], status="unanswered")
    except Exception as _e:
        print(f"  [conversations] could not mark {rec.get('id')} unanswered: {_e}")
    for _m in reversed(CHAT_HISTORY):
        if _m.get('id') == rec["id"]:
            _m['status'] = 'unanswered'
            break


def _turn_web_sources(tool_trace, cid, settings):
    """The registered domains of the web pages this turn read (its tool trace
    and what the web tools noted for this conversation), for the reply's
    provenance (services/web_provenance). None off the record."""
    try:
        from agent_friday.services import web_provenance as _wp
        out = _wp.turn_sources(tool_trace, cid)
        return [] if (settings or {}).get('off_record') else out
    except Exception:
        return []


def _persist_turn(cid, user_msg, friday_msg, meta=None):
    """Write a completed exchange to its conversation (and the legacy mirror).

    When the request's message was stored on accept (`_accept_user_message`),
    that row is completed rather than written again.
    """
    from agent_friday.services import conversations as _conv
    _acc = _accepted_turn()
    _reuse = bool(_acc and not _acc.get("answered") and (not cid or _acc.get("cid") == cid))
    if _reuse:
        cid = _acc["cid"]
        _acc["answered"] = True
        user_msg['id'] = _acc["id"]
    from agent_friday.services import conversation_provenance as _prov
    _settings = _load_settings() or {}
    # Which provider received this exchange, so a later call knows what it
    # may recall directly (services/conversation_provenance).
    _held = _off_record_mod.turn_held()
    _pmeta = _prov.chat_turn_meta(bool(_settings.get('off_record')) or _held)
    # Off the record the conversation store keeps these in memory only
    # (services/off_record), and the mirror rows are marked never to be written.
    _unsaved = _prov.stops_storage(_settings) or _held
    # A fenced ```friday-artifact block in the reply (services/artifacts) is
    # stored as an artifact and replaced with a pointer BEFORE the reply is
    # written anywhere, so the transcript never carries a second copy.
    try:
        from agent_friday.services import artifacts as _art
        _clean, _art_recs = _art.absorb_fenced(
            cid, friday_msg.get('text') or '', settings=_settings)
        if _art_recs:
            friday_msg['text'] = _clean
            friday_msg['artifact_events'] = [
                {"artifact_id": r["id"], "version": r["version"],
                 "kind": r["kind"], "title": r["title"]} for r in _art_recs]
    except Exception as _e:
        print(f"  [artifacts] fenced block not absorbed: {_e}")
    try:
        if _reuse:
            _conv.set_meta(cid, user_msg['id'], status="answered")
        else:
            _conv.append(cid, {"id": user_msg.get('id'), "role": "user",
                               "text": user_msg.get('text') or '',
                               "pinned": bool(user_msg.get('pinned')),
                               "meta": dict(_pmeta, kind="turn")})
        _conv.append(cid, {"id": friday_msg.get('id'), "role": "friday",
                           "text": friday_msg.get('text') or '',
                           "pinned": bool(friday_msg.get('pinned')),
                           "meta": {**_pmeta, **(meta or {}), "kind": "turn",
                                    "library": bool(friday_msg.get('library')),
                                    "sources": friday_msg.get('sources') or [],
                                    # The reply's reasoning trace, so the
                                    # bubble keeps its Reasoning section
                                    # when the conversation is reopened.
                                    "trace_id": friday_msg.get('trace_id')}})
        _conv.prune(cid)
    except Exception as _e:
        print(f"  [conversations] could not persist turn to {cid}: {_e}")
    # Legacy mirror — see the note above.
    # Stamp the mirror row with its thread so /api/chat/history can be filtered
    # per conversation instead of returning every thread merged into one window.
    for _m in (user_msg, friday_msg):
        try:
            _m.setdefault('conversation_id', cid)
            if _unsaved:
                _m['off_record'] = True
        except Exception:
            pass
    _mirrored = None
    if _reuse:
        _mirrored = next((m for m in reversed(CHAT_HISTORY)
                          if m.get('id') == user_msg['id']), None)
    if _mirrored is not None:
        _mirrored['status'] = 'answered'
    else:
        CHAT_HISTORY.append(user_msg)
    CHAT_HISTORY.append(friday_msg)


_SEAT_NOTICES_SENT = set()


#: How the routing mode reads in Settings, so a notice names the control the
#: user actually sees rather than the settings key.
_ROUTING_MODE_LABELS = {
    "local_preferred": "Local preferred",
    "local_only": "Local only",
    "cloud_only": "Cloud only",
    "smart": "Local preferred",
}


def _seat_divergence_text(chosen_model, actual_model, *, routing_mode=None,
                          cc_override=False, overridden_local_model=None):
    """Plain English for "the model that answered is not the one you picked".

    Returns None when there is nothing to report: no pick, or the pick answered.

    One helper builds every seat notice, so every chat surface says the same
    thing and there is a single place for the REASON to be right. A wrong
    reason is its own defect: a cloud seat kept local by the routing mode,
    reported as "not installed on this machine", tells the user to install a
    cloud model -- impossible -- and hides the setting that actually caused it.
    """
    if cc_override:
        return (
            "Computer Control is on, and only a cloud model can drive it, so "
            "this turn ran on the cloud model instead of your local seat"
            + (" (%s)" % overridden_local_model if overridden_local_model else "")
            + ". Turn Computer Control off to be answered by the local model.")

    chosen = str(chosen_model or "").strip()
    actual = str(actual_model or "").strip()
    if not chosen or not actual or chosen == actual:
        return None

    # One classifier for "is this a cloud id", shared with local_seats, so the
    # router, the seat resolver and this notice cannot disagree about a string.
    try:
        from agent_friday.services.local_seats import _names_a_cloud_model
    except Exception:
        def _names_a_cloud_model(_m):
            return False

    chosen_is_cloud = _names_a_cloud_model(chosen)
    actual_is_cloud = _names_a_cloud_model(actual)

    # A cloud pick answered by a local model. Say WHY only when the cause is
    # known: a local-preferring mode explains it outright. Under any other mode
    # something else kept the turn here -- a missing provider key, a vault-forced
    # local turn, a per-chat binding -- and naming the mode would be a guess
    # dressed as a diagnosis, which is how "not installed" got here in the first
    # place.
    if chosen_is_cloud and not actual_is_cloud:
        mode = str(routing_mode or "").strip().lower()
        if mode in ("local_preferred", "local_only"):
            label = _ROUTING_MODE_LABELS.get(mode) or mode
            return (
                "You chose %s for the reasoning seat, but routing mode is '%s', "
                "so this turn stayed on this machine and was answered by %s. %s "
                "is a cloud model and cannot be installed here -- to be answered "
                "by it, set routing mode to Smart or Cloud only in Settings > "
                "Models." % (chosen, label, actual, chosen))
        return (
            "You chose %s for the reasoning seat, but this turn was answered on "
            "this machine by %s. %s is a cloud model, so nothing was missing "
            "from this machine -- something kept the turn local. Check routing "
            "mode and the provider key in Settings > Models."
            % (chosen, actual, chosen))

    # A local pick answered in the cloud because the mode is Cloud only: the
    # model is installed and the setting is the cause, so name the setting.
    if not chosen_is_cloud and actual_is_cloud and \
            str(routing_mode or "").strip().lower() == "cloud_only":
        return (
            "Your routing mode is Cloud only, so this turn went to %s, not %s, "
            "the model you chose. To be answered by %s on this machine, change "
            "the routing mode in Settings > Models." % (actual, chosen, chosen))

    # Two cloud models: not an absent local install, so offer no install advice.
    if chosen_is_cloud and actual_is_cloud:
        return (
            "You chose %s for the reasoning seat, but this turn was answered by "
            "%s instead." % (chosen, actual))

    return (
        "You chose %s for the reasoning seat, but it is not installed on this "
        "machine; this turn was answered by %s instead. Install %s or pick an "
        "installed model in the seat picker." % (chosen, actual, chosen))


def _record_answering(model, seat, gen, workspace, conversation_id, route_info,
                      conv_seat=None):
    """The model that answered this reply, for the Models card's one truth
    (services/answer_truth). No message text leaves this function."""
    try:
        from agent_friday.services import answer_truth as _at
        _why = ''
        if isinstance(conv_seat, dict) and str(conv_seat.get('model') or '').strip():
            # A model chosen for this chat outranks the routing mode: say so.
            _why = 'the model chosen for this chat (%s)' % str(conv_seat['model']).strip()
        elif isinstance(route_info, dict):
            _why = str(route_info.get('reason') or route_info.get('why') or '')
        _at.record(model, seat=seat,
                   provider=((gen or {}).get('provider') if isinstance(gen, dict) else None),
                   workspace=workspace, conversation_id=conversation_id, why=_why)
    except Exception as _ae:
        print(f"  [chat] answering-model record skipped: {_ae}")


def _explicit_local_pick(conv_seat, routed_model):
    """The local model the owner bound this conversation to, when this turn
    routed to it; otherwise None. A failure of that seat is reported, never
    answered by a cloud model the owner did not pick."""
    if not isinstance(conv_seat, dict):
        return None
    want = (conv_seat.get("model") or "").strip()
    if not want or want != str(routed_model or "").strip():
        return None
    try:
        from agent_friday.services.local_seats import _names_a_cloud_model
        if _names_a_cloud_model(want):
            return None
    except Exception:
        pass
    return want


#: The notice's one action: open Settings > Models (tab id `intelligence`).
SEAT_NOTICE_ACTION = {"label": "Open Settings > Models", "workspace": "settings",
                      "tab": "intelligence"}


def _announce_seat_notice(conversation_id, text):
    """Put a seat discrepancy where the user reads: a system line in the
    transcript and a notification, once per conversation and wording.
    Never raises; a notice that could break the turn is worse than none."""
    key = (conversation_id, text)
    if key in _SEAT_NOTICES_SENT:
        return
    _SEAT_NOTICES_SENT.add(key)
    try:
        import logging as _nlog
        _nlog.getLogger("friday.routing").warning("seat notice: %s", text)
    except Exception:
        pass
    try:
        sys_msg = {
            "id": str(uuid.uuid4()),
            "timestamp": datetime.now().isoformat(),
            "role": "system",
            "kind": "seat_notice",
            "text": "⚙ " + text,
            "action": SEAT_NOTICE_ACTION,
            "pinned": False,
        }
        if conversation_id:
            sys_msg["conversation_id"] = conversation_id
        CHAT_HISTORY.append(sys_msg)
        _save_chat_history(CHAT_HISTORY)
    except Exception:
        pass
    try:
        from agent_friday.notifications_engine import push
        # One tap to the setting that decides it: Settings > Models holds the
        # routing mode and the seat picker. Nothing changes until the owner does.
        push(title="Answered by a different model than you chose", body=text,
             priority="high", source="routing", kind="seat_notice",
             actions=[SEAT_NOTICE_ACTION],
             emitter="E31", dedupe_key="seat_notice:%s" % (conversation_id or "main"))
    except Exception:
        pass


#: How often a silent stream emits a keepalive comment.
#:
#: `q.get()` had no timeout, so a turn produced NO bytes between ": open" and the
#: model's first token. On a reasoning seat that gap can cover a long reasoning
#: phase plus a tool call, longer still on a thrashing GPU. Any proxy in between
#: -- including the local Caddy that serves agent.friday -- may drop a
#: connection that quiet, and the client then reports a connection error for a
#: turn that is still running.
#:
#: Shorter than a typical proxy read timeout (Caddy/nginx default to 60s) with
#: room to spare.
_STREAM_KEEPALIVE_S = 10.0


def _computer_control_cloud_override(cc_on, routed_local, vault_access):
    """Whether Computer Control moves a locally routed turn to the cloud.

    "" (no change), "override" (send the turn to the cloud tool-use loop) or
    "held" (the turn needs the cloud but the routing mode does not allow it,
    so it stays local and the escalation card can ask).
    """
    if not (cc_on and routed_local and not vault_access):
        return ""
    from agent_friday.services.cloud_mode_policy import cloud_allowed
    return "override" if cloud_allowed("computer control", explicit=True) else "held"


def _cloud_turn_decision(route_mode, mode, confirmed, vault_access):
    """What a per-turn `route_mode=cloud` request does, given the routing mode.

    Returns "" (no override asked), "vault" (the turn touches vault-tier
    material and stays local), "confirm" (Local only: ask first, send nothing)
    or "allow". Under Local only the override is honoured for one turn, and
    only when the request carries the owner's confirm.
    """
    if str(route_mode or "").strip().lower() != "cloud":
        return ""
    if vault_access:
        return "vault"
    try:
        from agent_friday.services.cloud_intent import route_unpicked as _unpicked
        if _unpicked():
            return "confirm"          # A16a: no route picked, no cloud turn, even confirmed
    except Exception:
        pass
    if str(mode or "").strip().lower() == "local_only" and not confirmed:
        return "confirm"
    return "allow"


def _vault_redact_needs_confirm(route_info, mode, confirmed):
    """A vault turn the router would send to the cloud (redacted) because no
    local model is available, in a local mode, without the owner's say-so."""
    if confirmed or not (route_info or {}).get('vault_access'):
        return False
    if (route_info or {}).get('refuse') or (route_info or {}).get('provider') != 'cloud':
        return False
    from agent_friday.services.cloud_mode_policy import is_local_mode
    return is_local_mode(mode)


def _privacy_hold_payload(message, holds):
    from agent_friday.services.sensitivity_classifier import (
        HOLD_NOTICE, HOLD_OPTIONS, layer3_state)
    return {"kind": "layer3_hold", "text": HOLD_NOTICE, "message": message,
            "held": len(holds), "layer3": layer3_state(),
            "options": [dict(o) for o in HOLD_OPTIONS]}


def _privacy_hold_turn(fn):
    """Never silently withhold: a turn whose cloud send was held says so.

    While Layer 3 of the privacy classifier is installed but still starting,
    text with no other privacy signal is held at the egress chokepoint
    (model_router._seal_or_block raises PrivacyCheckStarting) instead of
    being sent. Whatever the turn then did with that (the error reached the
    top, or a fallback answered locally), this wrapper sees the holds the
    turn recorded and adds `privacy_hold` to the reply: the notice and the
    two choices. `privacy_layer3_override` in the request is the user's
    "send anyway" for this one turn.
    """
    @wraps(fn)
    def _inner(*args, **kwargs):
        from agent_friday.services import sensitivity_classifier as _sc
        data = request.get_json(silent=True) or {}
        scope = _sc.layer3_hold_scope(override=bool(data.get("privacy_layer3_override")))
        with scope as holds:
            rv = fn(*args, **kwargs)
        if not holds:
            return rv
        resp, extra = (rv[0], rv[1:]) if isinstance(rv, tuple) else (rv, ())
        try:
            d = resp.get_json(silent=True)
        except Exception:
            d = None
        if not isinstance(d, dict):
            d = {}
        reply = str(d.get("response") or "")
        failed = (bool(extra) and isinstance(extra[0], int) and extra[0] >= 500) or \
            getattr(resp, "status_code", 200) >= 500
        if failed or _sc.HOLD_NOTICE in reply or reply.startswith("[Friday offline]"):
            # The held send was the turn's end: there is no reply to show, and
            # a hold is a choice waiting for the user, not a server error.
            d["response"] = ""
            d.pop("error", None)
            if _sc.HOLD_NOTICE in str(d.get("message") or ""):
                d.pop("message", None)
            extra = ()
        d["privacy_hold"] = _privacy_hold_payload(str(data.get("message") or ""), holds)
        _LOG.warning("chat turn held %d cloud send(s) while the privacy check starts",
                     len(holds))
        out = jsonify(d)
        return (out, *extra) if extra else out
    return _inner


#: Where a request's withheld key kinds are kept for the rest of the turn. On
#: the WSGI environ, not flask.g: /api/chat/stream runs chat() on another
#: thread under a copied request context, which shares the request (and its
#: environ) but not the app context that holds g.
_PASTED_KEYS_ENV = "friday.pasted_key_kinds"


def _stop_everything_gate(fn):
    """Stop everything (services/global_stop) for typed chat.

    "Stop everything" typed into chat stops everything at once, before any model
    or Laya rule sees the words, so it works while a model call is wedged. While
    everything is stopped no chat turn runs: the reply says so and names Resume.
    """
    @wraps(fn)
    def _inner(*args, **kwargs):
        from agent_friday.services import global_stop as _gs
        data = request.get_json(silent=True)
        message = data.get("message") if isinstance(data, dict) else None
        if _gs.is_stop_everything(message):
            st = _gs.stop(by="owner", source="typed")
            return jsonify({"status": "ok", "response": _gs.SPOKEN_STOPPED,
                            "everything_stopped": True, "stop": public_result(
                                {k: st.get(k) for k in ("since", "source", "halted", "receipt")},
                                "Couldn't stop everything")})
        if _gs.active():
            text = ("Everything is stopped, so I did not read or answer that. "
                    "Press Resume on the screen when you want me back.")
            return jsonify({"status": "everything_stopped", "code": "everything_stopped",
                            "response": text, "error": text, "everything_stopped": True}), 423
        return fn(*args, **kwargs)
    return _inner


def _outside_turn_scope(fn):
    """A turn that carries outside text from the owner's phone (``outside_context``) is held off the record while
    it runs (services/off_record.hold_turn): every store that asks off_record declines its write, nothing is
    learned, and the conversation rows stay in memory only (services/phone_outside_text)."""
    @wraps(fn)
    def _inner(*args, **kwargs):
        from agent_friday.services import off_record as _off
        if not _phone_outside_text.from_chat_body(request.get_json(silent=True)):
            return fn(*args, **kwargs)
        token = _off.hold_turn()
        try:
            return fn(*args, **kwargs)
        finally:
            _off.release_turn(token)
    return _inner


def _add_device_gate(fn):
    """"Friday, add a device" typed into chat opens the pairing window (services/add_device_command)."""
    @wraps(fn)
    def _inner(*args, **kwargs):
        from agent_friday.services import add_device_command as _ad
        data = request.get_json(silent=True)
        message = data.get("message") if isinstance(data, dict) else None
        reply = _ad.handle(message, request)
        if reply is not None:
            return jsonify({"status": "ok", "response": reply})
        return fn(*args, **kwargs)
    return _inner


def _guest_turn(sess_ctx) -> bool:
    """A codebase turn on a guest's key never moves to the owner's key (salon spec 4.7)."""
    try:
        from agent_friday.services import codebases as _cb
        return bool(_cb.guest_key_for_turn(sess_ctx))
    except Exception:
        return False


def _provider_offer_for(exc, provider, routed_local, sess_ctx=None):
    """The offer for a turn whose Anthropic call failed, or None. Only for a provider
    failure (not Friday's own bug), only when OpenRouter can serve, and never when the
    owner already chose OpenRouter for this turn. Announced like a ladder's withheld move."""
    try:
        from agent_friday.services import provider_fallback as _pf, one_key as _ok
        if routed_local or provider != 'cloud' or _pf.CHOSEN.get() or _guest_turn(sess_ctx):
            return None
        if not _pf.looks_like_provider_failure(exc) or not _ok.openrouter_ready():
            return None
        err = _pf.short_error(exc)
        _pf.announce("withheld", "anthropic", "openai", err)
        return _pf.ProviderSwitchWithheld("anthropic", "openai", err).offer()
    except Exception:
        return None


def _cloud_fallback_choice(fn):
    """A6: the owner's answer to a provider offer ("Use OpenRouter for this") rides the
    resend as `cloud_fallback_choice` and allows that one move for this turn only
    (services/provider_fallback.chosen). Anything but a known provider name is ignored."""
    @wraps(fn)
    def _inner(*args, **kwargs):
        from agent_friday.services import provider_fallback as _pf
        data = request.get_json(silent=True)
        choice = data.get("cloud_fallback_choice") if isinstance(data, dict) else None
        with _pf.chosen(choice if isinstance(choice, str) else None):
            return fn(*args, **kwargs)
    return _inner


def _withhold_pasted_keys(fn):
    """A key pasted into a chat message never enters the turn.

    Before anything reads the request, the message is cleaned in place
    (services/pasted_secrets.withhold) in the parsed JSON that every later
    `request.get_json` returns, so the model, the prompt, the trace and every
    store see the withheld marker. The reply then carries `key_withheld` (the
    kinds of key, never a value) and a `key_form` action that opens the secure
    field for the service the key belongs to.
    """
    @wraps(fn)
    def _inner(*args, **kwargs):
        from agent_friday.services import pasted_secrets as _ps
        data = request.get_json(silent=True)
        if isinstance(data, dict) and isinstance(data.get("message"), str):
            clean, kinds = _ps.withhold(data["message"])
            if kinds:
                data["message"] = clean
                request.environ.setdefault(_PASTED_KEYS_ENV, []).extend(kinds)
                # The count only: nothing derived from the withheld text reaches the log.
                _LOG.warning("chat: withheld %d pasted key(s) before the turn", len(kinds))
        rv = fn(*args, **kwargs)
        kinds = request.environ.get(_PASTED_KEYS_ENV)
        if not kinds:
            return rv
        resp, extra = (rv[0], rv[1:]) if isinstance(rv, tuple) else (rv, ())
        if getattr(resp, "mimetype", "") != "application/json":
            return rv          # the stream: its chat() call adds these itself
        d = resp.get_json(silent=True)
        if not isinstance(d, dict) or "key_withheld" in d:
            return rv
        d["key_withheld"] = {"kinds": [dict(k) for k in kinds], "note": _ps.note(kinds)}
        d["actions"] = list(d.get("actions") or []) + [_ps.key_form_action(kinds)]
        out = jsonify(d)
        return (out, *extra) if extra else out
    return _inner


def _note_owner_turn():
    try:
        from agent_friday.services import notification_policy as _pol
        _pol.note_owner_turn()
    except Exception:
        pass


def _traced_turn(fn):
    """Run a chat turn under its own reasoning trace.

    The trace collects every model round, reasoning segment and tool call the
    turn makes (and nests any subagent it spawns); it is archived when the
    turn returns. The reply gains `trace_id` and `reasoning_sources` (the
    honesty labels of what was captured) so the chat bubble can show a
    Reasoning section.

    `/api/chat/stream` pre-assigns the id through `_PRESET_TRACE_ID` so it can
    tell the client before the first token.
    """
    @wraps(fn)
    def _inner(*args, **kwargs):
        from agent_friday.services import crew_runtime as _crew_runtime
        _crew_origin = _crew_runtime.HOST_ORIGIN.get() or _crew_runtime.capture_host_origin()
        _note_owner_turn()
        from agent_friday.services import reasoning_trace as _rt
        data = request.get_json(silent=True) or {}
        msg = str(data.get("message") or "").strip()
        label = (msg.splitlines()[0][:120] if msg else "Chat turn")
        tid = _rt.start("chat", label, parent_id=None,
                        turn_id=(str(data.get("turn_id") or "").strip() or None),
                        trace_id=_PRESET_TRACE_ID.get())
        status = "failed"
        reply_text = None
        try:
            # The turn is Friday's own: every presence frame it sends says so
            # (services/presence.py). A helper it spawns runs as its own id.
            from agent_friday.services import presence as _presence
            _crew_token = _crew_runtime.HOST_ORIGIN.set(_crew_origin)
            try:
                with _rt.activate(tid), _presence.acting_as(_presence.FRIDAY):
                    rv = fn(*args, **kwargs)
            finally:
                _crew_runtime.HOST_ORIGIN.reset(_crew_token)
            # A turn that raised an approval card nobody has decided is waiting for the
            # owner, never complete (NS-17.7-2), whatever else it did.
            status = _turn_outcome(tid) if tid else "complete"
            if tid:
                rv, reply_text = _attach_trace(rv, tid)
                # chat() reports a crashed turn as a reply rather than raising.
                if str(reply_text or "").startswith("[Friday offline]"):
                    status = "failed"
            return rv
        finally:
            _note_owner_turn()
            if tid:
                _rt.finish(tid, status, reply=reply_text,
                           reason=(reply_text if status == "failed" and reply_text else None))
    return _inner


#: What a tool call that raised an approval card and stopped returns (services/agent).
_CARD_RAISED = "[APPROVAL CARD RAISED]"


def _turn_outcome(tid) -> str:
    """'waiting_approval' when a tool call in this turn raised an approval card (the
    action has not run; it waits for the owner), else 'complete'."""
    from agent_friday.services import reasoning_trace as _rt
    try:
        live = _rt.live_trace(tid) or {}
        for ev in live.get("events") or []:
            if ev.get("type") == "tool_result" and str(ev.get("summary") or "").lstrip().startswith(_CARD_RAISED):
                return "waiting_approval"
    except Exception:  # noqa: BLE001 - an unreadable trace says nothing about a card
        pass
    return "complete"


def _attach_trace(rv, tid):
    """Add trace_id + reasoning_sources to a JSON turn response, and `outcome`:
    'waiting_approval' when the turn raised a card that waits for the owner."""
    from agent_friday.services import reasoning_trace as _rt
    try:
        body, code = (rv[0], rv[1]) if isinstance(rv, tuple) else (rv, None)
        payload = body.get_json(silent=True) if hasattr(body, "get_json") else None
        if not isinstance(payload, dict):
            return rv, None
        live = _rt.live_trace(tid) or {}
        payload["trace_id"] = tid
        payload["reasoning_sources"] = [_rt.LABELS.get(s, s) for s in live.get("sources") or []]
        payload["outcome"] = _turn_outcome(tid)
        reply = payload.get("response")
        if reply is None and isinstance(payload.get("friday_msg"), dict):
            reply = payload["friday_msg"].get("text")
        out = jsonify(payload)
        return ((out, code) if code is not None else out), reply
    except Exception:
        return rv, None


_PRESET_TRACE_ID = _contextvars.ContextVar("friday_preset_trace_id", default=None)
_PILOT_OFF_RECORD = _contextvars.ContextVar("friday_pilot_off_record", default=False)


def _start_pilot(message, settings):
    # A streaming worker can start after the owner changes the toggle. An
    # off-record request remains excluded for its whole lifetime.
    if _PILOT_OFF_RECORD.get():
        return None
    try:
        from agent_friday.services import laya_pilot
        return laya_pilot.start(message, settings)
    except Exception:
        return None


@chat_bp.route('/api/chat/stream', methods=['POST'])
@_withhold_pasted_keys
def chat_stream():
    """The same turn as /api/chat, delivered as it is written.

    Text chat has never streamed in this app, for ANY provider: /api/chat
    returns one finished JSON body and no client code could read a stream.
    The transport can already stream (model_router assembles SSE frames), so
    the missing half was carrying those tokens up to the browser.

    Not by restructuring chat(). That function is ~1200 lines of persistence,
    receipts, egress and workspace context with a dozen exit points, and it is
    the one function a chat turn cannot afford to have broken. It runs here
    UNCHANGED, on a worker thread carrying THIS request's context (so session,
    auth and body are the same ones), while the transport publishes token
    deltas into model_router.DELTA_SINK.

    Additive in both directions: /api/chat is untouched, and the final `done`
    event carries chat()'s own payload verbatim, so the client renders exactly
    what the blocking endpoint would have returned. A client that cannot
    stream, or a provider whose transport does not, still gets a correct turn
    -- just all at once, as before.
    """
    import queue as _queue
    from flask import copy_current_request_context
    from agent_friday.services import model_router as _mr
    from agent_friday.services import crew_runtime as _crew_runtime
    _crew_origin = _crew_runtime.capture_host_origin()

    SEP = chr(10) + chr(10)
    q = _queue.Queue()
    box = {}
    # The SAME id `chat()` will register with core.turn_begin, which is the one
    # /api/chat/turn/<id>/liveness knows about. A freshly minted id here would be
    # unpollable -- the client would ask about a turn nothing had heard of, and
    # recovery would look exactly like failure.
    _turn_id = (str((request.get_json(silent=True) or {}).get('turn_id') or '')
                .strip() or uuid.uuid4().hex[:12])

    # The owner's message is stored before the turn starts, and the `started`
    # frame says so: a client that saw it knows the server has the message.
    _accept_data = request.get_json(silent=True) or {}
    _accept_hold = (_off_record_mod.hold_turn() if _phone_outside_text.from_chat_body(_accept_data) else None)
    try:
        _accepted = _accept_user_message(_accept_data)
    except Exception:
        _accepted = None
    finally:
        if _accept_hold is not None:
            _off_record_mod.release_turn(_accept_hold)

    _tid = "tr_" + uuid.uuid4().hex[:16]
    q.put(("trace", _tid))
    try:
        _pilot_off_record = bool(_load_settings().get("off_record"))
    except Exception:
        _pilot_off_record = True

    # The turn runs on its own thread; it carries this request's correlation id with it, so
    # its log lines and decision receipts name the request (services/correlation).
    from agent_friday.services import correlation as _correlation
    _corr_id = _correlation.current()

    @copy_current_request_context
    def _run_turn():
        _corr_cm = _correlation.bind(_corr_id)
        _corr_cm.__enter__()
        _PRESET_TRACE_ID.set(_tid)
        _pilot_privacy_token = _PILOT_OFF_RECORD.set(_pilot_off_record)
        token = _mr.DELTA_SINK.set(lambda piece: q.put(("delta", piece)))
        tool_token = None
        try:
            tool_token = _mr.TOOL_SINK.set(lambda ev: q.put(("tool", ev)))
        except Exception:
            tool_token = None
        # Where each model round starts and where it calls a tool (model_router.ROUND_SINK),
        # so the phone relay can stream a round's answer and never a tool round's narration.
        round_token = _mr.ROUND_SINK.set(lambda ev: q.put(("round", ev)))
        _crew_token = _crew_runtime.HOST_ORIGIN.set(_crew_origin)
        try:
            rv = chat()
            body = rv[0] if isinstance(rv, tuple) else rv
            box["payload"] = (body.get_json(silent=True)
                              if hasattr(body, "get_json") else None)
        except Exception as e:                     # never strand the client
            traceback.print_exc()
            box["error"] = error_text(e, "The chat turn failed")
            # A cube knocks out of line on the lattice (§13).
            try:
                from agent_friday.services import presence as _presence
                _presence.emit("error", "once", turn=_tid, agent=_presence.FRIDAY)
            except Exception:
                pass
        finally:
            _settle_accepted_turn()
            _crew_runtime.HOST_ORIGIN.reset(_crew_token)
            _PILOT_OFF_RECORD.reset(_pilot_privacy_token)
            try:
                _mr.DELTA_SINK.reset(token)
            except Exception:
                pass
            if tool_token is not None:
                try:
                    _mr.TOOL_SINK.reset(tool_token)
                except Exception:
                    pass
            try:
                _mr.ROUND_SINK.reset(round_token)
            except Exception:
                pass
            try:
                _corr_cm.__exit__(None, None, None)
            except Exception:
                pass
            q.put(("done", None))

    threading.Thread(target=_run_turn, daemon=True).start()

    def _events():
        # Open the stream immediately so a proxy that buffers until the first
        # byte cannot hold the whole turn back.
        yield ": open" + SEP
        # Say the turn is UNDERWAY before any token exists.
        #
        # The client used to treat "no delta yet" as "nothing happened" and, on a
        # dropped connection, re-POST the whole turn to /api/chat -- running and
        # billing it twice. A turn id it can poll instead is the difference
        # between recovering and repeating.
        yield "data: " + json.dumps({"started": True, "turn_id": _turn_id,
                                     "accepted": bool(_accepted),
                                     "message_id": (_accepted or {}).get("id")}) + SEP
        while True:
            try:
                kind, val = q.get(timeout=_STREAM_KEEPALIVE_S)
            except _queue.Empty:
                # THE BUG THIS FIXES. `q.get()` had no timeout, so between the
                # ": open" byte and the model's first token the stream was
                # completely silent -- through a long reasoning phase and a tool
                # call on a thrashing GPU, that is minutes. A silent connection
                # is one a proxy is entitled to drop, and the client then showed
                # "connection error" for a turn that was still running.
                #
                # A comment frame, so no client parses it as an event.
                yield ": ping" + SEP
                continue
            if kind == "trace":
                # Before any token: the id the client subscribes to so the
                # reasoning spools into the bubble while the turn runs.
                yield "data: " + json.dumps({"trace_id": val}) + SEP
                continue
            if kind == "delta":
                yield "data: " + json.dumps({"delta": val}) + SEP
                continue
            if kind == "tool":
                # Live tool progress: what Friday is doing, while it does it.
                yield "data: " + json.dumps({"tool": val}) + SEP
                continue
            if kind == "round":
                # Round boundaries (the desktop page ignores this frame; the phone relay reads it).
                yield "data: " + json.dumps({"round": val}) + SEP
                continue
            if "error" in box:
                yield "data: " + json.dumps({"error": box["error"]}) + SEP
            else:
                yield "data: " + json.dumps(
                    {"done": True, "payload": box.get("payload")}) + SEP
            break

    return Response(stream_with_context(_events()),
                    mimetype="text/event-stream",
                    headers={"Cache-Control": "no-cache",
                             "X-Accel-Buffering": "no"})


def _ag_tools_for_turn(workspace, conversation_id):
    """A turn's tool catalogue: the always-on tools, the workspace's own, and
    the hub's when the chat is in the hub (services/agent.tools_for_workspace)."""
    from agent_friday.services.agent import tools_for_workspace as _tfw
    return _tfw(workspace, conversation_id=conversation_id)


#: The heading _build_memory_context_block puts over recalled conversations
#: (the live-state block it may also return is Friday's own state, not recall).
_RECALL_MARKER = "== RELEVANT PAST CONVERSATIONS"
_RECALL_WHY = "this turn's prompt carried recalled past conversations"


def _note_recall_turn(session_id, conversation_id, why=_RECALL_WHY):
    try:
        from agent_friday.governance import outside_content as _oc
        key = f"conversation:{conversation_id}" if conversation_id else session_id
        _oc.note_turn({"taint_key": key, "session_id": session_id,
                       "conversation_id": conversation_id}, why)
    except Exception:
        pass


#: Why a turn whose prompt carried remembered past outcomes counts as a recall
#: turn (no pre-approved send in it; governance/outside_content).
_OUTCOME_RECALL_WHY = "this turn's prompt carried remembered past outcomes"


def _outcome_block_for(provider_name, message, slicer, *, scrub=True):
    """(block, recalled) for the past outcomes this message is about
    (services/outcome_memory): the item lines inside the data envelope, PII
    scrubbed for a guarded cloud turn when `scrub` (as the ON SCREEN block is;
    /api/chat scrubs its whole tail itself and passes False), then gated like
    the other memory blocks, so it is a row in the turn's context manifest and
    is sliced for a cloud seat. `recalled` is True when any record was found."""
    from agent_friday.services import outcome_memory as _om
    block = _om.context_block(message)
    if not block:
        return "", False
    if scrub and provider_name != 'local':
        from agent_friday.services.egress_gate import is_unrestricted_cloud
        if not is_unrestricted_cloud():
            block, _sub = _scrub_pii(block)
    return slicer.gate_block("memory", block, name="past_outcomes",
                             marker=_om.RECALL_HEADER), True


def _turn_learning_off():
    """This turn's off-record state for everything that LEARNS from it
    (services/off_record.excludes_learning, NS-15.8-2), read once at the
    start of the turn. Cannot tell: off the record, nothing is learned.
    /api/chat/stream runs chat() on a worker thread and takes its snapshot
    at request time (_PILOT_OFF_RECORD): an off-record request stays off the
    record even if the toggle changes before the worker reads settings."""
    if _PILOT_OFF_RECORD.get():
        return True
    try:
        from agent_friday.services import off_record as _off
        return bool(_off.excludes_learning(_load_settings() or {}))
    except Exception:
        return True


def _end_grant_turn(sess_ctx, session_id, conversation_id):
    """The turn is over, however it ended (an instant reply returns before
    the turn's context exists): a skill read in it stops counting as in use
    for its send pre-approval, and what counted as outside content for this
    turn only is forgotten (governance/send_grants, outside_content)."""
    try:
        from agent_friday.governance import send_grants as _sg_end
        _sg_end.end_turn(sess_ctx or {})
        if session_id or conversation_id:
            _sg_end.end_turn({"session_id": session_id, "conversation_id": conversation_id,
                              "taint_key": (f"conversation:{conversation_id}"
                                            if conversation_id else session_id)})
    except Exception:
        pass


@chat_bp.route('/api/chat', methods=['POST'])
@_outside_turn_scope
@_stop_everything_gate
@_add_device_gate
@_cloud_fallback_choice
@_withhold_pasted_keys
@_traced_turn
@_privacy_hold_turn
@_cloud_intent.per_turn
def chat():
    """Text chat — powered by Anthropic Claude.

    Vision (screenshot description) still routes through Gemini Flash, since vision
    is a designer/perception task. Reasoning stays on Claude.
    """
    _pilot = None
    _pilot_error = None
    _pilot_outcome = "ok"
    _sess_ctx = {}
    try:
        # Fresh receipt book for this turn. Everything _execute_tool actually
        # runs gets recorded against it, so the reply can be checked against
        # what happened rather than taken on trust.
        from agent_friday.services import tool_receipts as _receipts
        _receipts.begin_turn()
        data = request.get_json(silent=True) or {}
        # Resolve the addressed conversation FIRST: the context build below reads
        # from it, and everything downstream persists into it.
        _conversation_id = _conv_id_from(data)
        # This request's cloud calls belong to it: a held private detail gets at most one card per
        # conversation (services/cloud_release.py; kept on the request, so it ends with it).
        _cloud_release_conversation(_conversation_id)
        # Turn liveness (core.turn_begin). The client sends a turn_id and can
        # then ask "is my turn still working?" instead of assuming from a
        # stopwatch that it is not. Registered on THIS thread, which is the
        # thread the agent loop runs on, so every process_update inside it
        # pets this record with no plumbing. Released in the finally below —
        # if it were not, a turn whose thread died would read as alive
        # forever, which is the same lie in the other direction.
        _turn_id = (str(data.get('turn_id') or '').strip() or
                    f"turn-{uuid.uuid4().hex[:12]}")
        core.turn_begin(_turn_id, _conversation_id)
        message = data.get('message', '')
        workspace = data.get('workspace', '')
        # Off-record is read ONCE, here, and this snapshot decides every
        # learning step of the turn (the user model, the household capture,
        # epistemic scoring, skill capture, recall indexing): a toggle mid-turn
        # cannot let half a turn be learned (NS-15.8-2).
        _outside = _phone_outside_text.from_chat_body(data)     # outside text for this turn only, or []
        _turn_off_record = _turn_learning_off()                     # true for a held turn too (services/off_record)
        # v5: feed the LOCAL user model from each user turn (best-effort — never
        # blocks or fails the chat turn). Personalizes future system prompts.
        # Off the record it learns nothing (NS-15.8-2; user_model checks too).
        try:
            from agent_friday.services import user_model as _um
            _um.observe_message(message, role='user', workspace=workspace,
                                off_record=_turn_off_record)
        except Exception:
            pass
        # An empty message with no image is unanswerable — refuse it cleanly
        # here instead of crashing downstream (the orb-label slice indexed
        # splitlines()[0] on '' and every such request died as
        # "[Friday offline] list index out of range"). An empty message WITH
        # an image stays valid: Camera Mode sends bare frames.
        if not (message or '').strip() and not (data.get('image') or data.get('screenshot')):
            if not request.get_data(cache=True, as_text=False):
                _LOG.warning("chat: request body empty or unparseable "
                             "(content-type=%s)", request.content_type)
            return jsonify({
                "response": "I didn't receive a message — the request body "
                            "was empty or couldn't be read.",
                "error": "empty_message",
                "sources": [], "tool_trace": [], "actions": [],
            }), 400
        # The owner's words are stored now, before anything below can fail.
        _accepted_id = (_accept_user_message(data) or {}).get("id")
        include_vision = data.get('includeVision', False)
        voice_mode = bool(data.get('voice_mode', False))
        # Source Production Mode — when true, Friday cites every factual claim
        # inline. Falls back to the persisted settings toggle so the preference
        # survives across turns even if the client omits the flag.
        # Off the record and the private-memory generation at the turn's very start,
        # for the shadow decision heads: a reading of this turn is written only if
        # the turn began on the record and the generation has not moved since.
        try:
            from agent_friday.services import citation_heads as _cite_head_start
            _cite_start = _cite_head_start.turn_start()
        except Exception:
            _cite_start = (True, None)
        settings_early = _load_settings()
        _pilot = _start_pilot(message, settings_early)
        cite_sources = bool(data.get('cite_sources',
                                     settings_early.get('cite_sources', False)))
        session_id = _current_session_id()
        # Turns answered without a model round (spec 9.5f). A whole "yes" to a
        # question that is waiting runs the stored action by the same claim path
        # used further down, before the turn is prepared. With the opt-in on,
        # "open the X" is resolved and run through the governed tool path. A
        # conditional "yes, but ..." and everything else is the ordinary turn.
        _instant_ctx = _opened = None
        try:
            from agent_friday.services import reflex_chat as _reflex_chat
            _reflex_auth = bool(session.get("authenticated")) or not bool(FRIDAY_PASSWORD)
            _instant_ctx = _reflex_chat.approval_turn(
                message, data, session_id=session_id, conversation_id=_conversation_id,
                turn_id=_turn_id, settings=settings_early, authenticated=_reflex_auth)
            if _instant_ctx is None:
                _opened = _reflex_chat.open_turn(
                    message, data, session_id=session_id, conversation_id=_conversation_id,
                    turn_id=_turn_id, settings=settings_early, authenticated=_reflex_auth)
        except Exception as _reflex_err:
            _LOG.debug("reflex path skipped: %s", _reflex_err)
        if _instant_ctx is not None:
            _instant = _confirmed_action_response(message, _instant_ctx)
            if _instant is not None:
                return _instant
        if _opened is not None:
            return _instant_response(message, _opened, _conversation_id)
        vision_description = None

        # ── B2: seat-change visibility. ANY change to the seat-relevant
        # settings (UI save, CLI raw write, direct settings.json edit) is
        # detected here on the very next turn — persisted as a system line
        # and returned so the client renders it before this turn. ──
        try:
            from agent_friday.services.seat_transparency import observe_seats
            _seat_events = observe_seats(settings_early)
        except Exception as _ste:
            print(f"  [SEAT-TRANSPARENCY] skipped: {_ste}")
            _seat_events = []

        # ── UI Navigation: "open studio" / "switch to news" → drive the frontend ──
        # Returns a structured `actions` payload the client executes (via
        # window.fridayOpenWorkspace). Runs BEFORE the OS open-intent check so a
        # curated workspace name wins over a same-named home folder (e.g. "open
        # home" → Home workspace, not the home directory). Anything that ISN'T a
        # known workspace — "open downloads", "open the projects folder",
        # "open notepad" — resolves to None here and falls through to the OS path
        # below. Provider-independent: works on a local-only (Ollama, no key, no
        # tool loop) install too, so normal chat is never hijacked.
        try:
            _nav = _maybe_handle_navigate_intent(message)
        except Exception as _nie:
            print(f"  [NAV-INTENT] skipped: {_nie}")
            _nav = None
        if _nav is not None:
            _nav_reply, _nav_ws = _nav
            # An instant command: one fast snap twist (§13).
            try:
                from agent_friday.services import presence as _presence
                _presence.emit("reflex", "once")
            except Exception:
                pass
            _u = {'id': str(uuid.uuid4()), 'timestamp': datetime.now().isoformat(),
                  'role': 'user', 'text': message, 'pinned': False, 'workspace': workspace}
            _f = {'id': str(uuid.uuid4()), 'timestamp': datetime.now().isoformat(),
                  'role': 'friday', 'text': _nav_reply, 'pinned': False, 'sources': []}
            _persist_turn(_conv_id_from(data), _u, _f)
            try:
                _save_chat_history(CHAT_HISTORY)
            except Exception:
                pass
            return jsonify({
                "response": _nav_reply, "user_msg": _u, "friday_msg": _f, "sources": [],
                "tool_trace": [{"name": "navigate", "input": {"workspace": _nav_ws},
                                "result": _nav_reply}],
                "actions": [{"type": "navigate", "workspace": _nav_ws}],
                "served_by": _served_by_no_model("navigate"),
                "seat_events": _seat_events,
            })

        # ── Computer Control: deterministic open-file/folder/app intent ──
        # Runs BEFORE the model so it works on every provider — including a
        # local-only (Ollama) install with no API key and no tool-use loop.
        # Only fires when the target resolves to something real (see
        # _maybe_handle_open_intent), so normal chat is never hijacked. Low-risk:
        # it reveals/opens a path or launches a known app, never writing/deleting.
        try:
            _open_reply = _maybe_handle_open_intent(message)
        except Exception as _oie:
            print(f"  [OPEN-INTENT] skipped: {_oie}")
            _open_reply = None
        if _open_reply is not None:
            try:
                from agent_friday.services import presence as _presence
                _presence.emit("reflex", "once")
            except Exception:
                pass
            _u = {'id': str(uuid.uuid4()), 'timestamp': datetime.now().isoformat(),
                  'role': 'user', 'text': message, 'pinned': False, 'workspace': workspace}
            _f = {'id': str(uuid.uuid4()), 'timestamp': datetime.now().isoformat(),
                  'role': 'friday', 'text': _open_reply, 'pinned': False, 'sources': []}
            _persist_turn(_conv_id_from(data), _u, _f)
            try:
                _save_chat_history(CHAT_HISTORY)
            except Exception:
                pass
            return jsonify(public_result({
                "response": _open_reply, "user_msg": _u, "friday_msg": _f,
                "sources": [], "tool_trace": [{"tool": "open_path", "result": _open_reply}],
                "served_by": _served_by_no_model("open_path"),
                "seat_events": _seat_events,
            }, "Couldn't open that"))

        # ── Vision capture. THE ROUTING MODE IS CHECKED BEFORE THE SEND. ──
        #
        # Accept either `screenshot` (legacy) or `image` (Camera Mode frames).
        #
        # This block used to run unconditionally, at this line, while
        # `model_routing` was not read until ~120 lines below. So a user on
        # **Local only** — help text: "Never leaves the machine. If a local
        # model cannot answer, I say so rather than using the cloud" — had a
        # screenshot of their DESKTOP sent to Google on every image. Not a
        # picture they chose: whatever was on screen, including the vault, a
        # terminal, or someone else's message. A control that promises the
        # opposite of what it does is worse than an undocumented egress,
        # because the user made a decision on the strength of it.
        #
        # The old comment reasoned: image bytes cannot be text-classified by
        # the egress gate, "so there is nothing to gate here". True premise,
        # false conclusion. The BYTES are unclassifiable; the DECISION TO SEND
        # THEM is entirely gateable, and that is what was missing.
        #
        # Three things now hold:
        #   1. local_only never reaches Gemini. It describes the image on the
        #      resident seat or says plainly that it could not.
        #   2. Every send — local or cloud — is recorded in the egress ledger
        #      via record_binary_egress, so an image appears in the same file
        #      that already logs a four-word prompt to the same provider.
        #   3. A cloud send is disclosed IN THE TURN, not only in a document.
        #      Same rule as the tool-disclosure line: rare, and where the user is
        #      looking.
        screenshot_b64 = data.get('image') or data.get('screenshot') or None
        _vision_events = []
        if screenshot_b64 and (include_vision or data.get('image') is not None):
            from agent_friday.services.cloud_mode_policy import normalize_mode as _norm_mode
            _routing_mode = _norm_mode((settings_early.get('model_routing') or {})
                                       .get('mode'))
            _mime = 'image/jpeg' if data.get('image') else 'image/png'
            _is_screen = data.get('screenshot') is not None
            _what = 'a screenshot of your desktop' if _is_screen else 'the camera frame'
            try:
                _img_len = len(base64.b64decode(screenshot_b64))
            except Exception:
                _img_len = 0
            _prefer_local = _routing_mode in ('local_only', 'local_preferred')

            def _record(provider, action, reason):
                try:
                    from agent_friday.services.egress_gate import record_binary_egress
                    record_binary_egress(provider, 'vision_image',
                                         action=action, reason=reason,
                                         byte_len=_img_len)
                except Exception as _ee:
                    print(f"  [VISION] egress record failed: {_ee}")

            # 1 ── local first when the mode asks for local.
            if _prefer_local:
                try:
                    from agent_friday.services import local_vision as _lv
                    _res = _lv.describe(screenshot_b64, mime=_mime,
                                        settings=settings_early)
                except Exception as _lve:
                    _res = {"ok": False, "text": None,
                            "reason": exception_text(_lve, "local vision raised %s")}
                if _res.get("ok"):
                    vision_description = _res["text"]
                    _record('local:' + str(_res.get('model')), 'allow',
                            'described on-device; nothing left the machine')
                elif _routing_mode == 'local_only':
                    # What the owner is shown; the model and the egress
                    # ledger keep the local seat's own words.
                    _shown_why = public_result(_res.get("reason"), "The local seat failed")
                    # The promise is kept by REFUSING, and by saying so. This
                    # is the "I say so rather than using the cloud" half of the
                    # mode's own help text, which had no implementation.
                    vision_description = (
                        "[I could not look at that image without leaving the "
                        "machine, and you have chosen Local only, so I did "
                        "not send it. Reason: %s]" % _res.get("reason"))
                    _record('gemini', 'block',
                            'local_only: image withheld from the cloud (%s)'
                            % _res.get("reason"))
                    _vision_events.append({
                        "kind": "vision_withheld",
                        "text": "🔒 I did not describe that image. Local only "
                                "is on and the local seat could not do it — %s."
                                % _shown_why,
                        "ts": _time.time(),
                    })
                    screenshot_b64 = None      # nothing may send it later

            # 2 ── cloud, only when the mode permits it, and never silently.
            if screenshot_b64 and vision_description is None and not _gemini_connected():
                vision_description = _NO_VISION_KEY
                screenshot_b64 = None      # nothing to send it to
            if screenshot_b64 and vision_description is None:
                try:
                    _cloud_intent.require("google-gemini", "vision (chat image)", "gemini-2.5-flash")
                    from google import genai
                    from google.genai import types
                    gclient = genai.Client(api_key=core.GEMINI_API_KEY)  # pragma: allowlist secret
                    from agent_friday.services.image_egress import ledger_words, strip_metadata
                    img_bytes, _img_meta = strip_metadata(base64.b64decode(screenshot_b64))
                    _img_len = len(img_bytes)
                    vision_resp = gclient.models.generate_content(
                        model='gemini-2.5-flash',
                        contents=[
                            _gate_vision_prompt(VISION_SCREEN_PROMPT),
                            types.Part.from_bytes(data=img_bytes, mime_type=_mime),
                        ],
                    )
                    vision_description = vision_resp.text
                    _record('gemini', 'allow',
                            'routing mode %s permits cloud vision; %s'
                            % (_routing_mode, ledger_words(_img_meta)))
                    _vision_events.append({
                        "kind": "vision_cloud",
                        "text": "👁 %s went to Google (Gemini) to be described. "
                                "Switch to Local only in Settings → "
                                "Models to keep images on this machine."
                                % _what.capitalize(),
                        "ts": _time.time(),
                    })
                except Exception as ve:
                    vision_description = f"[Vision unavailable: {ve}]"
                    _record('gemini', 'error', f'cloud vision failed: {ve}')

        settings = _load_settings()
        personality = _load_agent_personality()

        # ── Demo mode ── no provider configured → return a labelled canned reply so
        # a new user can explore the UI without an error. (The deterministic nav /
        # open-intent handlers above still run first — they need no provider.)
        try:
            from agent_friday.services.demo_mode import is_demo, demo_response
            if is_demo(settings):
                _dr = demo_response('chat', message)
                _u = {'id': str(uuid.uuid4()), 'timestamp': datetime.now().isoformat(),
                      'role': 'user', 'text': message, 'pinned': False, 'workspace': workspace}
                _f = {'id': str(uuid.uuid4()), 'timestamp': datetime.now().isoformat(),
                      'role': 'friday', 'text': _dr, 'pinned': False, 'sources': []}
                _persist_turn(_conv_id_from(data), _u, _f)
                try:
                    _save_chat_history(CHAT_HISTORY)
                except Exception:
                    pass
                return jsonify({"response": _dr, "user_msg": _u, "friday_msg": _f,
                                "sources": [], "demo_mode": True, "tool_trace": [],
                                "served_by": _served_by_no_model("demo"),
                                "seat_events": _seat_events})
        except Exception as _de:
            print(f"  [DEMO] skipped: {_de}")

        # Build conversation history as Anthropic-format messages.
        # Pull up to 40 turns, then run trajectory compression if the total
        # char count is above the soft limit — older turns get summarised.
        # THIS conversation's history. Reading the global list here is what
        # let two open chats contaminate each other's context.
        raw_history = _conv_context(_conversation_id, exclude_id=_accepted_id)
        messages = _compress_trajectory(raw_history)
        # LIVE STATE IS NEVER ANSWERABLE FROM MEMORY. The transcript above is
        # memory too -- including this assistant's own earlier answers -- so a
        # live-state question carries its live reading here, adjacent to the
        # turn being answered, where nothing sits between them. No-op for
        # every other kind of question. See services/live_state.py.
        try:
            from agent_friday.services import live_state as _live_state
            _final_user = _live_state.annotate_user_turn(message)
        except Exception:
            _final_user = message
        messages.append({"role": "user", "content": _final_user})

        # ── Semantic context pruning (RAG over our own history) ──
        # When the conversation is long, keep the turns most relevant to the
        # current prompt instead of letting the oldest ones fall off. Only the
        # messages SENT to the API are pruned — CHAT_HISTORY (the session
        # archive) is untouched, so future turns can still retrieve everything.
        _prune_cfg = settings.get('context_pruning') or {}
        if _prune_cfg.get('enabled', True):
            try:
                pruner = _get_context_pruner(_prune_cfg)
                if pruner.should_prune(messages):
                    _orig_count = len(messages)
                    messages = pruner.prune(messages, message)
                    _pruned_count = len(messages)
                    _topk = _prune_cfg.get('top_k', 10)
                    print(f"Context pruned: {_orig_count} turns → "
                          f"{_pruned_count} turns ({_topk} semantic matches)")
                    # No orb for pruning: a two-second "Context Pruning" label drawn beside "Compressing Context"
                    # and "Reasoning (step N)" overlapped them on the stage. The work stays; the noise does not.
            except Exception as _pe:
                # Pruning is best-effort — never block a chat on it.
                print(f"  [PRUNE] skipped: {_pe}")

        # ── Headroom compression (compress the CONTENT of the kept turns) ──
        # The pruner just chose WHICH turns survive; Headroom now squeezes the
        # JSON tool outputs and code INSIDE them before they hit the API (never the conversation text itself).
        # Runs before PII scrubbing so the [PII:...] tags it inserts stay intact.
        # Best-effort: any failure falls back to the uncompressed messages.
        _compress_cfg = settings.get('context_compression') or {}
        if _compress_cfg.get('enabled', True):
            try:
                compressor = _get_context_compressor(_compress_cfg)
                if compressor.should_compress(messages):
                    _selected_model = settings.get('orchestrator_model') or ANTHROPIC_MODEL_DEFAULT
                    from agent_friday.services.completion_receipts import (
                        compress_keeping_receipts)
                    messages = compress_keeping_receipts(
                        lambda _m: compressor.compress(_m, model=_selected_model),
                        messages)
            except Exception as _ce:
                # Compression is best-effort — never block a chat on it.
                print(f"  [HEADROOM] skipped: {_ce}")

        # ── Laya 2 tier 1, in shadow: the turn's shape before the brain. ──
        # Scores the message against the synthetic prototypes within a
        # 50 ms budget and logs the verdict (never the text) to
        # runtime/laya2/reflex_shadow.jsonl. The verdict rides in the session
        # context as ADVICE for the local seat's reasoning effort
        # (services/reasoning_policy); nothing on the governance path reads it
        # and no route is taken on it. A missing or slow encoder yields a
        # degraded verdict, which changes nothing downstream.
        _turn_shape = None
        try:
            from agent_friday.services import reflex_turn as _reflex
            _turn_shape = _reflex.shadow(message, _conversation_id)
        except Exception:
            _turn_shape = None
        # The same verdict, recorded as this turn's TurnPlan (shadow only:
        # nothing reads it for the prompt, the tools or the route). Off the
        # record the turn gets no id and no plan.
        try:
            from agent_friday.services import turn_plan as _tplan
            _tplan.begin_turn(_turn_id)
            if _turn_shape is not None and _tplan.current_turn_id():
                _tplan.shadow_plan(_turn_shape, _turn_id)
        except Exception:
            pass

        # ── Model Routing: decide local vs cloud BEFORE building the prompt. ──
        # The routing decision drives the whole privacy posture downstream:
        #   • route.is_local       → True for Ollama (on-device)
        #   • route.vault_allowed  → raw vault content may be sent (local only)
        #   • route.scrub_pii      → PII scrubber must run (cloud only)
        # We ALWAYS consult the router now — even in cloud_only mode — so a
        # vault-touching request is force-routed local (or refused) and vault
        # data never reaches the cloud.
        # Badge truth: attribution is collected per-turn from
        # the dispatch layer itself — reset before any primitive runs.
        try:
            from agent_friday.services import attribution as _attr
            _attr.reset()
        except Exception:
            _attr = None
        _routing_cfg = settings.get('model_routing') or {}
        _orb_label = ((message or '').strip().splitlines() or ['Chat'])[0][:24] or 'Chat'
        try:
            from agent_friday.routing.model_router import get_router
            _router = get_router(_routing_cfg)
            # The conversation's own binding, if it has one. A null seat
            # means "follow the global default", resolved per turn.
            # `effective_seat`, not `.seat`: a chat with no binding of its own
            # inherits its project's default, and reading the raw field here
            # would drop that on the floor at the one point it matters.
            _conv_seat = None
            try:
                from agent_friday.services import conversations as _convs
                _conv_seat = _convs.effective_seat(_conversation_id)
            except Exception:
                pass
            # A codebase chat's own routing record (salon spec §4.7): the heavy
            # seat takes big edits, and everything when no local model is
            # resident. None means "follow the default", which is the brain.
            try:
                from agent_friday.services import codebases as _cbs_seat
                _cb_seat = _cbs_seat.seat_for_conversation(_conversation_id, message)
                if _cb_seat:
                    _conv_seat = _cb_seat
            except Exception:
                pass
            # A conversation bound to a model that is GONE.
            #
            # A binding to a missing model 404s and falls through to the cloud.
            # §3.8: a stated choice to rebind, never a silent substitution.
            # Answering from the cloud when the user asked for a local model
            # is a silent substitution.
            #
            # "Gone" is asked of every place Friday can serve from, not just
            # the catalogue. The catalogue omitted `gemma4:e2b` while that seat
            # was live on 127.0.0.1:8092, so a chat bound to one of Friday's OWN
            # models was told it was no longer installed — refusing to answer
            # from a model that was running two ports away. A wrong "it's
            # gone" is as damaging as a silent substitution: both end with the
            # user not getting the model they chose.
            if isinstance(_conv_seat, dict) and (_conv_seat.get('model') or ''):
                _want = _conv_seat['model']
                _known = False
                try:
                    from agent_friday.services.model_catalog import build_catalog
                    from agent_friday.services import local_seats
                    # Catalogue membership is not presence, for a LOCAL id.
                    #
                    # build_catalog() lists what Friday KNOWS OF, which includes
                    # local models that were never pulled, e.g. gemma4:12b on
                    # a machine whose model store is empty. Asking it first
                    # would set _known True for an absent model, so this guard
                    # would never fire and the turn would fall through to the
                    # cloud — the silent
                    # substitution §3.8 forbids, defeated by the one check
                    # written to prevent it.
                    #
                    # So for a local id, ask the machine: the daemon's own
                    # inventory, then a live seat endpoint, which is what keeps
                    # the gemma4:e2b case above working when the catalogue has
                    # forgotten a model that is answering two ports away. A
                    # cloud id keeps the catalogue as its authority, because it
                    # is not "installed" anywhere and absence from a local
                    # inventory says nothing about it.
                    from agent_friday.services.local_only_guard import (
                        is_cloud_model_tag as _is_cloud_tag_chat)
                    if _is_cloud_tag_chat(_want):
                        # Relayed to ollama.com: not an on-device model, and
                        # absent from the local inventory by design.
                        _known = True
                    elif local_seats._is_local_name(_want):
                        _known = any(n == _want
                                     for n, _ in local_seats.installed())
                        if not _known:
                            from agent_friday.services.local_call import seat_endpoint
                            _known = bool(seat_endpoint(_want))
                    else:
                        _known = any(m.get('id') == _want
                                     for m in (build_catalog().get('models') or []))
                except Exception:
                    _known = True          # cannot check → do not block the turn
                if not _known:
                    _gone = (
                        f"This chat is bound to **{_want}**, and that model is no "
                        f"longer installed.\n\n"
                        f"I have not answered from a different model, because you "
                        f"asked for that one. Pick another for this chat with the "
                        f"model button in the chat header, or say "
                        f"\"switch to <model>\" and I will rebind it."
                    )
                    user_msg = {
                        'id': str(uuid.uuid4()), 'timestamp': datetime.now().isoformat(),
                        'role': 'user', 'text': message, 'pinned': False, 'sources': [],
                    }
                    friday_msg = {
                        'id': str(uuid.uuid4()), 'timestamp': datetime.now().isoformat(),
                        'role': 'friday', 'text': _gone, 'pinned': False, 'sources': [],
                    }
                    _persist_turn(_conversation_id, user_msg, friday_msg,
                                  meta={'kind': 'seat_missing', 'model': _want})
                    return jsonify({
                        "response": _gone, "user_msg": user_msg,
                        "friday_msg": friday_msg, "sources": [], "tool_trace": [],
                        "seat_missing": {"model": _want,
                                         "conversation_id": _conversation_id},
                        "served_by": _served_by_no_model("seat_missing"),
                        "seat_events": _seat_events,
                    })

            # The owner bound this conversation to a cloud model: that choice is
            # the recorded intent for this turn's cloud call. local_only never
            # reads the binding, and an unconfirmed intent does not open it.
            try:
                _cs_model = ((_conv_seat.get('model') or '').strip()
                             if isinstance(_conv_seat, dict) else '')
                _cs_prov = ((_conv_seat.get('provider') or '').strip().lower()
                            if isinstance(_conv_seat, dict) else '')
                if _cs_model and not _router._is_local_choice(_cs_model, _cs_prov):
                    _cloud_intent.set_intent('user_explicit', source='chat_seat')
            except Exception:
                pass
            # The owner's confirmed per-turn cloud choice (the offer's button) is
            # the recorded intent for the router too: a vault turn with no local
            # model then gets its redacted cloud route instead of the offer.
            if (str((data or {}).get('route_mode') or '').strip().lower() == 'cloud'
                    and (data or {}).get('confirm_local_only')):
                _cloud_intent.set_intent('user_explicit', source='confirmed_offer',
                                         confirmed=True)
            _route_info = _router.route(messages, task_context={
                "has_tools": True,
                "workspace": workspace,
                "conversation_id": _conversation_id,
                "conversation_seat": _conv_seat,
                "cloud_model": settings.get('orchestrator_model') or ANTHROPIC_MODEL_DEFAULT,
            })
            if _route_info.get('implied_intent') and not _cloud_intent.current():
                _cloud_intent.set_intent(_route_info['implied_intent'], source='task_override')
        except Exception as _re:
            _fmode = str((_routing_cfg or {}).get('mode') or '').lower()
            if _cloud_intent.is_local_mode(_fmode) and not _cloud_intent.opens_cloud(_fmode):
                # A router that cannot answer is not an intent to use the cloud.
                print(f"  [ROUTER] routing failed, staying local: {_re}")
                _route_info = {
                    "provider": "local", "model": None, "is_local": True,
                    "vault_allowed": True, "scrub_pii": False, "vault_access": False,
                    "refuse": True, "local_unavailable": True,
                    "warning": ("I couldn't work out which model should answer that, so "
                                "I didn't send it to a cloud model. You choose what "
                                "happens next."),
                }
            else:
                print(f"  [ROUTER] routing failed, defaulting to cloud: {_re}")
                _route_info = {
                    "provider": "cloud",
                    "model": settings.get('orchestrator_model') or ANTHROPIC_MODEL_DEFAULT,
                    "is_local": False, "vault_allowed": False, "scrub_pii": True,
                    "vault_access": False, "refuse": False, "warning": None,
                }

        # ── Per-turn escape hatch for "Friday is about to go quiet" ──
        #
        # Friday now warns before a local pause (services/pause_forecast.py)
        # and offers the cloud instead. That offer has to be honourable for one
        # turn without changing any setting — otherwise the warning is a
        # notification rather than a choice.
        #
        # It CANNOT override a vault-forced local route. `_route_vault` exists
        # precisely so TIER_2/3 material never leaves the machine, and a UI
        # button must not be able to talk it round. The forecast already omits
        # the cloud option for vault work; this refuses it again here, because
        # a rule enforced only in the interface is not enforced.
        _route_mode = str((data or {}).get('route_mode') or '').strip().lower()
        _rm_mode = str((_routing_cfg or {}).get('mode') or '').lower()
        _rm_confirmed = bool((data or {}).get('confirm_local_only'))
        _cloud_turn = _cloud_turn_decision(
            _route_mode, _rm_mode, _rm_confirmed, _route_info.get('vault_access'))
        if _cloud_turn == 'confirm':
            # Local only honours an explicit cloud request for ONE turn, after a
            # confirm that names the mode. Nothing has been sent. The offer's
            # button resends with `confirm_local_only`: one mechanism for every
            # per-turn cloud confirm.
            _route_info = dict(
                _route_info, provider='local', is_local=True, refuse=True,
                local_unavailable=True, offer_confirm_local_only=True,
                warning=_local_offer.build(mode='local_only',
                                           kind='local_only_confirm')['text'])
        elif _cloud_turn == 'allow':
            if _cloud_intent.is_local_mode(_rm_mode):
                _cloud_intent.set_intent('user_explicit', source='route_mode',
                                         confirmed=_rm_confirmed)
            _route_info = dict(
                _route_info, provider='cloud', is_local=False,
                vault_allowed=False, vault_access=False, scrub_pii=True,
                refuse=False, warning=None, local_unavailable=False,
                offer_cloud_switch=False,
                model=settings.get('orchestrator_model') or ANTHROPIC_MODEL_DEFAULT,
                route_override='user chose the cloud to avoid a local pause')
        elif _cloud_turn == 'vault':
            print("  [ROUTER] refusing route_mode=cloud: this turn touches "
                  "vault-tier material and stays local")

        _provider = _route_info.get('provider', 'cloud')
        _routed_local = bool(_route_info.get('is_local'))
        _vault_access = bool(_route_info.get('vault_access'))

        def _vault_orb(label):
            """Show the green 🔒 vault orb (monitoring) for ~3s."""
            _vpid = f"vault-{uuid.uuid4().hex[:8]}"
            try:
                process_register(_vpid, name="Vault Access", label=label,
                                 category="monitoring", icon="🔒", color=0x00ff80)
                threading.Timer(3.0, process_remove, args=(_vpid,)).start()
            except Exception:
                pass

        # ── Refuse: the router declined to make any model call at all. ──
        # Two distinct reasons share this one flag: a vault request that
        # cannot be served locally (deny/warn) — never send vault data to
        # the cloud, return the warning instead — and, separately,
        # local_only mode with no local seat available. Only the first is
        # actually vault-related; `vault_blocked` stays scoped to that so
        # callers checking it aren't misled by an unrelated local_only
        # refusal. The local_only case additionally carries
        # `offer_cloud_switch` — maintainer ruling: "the system should fail
        # to function and produce an error, then it should ask the user if
        # it can go into cloud only mode" — a real, present
        # choice for the frontend to render as an action, not just prose
        # the user has to act on by finding Settings themselves. This is a
        # standing transparency principle now, not a rule scoped to this
        # one case: the user always knows what is happening to their data
        # and which model is serving them.
        if _route_info.get('refuse'):
            _pilot_outcome = "refused"
            _warn = _route_info.get('warning') or (
                "This request needs vault access which requires a local model. "
                "Please install Ollama or switch to local routing mode."
            )
            _offer_cloud_switch = bool(_route_info.get('offer_cloud_switch'))
            if _cloud_intent.route_unpicked():
                # A16a: the prompt is "choose where Friday thinks", not a
                # one-button switch to the cloud.
                _offer_cloud_switch = False
            _refuse_offer = None
            if _route_info.get('local_unavailable'):
                _refuse_offer = _local_offer.build(
                    model=str(_route_info.get('model') or ''),
                    mode=str((_routing_cfg or {}).get('mode') or ''),
                    kind=('local_only_confirm' if _route_info.get('offer_confirm_local_only')
                          else 'no_local_model'))
            _vault_orb("Vault Access — Blocked" if _vault_access
                      else "Local-Only Mode — No Local Seat")
            user_msg = {
                'id': str(uuid.uuid4()), 'timestamp': datetime.now().isoformat(),
                'role': 'user', 'text': message, 'pinned': False, 'workspace': workspace,
            }
            friday_msg = {
                'id': str(uuid.uuid4()), 'timestamp': datetime.now().isoformat(),
                'role': 'friday', 'text': _warn, 'pinned': False, 'sources': [],
                'offer_cloud_switch': _offer_cloud_switch,
            }
            _persist_turn(_conv_id_from(data), user_msg, friday_msg)
            _save_chat_history(CHAT_HISTORY)
            return jsonify({
                "response": _warn, "user_msg": user_msg, "friday_msg": friday_msg,
                "sources": [], "tool_trace": [], "vault_blocked": _vault_access,
                "offer_cloud_switch": _offer_cloud_switch,
                "local_fallback": _refuse_offer,
                "served_by": _served_by_no_model("vault_refused"),
                # The seat change that caused this refusal is exactly the one
                # the user most needs to see; it rides every turn response.
                "seat_events": _seat_events,
            })

        # A vault turn with no local model would go to the cloud redacted
        # (`vault_cloud_fallback: redact`). In a local mode that needs the
        # owner's say-so, and the router's warning is shown rather than lost.
        if _vault_redact_needs_confirm(
                _route_info, (settings.get('model_routing') or {}).get('mode'),
                bool((data or {}).get('confirm_local_only'))):
            _pilot_outcome = "refused"
            _vmode = str((settings.get('model_routing') or {}).get('mode') or '')
            _voffer = _local_offer.build(mode=_vmode, kind='no_local_model')
            _voffer['vault_redacted'] = True
            return _offer_turn_response(
                message,
                ((_route_info.get('warning') or '').strip() + " Nothing was sent. "
                 "A redacted version (vault material replaced by a placeholder, "
                 "personal details scrubbed) can go for this turn only, if you say so.").strip(),
                _voffer, conversation_id=_conv_id_from(data), seat_events=_seat_events)

        if _vault_access and _routed_local:
            _vault_orb("Vault Access — Local Only")

        # ── Computer Control needs the cloud tool-use loop. ──
        # The local (Ollama) path is single-shot text: no tools, no vision-in, no
        # agentic loop — so a local model literally cannot see the screen or drive
        # the mouse. When the user has Computer Control enabled, force this turn to
        # the cloud model (which has the tool loop), UNLESS the turn touches the
        # vault — vault data must never leave the device, so privacy wins there.
        #
        # The routing mode has the last word: local_only never overrides (the turn
        # stays on the local seat and `needs_cloud_escalation` marks it for the
        # escalation card, RM-2). local_preferred honours the owner's switch as a
        # recorded `user_explicit` intent.
        _cc_verdict = _computer_control_cloud_override(
            _CC_PERMISSION.is_set(), _routed_local, _vault_access)
        if _cc_verdict == 'held':
            _route_info['needs_cloud_escalation'] = 'computer_control'
            _announce_seat_notice(
                _conversation_id,
                "Computer Control is on, but your routing mode keeps this turn "
                "on the local model, which cannot see or drive the screen. "
                "Nothing was sent to the cloud.")
        if _cc_verdict == 'override':
            if _cloud_intent.is_local_mode(str((_routing_cfg or {}).get('mode') or '')):
                _cloud_intent.set_intent('user_explicit', source='computer_control')
            print("  [ROUTER] Computer Control enabled — routing to cloud for the tool-use loop")
            import logging as _rlog
            _rlog.getLogger("friday.routing").warning(
                "Computer Control is on: routed-local turn (%s) sent to the cloud "
                "for the tool-use loop", _route_info.get('model'))
            _routed_local = False
            _provider = 'cloud'
            _route_info['override'] = 'computer_control'
            _route_info['overridden_local_model'] = _route_info.get('model')
            _route_info['model'] = settings.get('orchestrator_model') or ANTHROPIC_MODEL_DEFAULT

        # The route record for this turn, after the per-turn overrides above (the
        # router's own record predates them). services/route_record.
        try:
            from agent_friday.services import route_record as _route_rec
            if _attr is not None:
                _route_info['record'] = _route_rec.build(
                    _route_info, messages=messages, routing_cfg=_routing_cfg, source="chat")
                _attr.note_route(_route_info['record'])
        except Exception:
            pass

        # ── SAY WHEN THE SEAT THAT ANSWERS IS NOT THE SEAT THAT WAS CHOSEN ──
        #
        # Failure shape: the picker holds a model that is not installed; the
        # router substitutes another local seat at INFO; an override (e.g.
        # Computer Control) then sends every turn to a cloud model with a
        # print() to a stdout nobody reads. The user asks for the local model
        # and is told "Done" each time. Both facts reach the user in the
        # turn itself: a system line in the transcript, a notification, and
        # `seat_notice` on the response.
        _seat_notice = None
        try:
            _chosen_m, _chosen_p = _router._chosen_seat(
                {"conversation_seat": _conv_seat})
        except Exception:
            _chosen_m, _chosen_p = None, None
        # The old condition required `_routed_local`, which silently excluded
        # the reverse case (a local pick answered from the cloud). Divergence
        # is divergence; the helper decides what to SAY about it.
        _seat_notice = _seat_divergence_text(
            _chosen_m, _route_info.get('model'),
            routing_mode=(_routing_cfg or {}).get('mode'),
            cc_override=(_route_info.get('override') == 'computer_control'),
            overridden_local_model=_route_info.get('overridden_local_model'))
        if _seat_notice:
            _announce_seat_notice(_conversation_id, _seat_notice)

        # ── Build the (vault-gated) system prompt + scrub PII for the provider. ──
        # Cloud: vault TIER_2/TIER_3 content is gated out and PII is scrubbed.
        # Local: raw vault content flows and the PII scrubber is SKIPPED entirely
        # (the data never leaves the device). Returns the per-request lookup used
        # to rehydrate PII tags out of the cloud model's reply.
        # ── Persistent memory recall + citation instructions ──
        # Provider-independent text appended to the system prompt. Memory recall
        # gives Friday cross-session continuity (RAG over past conversations);
        # the citation block (only in cite_sources mode) tells Friday to
        # attribute every factual claim. Both are PII-scrubbed for cloud below.
        _mem_part = _build_memory_context_block(message, session_id, turn_key=_turn_id)
        # Continuity from the most recent end-of-day session summary + tone
        # adaptation from the accumulated emotional arc. Both are content-free /
        # already-summarised, provider-independent, and PII-scrubbed for cloud
        # below like the rest of _extra_system.
        _cont_part = _build_session_continuity_block()
        _tone_part = _build_emotional_tone_block()
        _extra_system = _mem_part + _cont_part + _tone_part
        # The ask-first action policy is added by `seal_system_prompt` in
        # `_prep_for`, once and last. The gate in _execute_tool still enforces
        # it if the model forgets.
        if cite_sources:
            _extra_system += CITATION_INSTRUCTIONS

        # The newest user turn carries this turn's context (see _prep_for);
        # the original text is kept so each provider's prep starts from it.
        _last_user_msg = (messages[-1] if messages and messages[-1].get('role') == 'user'
                          and isinstance(messages[-1].get('content'), str) else None)
        _last_user_text = _last_user_msg.get('content') if _last_user_msg is not None else None

        def _tplan_turn_id():
            try:
                from agent_friday.services import turn_plan as _tp
                return _tp.current_turn_id()
            except Exception:
                return None

        # What the household capture did with this message (set once the turn's
        # context exists, below); its note rides in this turn's tail.
        _household_note = {"text": ""}
        # Set when a preparation of this turn's prompt carried past outcomes
        # (services/outcome_memory): a recall turn, read below.
        _outcome_recall = {"hit": False}

        def _prep_for(provider, model=None):
            """The system prompt for `provider`, in two parts.

            HEAD is the same bytes on every turn of this conversation: the
            settings prefix (personality, cLaws), the persona and generated
            tool text, the workspace, the user model and heuristics, the
            voice rules, and the sealed action policy last. TAIL is what this
            message chose: the clock, wiki matches, memories, skills, the
            screen, session continuity, the pinned situation.

            The TAIL rides at the top of the newest user turn and the system
            message is HEAD alone, with the policy sealed last. On the local
            seat llama-server then reuses its cache for the system prompt and
            the whole history and reads only the new turn (measured: 43 s a
            turn re-reading a ~21k-token prompt, 0.43 s when the prefix
            repeated); on the cloud the cached prefix and the earlier turns'
            thinking stay valid. Only a turn with no plain-text user message
            keeps the tail in the system prompt.

            `model` is the model this prompt is being prepared for; it
            defaults to the route's current model. A seat that is an Ollama
            cloud model (`glm-4.6:cloud`) is relayed off this PC, so its
            prompt is built as CLOUD and the vault gate and PII scrub apply.
            """
            _prep_model = str((model if model is not None else _route_info.get('model')) or '')
            from agent_friday.services.local_only_guard import is_cloud_model_tag as _icmt
            if _icmt(_prep_model):
                provider = 'cloud'
            # Start from the user's own text: a previous local prep may have
            # wrapped it, and the cloud scrub below must see (and keep) the
            # scrubbed form, so the restore happens first and only here.
            if _last_user_msg is not None:
                _last_user_msg['content'] = _last_user_text
            vc = _get_vault_control() if _vault_local_only() else None
            # The slice-need head's reading of this turn (shadow); it trims the
            # tail only when the owner chose to send cloud models just what a
            # turn needs, and never on a local leg (services/slice_head).
            from agent_friday.services import slice_head as _slice_head
            _slicer = _slice_head.for_turn(
                message, conversation_id=_conversation_id, provider=provider,
                turn_id=_tplan_turn_id(), settings=settings)
            sp, src = _build_context_prompt(
                message, workspace, vision_description,
                provider=provider, vault_control=vc,
                vault_fallback=_vault_cloud_fallback(),
                model=_prep_model,
                slicer=_slicer,
                **({"pilot": _pilot} if _pilot is not None else {}),
            )
            from agent_friday.services.prompt_cache import VOLATILE_MARKER as _VM
            _cut = (sp or '').find(_VM)
            head, tail = ((sp or '')[:_cut], (sp or '')[_cut:]) if _cut > 0 else ((sp or ''), '')
            head = _settings_system_prefix(settings, personality) + honest_limits_block() + head
            # v5 personalization: fold in the LOCAL user model + learned heuristics
            # (the same blocks _get_friday_system_prompt injects). /api/chat builds
            # its prompt via _build_context_prompt directly, so without this the
            # flagship interactive path FED observe_message() but never USED what
            # it learned. Best-effort, TIER_1 text, and still scrubbed/gated below
            # before any cloud send. Guarded so it can never break a chat turn.
            # Frozen for this conversation (services/prompt_freeze): every
            # turn nudges the style traits and workspace counters, and a
            # memory saved mid-conversation lands on disk now and reaches the
            # prompt next conversation, so the head stays the same bytes.
            try:
                from agent_friday.services.model_router import memory_head_blocks
                head = head + memory_head_blocks(
                    workspace, _conversation_id, provider=provider, vault_control=vc,
                    vault_fallback=_vault_cloud_fallback(), model=_prep_model)
            except Exception:
                pass
            # What this chat's panel holds rides in the tail, with what this
            # message chose: it changes as the work does (a step, a hand edit,
            # an approval), and the head stays the same bytes from turn to turn.
            # It is appended to `tail`, never to `sp`: `sp` was split above.
            # The panel's artifacts in this conversation, and any hand edit the
            # model has not yet seen (services/artifacts.context_block).
            try:
                from agent_friday.services import artifacts as _art
                tail = tail + _art.context_block(_conversation_id)
            except Exception:
                pass
            # The codebase this chat's panel is bound to, if any (services/codebases).
            try:
                from agent_friday.services import codebases as _cbs
                tail = tail + _cbs.context_block(_conversation_id)
            except Exception:
                pass
            # The project this chat is filed in: its standing instructions, files
            # and codebases (services/projects). A chat outside one gets nothing.
            try:
                from agent_friday.services import projects as _projs
                tail = tail + _projs.context_block(_conversation_id)
            except Exception:
                pass
            # A plan awaiting approval, or approved and under way (services/plans).
            try:
                from agent_friday.services import plans as _plans
                tail = tail + _plans.context_block(_conversation_id)
            except Exception:
                pass
            # An explicit "note this in my wiki" that no turn has carried out
            # yet (services/unfinished_requests).
            try:
                from agent_friday.services import unfinished_requests as _unfinished
                tail = tail + _unfinished.context_block(
                    _conversation_id, exclude_id=_accepted_id)
            except Exception:
                pass
            # Past outcomes this message is about (services/outcome_memory):
            # ids, summary, "as of" and stale, never as the current state;
            # wrapped as data and gated as memory. The PII scrub of the whole
            # tail below covers it for a guarded cloud turn.
            try:
                _oc_block, _oc_recalled = _outcome_block_for(
                    provider, message, _slicer, scrub=False)
                if _oc_recalled:
                    _outcome_recall["hit"] = True
                tail = tail + _oc_block
            except Exception:
                pass
            if _household_note["text"]:
                tail = tail + "\n\n" + _household_note["text"] + "\n"
            # Long-term memory that could not be read this turn (services/recall_health): the
            # turn says so, and nothing is presented as remembered from it (NS-32.5-1). In the
            # tail, after the memory blocks were built, so it covers this turn's own reads.
            try:
                from agent_friday.services import recall_health as _recall_health
                tail = tail + _recall_health.context_note()
            except Exception:
                pass
            if voice_mode:
                # Constant while voice mode is on, so it belongs to the head;
                # at its end, not its start, so it never moves the prefix.
                # The length rule is the one every voice path shares, and the
                # text-chat length hint gives way to it.
                from agent_friday.services.voice_persona import (
                    VOICE_LENGTH_RULE, strip_text_chat_hints)
                head = strip_text_chat_hints(head, keep_tone=True) + (
                    "\n\n=== VOICE MODE ACTIVE ===\n"
                    "The user is speaking to you via microphone. Your reply will be read aloud.\n"
                    + VOICE_LENGTH_RULE +
                    "Never use markdown — no asterisks, headers, bullet points, or code blocks. "
                    "Use natural speech patterns and contractions. Ask a follow-up when the "
                    "conversation is open-ended.\n"
                    "=========================\n"
                )
            _extra = (_slicer.gate_block(
                          "memory", _mem_part, name="relevant_past_conversations",
                          marker="== RELEVANT PAST CONVERSATIONS")
                      + _slicer.gate_block("continuity", _cont_part, name="continuity")
                      + _slicer.gate_block("tone", _tone_part, name="tone")
                      + (CITATION_INSTRUCTIONS if cite_sources else ""))
            if _extra:
                tail = tail + "\n" + _extra
            # A situation the model pinned with check_situation(pin=true):
            # read now, from memory, on every turn of this conversation.
            try:
                from agent_friday.services.situation import pinned_block
                tail = tail + pinned_block(_conversation_id)
                from agent_friday.services.screen_stage import chat_tail
                tail = tail + _slicer.gate_block(
                    "screen", chat_tail(_conversation_id), name="on_screen")
            except Exception:
                pass
            # Context the user approved (or declined) since the last turn, for
            # a slice the model asked for with request_context.
            if not _slice_head.is_local(provider):
                tail = tail + _slice_head.render_released(
                    _conversation_id, _tplan_turn_id())
            if _outside:
                # Text from an app on the owner's phone: wrapped as data, in the turn's context beside the
                # owner's words and never in them (services/phone_outside_text).
                tail = tail + chr(10) + chr(10) + _phone_outside_text.block(_outside)
            lookup = {}
            # Scrub guarded cloud turns. Scrubbing every message
            # (not just the new one) means a cached LOCAL reply retrieved by the
            # pruner is scrubbed at retrieval time before it can reach the cloud.
            from agent_friday.services.egress_gate import is_unrestricted_cloud
            if provider != 'local' and not is_unrestricted_cloud():
                if head:
                    head, sub = _scrub_pii(head)
                    lookup.update(sub)
                if tail:
                    tail, sub = _scrub_pii(tail)
                    lookup.update(sub)
                _library_cite.elide_for_cloud(messages, settings)
                _scrub_messages_pii(messages, lookup)
                if lookup:
                    tail += "\n\n" + PRIVACY_PLACEHOLDERS_NOTE
            # This route assembles its own prompt rather than going through
            # `_get_friday_system_prompt`, so the policy and the override
            # strip are applied here, last.
            # SENSITIVE (the sealed /api/chat prompt). The per-turn context
            # (clock, memories, wiki matches, continuity, pinned situation)
            # rides in the newest user turn on every seat, never in the system
            # prompt: a system prompt that changes every turn re-bills the
            # whole replayed history and, on models that check replayed
            # thinking, invalidates it. Moving retrieved text out of system
            # authority also keeps it from being read as an instruction.
            if _last_user_msg is not None and tail.strip():
                _ctx = turn_context_block(tail)
                if provider == 'local':
                    _last_user_msg['content'] = _ctx + _last_user_text
                else:
                    # Its own text block, so the egress gate judges the
                    # context and the user's words separately: a withheld
                    # context paragraph never takes the message with it. The
                    # message is the scrubbed copy for a guarded cloud turn.
                    _cur = _last_user_msg.get('content')
                    _blocks = (list(_cur) if isinstance(_cur, list)
                               else [{"type": "text", "text": _cur or ""}])
                    _last_user_msg['content'] = [{"type": "text", "text": _ctx}] + _blocks
                return seal_system_prompt(head, "/api/chat prompt"), src, lookup
            return seal_system_prompt(head + tail, "/api/chat prompt"), src, lookup

        system_prompt, sources, pii_lookup = _prep_for(_provider)

        _sess_ctx = {
            "_laya_pilot": _pilot,
            "authenticated": bool(session.get("authenticated")) or not bool(FRIDAY_PASSWORD),
            # A person's chat turn, waiting on the answer (services/kg_fastpath reads it).
            "interactive_chat": True,
            "provider": _provider,
            # The routed model, read by the governance receipt's `chosen_by`.
            "model": str(_route_info.get('model') or ''),
            # Laya 2's tier-1 verdict for this turn (or None): read only by
            # the local payload's reasoning-effort choice.
            "turn_shape": _turn_shape,
            # Which conversation this turn belongs to. An approval card raised
            # here carries it, so services/approval_executor can report the
            # outcome back into this chat when the owner approves the card
            # later -- possibly from the System workspace with no turn running.
            "conversation_id": _conv_id_from(data) or "",
            # The turn's off-record snapshot, for the household capture in
            # prepare_confirmation_ctx (NS-15.8-2).
            "off_record_turn": _turn_off_record,
        }
        # Every metered call in a codebase chat is that codebase's spend, under
        # whose key it runs (salon spec §4.7): the meter reads both from here.
        try:
            from agent_friday.services import codebases as _sess_ctx_cb
            _cb_rec = _sess_ctx_cb.for_conversation(_conversation_id)
            if _cb_rec:
                _sess_ctx['codebase'] = _cb_rec['id']
                _sess_ctx['key_profile'] = _cb_rec.get('key_profile') or 'mine'
        except Exception:
            pass
        # A turn the owner sent from a paired phone or tablet names that device, for what the turn makes.
        _sess_ctx.update(_device_from_environ(request.environ))
        # Wire this turn into the ask-first action flow: stamps the session id so
        # the confirmation gate is live, and grants a pending action when this
        # message is the user's "yes" to a question Friday asked last turn.
        if _outside:
            # Not the owner's command, even from the owner's own device: its tool calls need a card, no
            # pre-approved send applies, and an argument taken from the text is flagged (services/taint).
            _sess_ctx["untrusted_turn"] = True
            _sess_ctx["outside_in_prompt"] = _phone_outside_text.WHY
        _sess_ctx = prepare_confirmation_ctx(session_id, message, _sess_ctx)
        if _outside:
            _sess_ctx["untrusted_turn"] = True              # kept whatever prepare_confirmation_ctx did to the dict
            _sess_ctx["outside_in_prompt"] = _phone_outside_text.WHY
            from agent_friday.services import taint as _taint_mod
            _taint_mod.note_carried(_taint_mod.ledger_key(_sess_ctx), "phone_outside_text",
                                    _phone_outside_text.plain(_outside), outside=True)
        if _RECALL_MARKER in (_mem_part or ""):
            # Recalled past conversations are text Friday did not write in
            # this turn and cannot vouch for: no pre-approved send this turn
            # (governance/outside_content).
            _sess_ctx["outside_in_prompt"] = _RECALL_WHY
        elif _outcome_recall["hit"]:
            # Remembered past outcomes carry the owner's names for the work,
            # read back from a store: the same rule as recalled conversations.
            _sess_ctx["outside_in_prompt"] = _OUTCOME_RECALL_WHY
        _confirmed_response = _confirmed_action_response(message, _sess_ctx)
        if _confirmed_response is not None:
            return _confirmed_response
        # The owner stated household basics: say what happened to them in this
        # turn's context, so the reply neither claims nor repeats the save.
        _hh_note = str((_sess_ctx.get("household_capture") or {}).get("note") or "")
        if _hh_note:
            _household_note["text"] = _hh_note
            try:
                system_prompt, sources, pii_lookup = _prep_for(_provider)
            except Exception:
                pass

        # ── Safety net: local-first, no Anthropic key. ──
        # The router classifies every tool-enabled chat as TOOL_USE → cloud (and
        # in the default cloud_only mode everything is cloud). With no
        # ANTHROPIC_API_KEY that sends the turn to _call_claude_agent, which raises
        # "ANTHROPIC_API_KEY is not set" — the outer handler turns that into
        # "[Friday offline]", so the chat silently dies and every holographic orb /
        # scene-state cue that rides on a live turn never fires. When Ollama is
        # healthy, run the turn locally instead of crashing.
        #
        # CLOUD ONLY MEANS CLOUD ONLY.
        #
        # This branch used to justify itself with "only triggers when the
        # alternative is a guaranteed failure, so it can't regress a working
        # setup". That premise is true on the machine it was written on and
        # false on a new one. The author always has a key and only ever loses
        # it for a moment. Someone who has just installed Friday has never had
        # one — so the net is not a net, it is the route: every turn, forever,
        # with no setting able to switch it off, because this test never read
        # `mode`.
        #
        # The failure this prevents, on a fresh install with no cloud key: the
        # user sets the routing mode to cloud only and is still answered
        # on-device, with the router having already decided correctly one
        # line above — both lines, same turn, in order:
        #
        #   [ROUTER] chose cloud/claude-sonnet-5 | Routing mode is cloud_only
        #   [ROUTER] No Anthropic key; Ollama healthy — routing chat to local
        #            model gemma3:4b
        #
        # The mirror image is handled below ("LOCAL ONLY MEANS LOCAL ONLY"):
        # a local seat that fails refuses the cloud rather than quietly
        # crossing the line, and says so. This is the other direction, and it
        # is the one a new user meets first.
        #
        # Refusing costs the user an answer they did not want: a turn they
        # asked to keep off this machine, answered on it. Saying why — and
        # where the key goes — is worth more than a reply from a model they
        # declined.
        #
        # ONE KEY IS ENOUGH. The router already serves a cloud decision
        # through OpenRouter when that is the only key (services/one_key.py);
        # the overrides above (the per-turn cloud choice, Computer Control)
        # write a cloud decision after it, so they get the same substitution
        # here before anything concludes there is no key.
        if (not _routed_local) and _provider == 'cloud' and get_anthropic_client() is None:
            from agent_friday.services import one_key as _one_key
            _route_info = _one_key.substitute_route(_route_info)
            if _route_info.get('provider') == 'openai':
                _provider = 'openai'
                system_prompt, sources, pii_lookup = _prep_for('openai')
        # A6: the owner pressed "Use OpenRouter for this" on a provider offer. This
        # one turn goes there, named in the route; nothing else changes.
        from agent_friday.services import provider_fallback as _pf_turn
        if ((not _routed_local) and _provider == 'cloud' and _pf_turn.CHOSEN.get() == 'openai'
                and not _guest_turn(_sess_ctx)):
            from agent_friday.services import one_key as _ok_choice
            if _ok_choice.openrouter_ready():
                _route_info = dict(
                    _route_info, provider='openai', provider_name=_ok_choice.OPENROUTER,
                    model=_ok_choice.openrouter_id_for(str(_route_info.get('model') or '')),
                    reason=(_route_info.get('reason') or '') + ' (you chose OpenRouter for this turn)')
                _provider = 'openai'
                system_prompt, sources, pii_lookup = _prep_for('openai')
        _outage_local = _outage_receipt = None
        if (not _routed_local) and _provider == 'cloud' and get_anthropic_client() is None:
            _mode = _cloud_intent.normalize_mode((_routing_cfg or {}).get('mode'))
            if _mode == 'cloud_only':
                print("  [ROUTER] No Anthropic key and mode is cloud_only — "
                      "refusing the local fallback and asking for a key")
                _no_key_msg = (
                    "I'm set to **cloud only**, and there's no cloud AI key on "
                    "this computer yet — so there's nothing for me to think "
                    "with. I haven't sent this anywhere.\n\n"
                    "Add one key in **Settings → Connections**: Anthropic "
                    "(https://platform.claude.com/settings/keys) or, instead, "
                    "OpenRouter (https://openrouter.ai/settings/keys). One is "
                    "enough. The panel there takes the key straight from you "
                    "and stores it encrypted — nothing to edit by hand.\n\n"
                    "If you would rather I ran on this computer, choose "
                    "**Local preferred** or **Local only** in **Settings → "
                    "Models**; that needs a local model on this computer."
                )
                user_msg = {
                    'id': str(uuid.uuid4()), 'timestamp': datetime.now().isoformat(),
                    'role': 'user', 'text': message, 'pinned': False, 'sources': [],
                }
                friday_msg = {
                    'id': str(uuid.uuid4()), 'timestamp': datetime.now().isoformat(),
                    'role': 'friday', 'text': _no_key_msg, 'pinned': False,
                    'sources': [],
                }
                _persist_turn(_conv_id_from(data), user_msg, friday_msg)
                _save_chat_history(CHAT_HISTORY)
                return jsonify({
                    "response": _no_key_msg, "user_msg": user_msg,
                    "friday_msg": friday_msg, "sources": [], "tool_trace": [],
                    "model": None, "seat": "cloud",
                    "cloud_only_no_key": True,
                    "served_by": _served_by_no_model("cloud_only_no_key"),
                    "seat_events": _seat_events,
                })
            try:
                from agent_friday.routing.ollama_manager import get_manager
                _om = get_manager((settings.get('model_routing') or {}).get(
                    'ollama_url', 'http://localhost:11434'))
                # '-cloud' / ':cloud' tags are relayed to ollama.com, so they
                # are never an on-device candidate, even as a last resort.
                from agent_friday.services.local_only_guard import is_cloud_model_tag as _is_cloud_tag
                _om_models = ([m for m in (_om.list_models() or [])
                               if not _is_cloud_tag(m.get('name'))]
                              if _om.is_available() else [])
                if _om_models:
                    # Prefer a real on-device model; skip ':cloud' passthrough stubs.
                    # Pick the SMALLEST by size — it's the fastest to respond, which
                    # matters for live/interactive use (an 8B 'thinking' model can take
                    # minutes per turn). A configured model_routing.local_model wins.
                    _cfg_local = (settings.get('model_routing') or {}).get('local_model')
                    from agent_friday.services.local_only_guard import is_cloud_model_tag
                    _real = [m for m in _om_models
                             if not is_cloud_model_tag(str(m.get('name', '')))] or _om_models
                    if _cfg_local and any(m.get('name') == _cfg_local for m in _real):
                        _local_pick = _cfg_local
                    else:
                        _local_pick = min(
                            _real,
                            key=lambda m: m.get('size') or m.get('size_gb') or 1e18,
                        )['name']
                    print(f"  [ROUTER] No Anthropic key; Ollama healthy — routing chat "
                          f"to local model {_local_pick}")
                    _routed_local = True
                    _provider = 'local'
                    _route_info['model'] = _local_pick
                    _route_info['is_local'] = True
                    # Rebuild the prompt for local (vault content allowed, no PII scrub).
                    system_prompt, sources, pii_lookup = _prep_for('local', model=_local_pick)
                    if _outage_fallback.may_fall_back(_mode, no_key=True):
                        # cloud_preferred: the local answer is said out loud.
                        _outage_local = {"provider": _outage_fallback.provider_label('cloud')}
            except Exception as _safe_e:
                print(f"  [ROUTER] local safety-net routing failed: {_safe_e}")

        # ── Laya routes the tool, when the owner chose it (chat_tool_routing). ──
        # The same services/laya_router.route the local voice front uses, through
        # laya.route_turn (one deadline, a receipt). On a local model a `tool`
        # route runs through agent._execute_tool and the model answers from the
        # fenced result; `ask` is the router's one question; `defer` and
        # `no_tool` are the model's own turn with native tool calling untouched.
        # A cloud model gets only a high-confidence `tool` fast path and keeps
        # its whole catalogue. Unchosen, or a turn that is not the owner's own
        # short line, never reaches the router. The owner mark of the voice
        # router is not given here: a typed "quiet until morning" is a card.
        _laya_tr = _laya_entry = None
        try:
            from agent_friday.services import chat_tool_routing as _ctr
            if _ctr.enabled(settings) and messages and messages[-1].get('role') == 'user':
                from agent_friday.services import off_record as _off_laya
                _laya_tr = _ctr.decide(
                    message, data, settings=settings, local=_routed_local,
                    held=[str(t.get('name')) for t in _ag_tools_for_turn(workspace, _conversation_id)],
                    # Not logged or learned from when the turn is off the
                    # record for learning (its snapshot) or for storage.
                    off_record=bool(_turn_off_record or _off_laya.active()),
                    conversation_id=_conversation_id)
            if _laya_tr is not None and _laya_tr.action == 'ask':
                _ctr.record(_turn_id, _laya_tr, ran=None, outcome='asked')
                return _instant_response(
                    message, _ctr.ask_result(_laya_tr), _conversation_id)
            if _laya_tr is not None and _laya_tr.action == 'run':
                _laya_entry = _ctr.run(_laya_tr, session_ctx=_sess_ctx, pii_lookup=pii_lookup)
                if _laya_entry is not None:
                    _ctr.attach_block(messages, _ctr.result_block(_laya_tr, _laya_entry))
            if _laya_tr is not None:
                _ctr.record(_turn_id, _laya_tr,
                            ran=(_laya_entry or {}).get('name'),
                            outcome=('ran' if _laya_entry is not None
                                     else 'model' if _laya_tr.action == 'model' else 'error'))
        except Exception as _laya_err:
            _LOG.warning("chat tool routing skipped: %s", _laya_err)

        # ── Laya in charge of the turn's tools (MODEL_TIERS S4b-1), same owner choice. ──
        # Her ranking (services/laya_tool_ranker) and the routing mode decide what the model holds: on a
        # local seat her pick when she is sure, else her top 12 (the catalogue loader rides along, so
        # nothing becomes unreachable); on a cloud seat every tool in her order. No plan: today's lists.
        # Nothing here moves a turn between seats: local_only never reaches the cloud from this block.
        # Only a turn her router already took (chosen, trusted surface) and gave to the model ("defer" /
        # "no_tool"): a turn whose tool she ran is answered from that result.
        _laya_plan = None
        try:
            from agent_friday.services import chat_tool_routing as _ctr
            if _laya_tr is not None and _laya_tr.action == 'model':
                _laya_plan = _ctr.laya_tool_plan(
                    message, _ag_tools_for_turn(workspace, _conversation_id),
                    mode=(_routing_cfg or {}).get('mode'))
        except Exception as _plan_err:
            _LOG.warning("laya tool plan skipped: %s", _plan_err)
            _laya_plan = None

        # ── Dispatch. ──
        reply, tool_trace = None, []
        _fell_back_from_local = None
        _tool_surface = None
        if _routed_local:
            # As much of the tool registry as this seat can physically hold.
            # 112 tools cost ~46k tokens; against a 32,768-token seat window
            # every local turn 400s with "exceeds the available context
            # size" and the router falls back to the cloud, while the model,
            # the seat, the picker and the mode are all fine — the request could
            # not be built. See services/tool_budget.py.
            #
            # The budget covers the WHOLE request: a 400 here is tools
            # "within budget" landing on top of an ordinary prompt.
            _prompt_cost = (len(system_prompt or '') + sum(
                len(m.get('content')) for m in messages
                if isinstance(m.get('content'), str))) // 4
            # The user's own words decide which tools survive a trim, so a
            # calendar question cannot trim away query_calendar and then
            # narrate the answer.
            _intent = ''
            for _m in reversed(messages or []):
                if _m.get('role') == 'user' and isinstance(_m.get('content'), str):
                    _intent = _m['content']
                    break
            # THE CATALOGUE HAS TO REACH THIS PATH TOO.
            #
            # `services/tool_catalogue.py` was wired into
            # `agent._generate_agent -> _via_ollama`, which is what
            # /api/chat/send uses. THIS is /api/chat, the streaming path the
            # UI actually talks to, and it assembles its own tool payload -
            # so the measured 15,930 -> 3,311 token cut never applied to the
            # surface the person uses. That breaks the "one registry, one
            # assembler" rule in docs/design/active/one-tool-registry.md:
            # two builders, two answers.
            _catalogue_all = None
            # The turn's catalogue (services/agent.tools_for_workspace): the
            # always-on tools, the workspace's own, and the hub's when this
            # chat is in the hub. One assembler for every seat.
            _turn_catalogue = _ag_tools_for_turn(workspace, _conversation_id)
            try:
                from agent_friday.services import tool_catalogue as _TCat
                if _TCat.enabled() and _turn_catalogue:
                    _local_tools = _TCat.opening_set(_turn_catalogue, pilot=_pilot)
                    _catalogue_all = _turn_catalogue
                    _tool_note = ''
            except Exception:
                _catalogue_all = None
            if _catalogue_all is None:
                _local_tools, _tool_note = _fit_tools(
                    _route_info.get('model'), _turn_catalogue,
                    prompt_cost=_prompt_cost, intent=_intent,
                    system=system_prompt, messages=messages)
            try:
                _laya_held = _ctr.local_tools(_laya_plan, _turn_catalogue, loader=(
                    _TCat.loader_spec(_turn_catalogue) if _catalogue_all is not None else None))
                if _laya_held:
                    _local_tools, _tool_note = _laya_held, ''
            except Exception as _held_err:
                _LOG.warning("laya tool plan not applied: %s", _held_err)
            if _tool_note:
                system_prompt = (system_prompt or '') + "\n\n[SEAT] " + _tool_note
                # Make the loss legible to the person, not only to the model.
                try:
                    _kept_n = {str(t.get('name')) for t in (_local_tools or [])}
                    _lost = sorted(str(t.get('name')) for t in _turn_catalogue
                                   if str(t.get('name')) not in _kept_n)
                    _tool_surface = {
                        "kept": len(_kept_n),
                        "registry": len(CLAUDE_TOOLS),
                        "dropped": _lost,
                        "window": _route_info.get('model'),
                    }
                except Exception:
                    _tool_surface = None
            try:
                from agent_friday.services.model_router import _trace_outgoing
                _trace_outgoing("chat.dispatch_local", "local",
                                _route_info.get('model'),
                                {"messages": messages},
                                {"registry": len(CLAUDE_TOOLS),
                                 "fitted": len(_local_tools or []),
                                 "prompt_cost": _prompt_cost,
                                 "note": bool(_tool_note)})
            except Exception:
                pass
            # S4b-2b: on a turn Laya was not sure of, the local model acts alone only when it is sure of the
            # tool it calls (ACT_ALONE); under that, nothing runs and the owner is asked. This call only.
            _floor = _ctr.floor_for(_laya_plan) if _laya_plan else None
            if _floor and isinstance(_sess_ctx, dict):
                _sess_ctx['laya_confidence_floor'] = _floor
            try:
                reply, tool_trace = _call_ollama(
                    messages, system=system_prompt,
                    model=_route_info['model'],
                    temperature=settings.get('temperature'),
                    catalogue_all=_catalogue_all,
                    orb_label=f"🏠 {_orb_label}",
                    orb_icon='🏠',
                    # Local models drive the full agent loop too: same
                    # unified tool registry, vault gate and governance as the
                    # cloud path -- but only as much of the registry as fits.
                    tools=_local_tools, pii_lookup=pii_lookup, session_ctx=_sess_ctx,
                )
            except _ToolChoiceUnsure as _unsure:
                return _instant_response(message, _ctr.did_you_mean(_laya_plan, _unsure), _conversation_id)
            except Exception as _ole:
                # A vault request must NEVER silently fall back to cloud with raw
                # vault data — fail loudly instead.
                if _vault_access:
                    print(f"  [ROUTER] local vault inference failed; refusing cloud fallback: {_ole}")
                    raise
                # LOCAL ONLY MEANS LOCAL ONLY.
                #
                # The mode setting is exactly the control that must prevent a
                # slow local seat from kicking the turn back to the cloud; a
                # fallback that does not consult it lets "local only" reach
                # Anthropic whenever a local seat has a bad minute. Refusing
                # is the honest outcome: the user asked for on-device work,
                # and a slow answer from the model they chose beats a fast
                # one from a model they rejected.
                _mode = _cloud_intent.normalize_mode((_routing_cfg or {}).get('mode'))
                # An explicit per-chat pick is a local choice the owner made for
                # this chat; its failure is reported the same way.
                _explicit = _explicit_local_pick(_conv_seat, _route_info.get('model'))
                # A LOCAL FAILURE IS AN OFFER, NEVER A CLOUD CALL.
                #
                # The owner chose local (the mode, or this chat's model). Answering
                # from the cloud instead is a decision they did not make, about
                # data they kept on the machine, and a changed badge is not telling
                # them. So the turn stops here: it says what failed and offers
                # three things, nothing preselected: try again locally, a shorter
                # version, or send this one turn to Claude (the page re-sends it
                # with route_mode=cloud, which records the intent).
                _pilot_error = True
                print(f"  [ROUTER] local inference failed; offering the choice, "
                      f"not the cloud: {_ole}")
                import logging as _logging
                _logging.getLogger("friday.local_fallback").warning(
                    "local seat %s failed; offered a choice instead of the cloud: %s",
                    _route_info.get('model'), str(_ole)[:800])
                _lf_flags = {}
                if _mode == 'local_only' or _explicit:
                    _why_local = (
                        "You are in **local only** mode, so I did not send this "
                        "to a cloud model. Options: wait and try again once the "
                        "GPU is free, pick a smaller local model, or send this one "
                        "turn to Claude."
                        if _mode == 'local_only' else
                        "You chose " + _explicit + " for this chat, so I did not "
                        "send this to a cloud model. Options: wait and try again "
                        "once the local model is free, pick a different model for "
                        "this chat in the model picker, or send this one turn to "
                        "Claude."
                    )
                    _lf_flags = {"local_only_refused": True}
                else:
                    _why_local = (
                        "Nothing was sent to a cloud model. Try again locally, try "
                        "a shorter version, or send this one turn to Claude."
                    )
                _local_only_msg = (
                    "I could not get an answer out of "
                    + str(_route_info.get('model') or 'the local model')
                    + " just now (error "
                    + log_failure(_ole, "Local model failed")
                    + ").\n\n" + _why_local
                )
                return _offer_turn_response(
                    message, _local_only_msg,
                    _local_offer.build(_ole, model=str(_route_info.get('model') or ''),
                                       mode=_mode),
                    conversation_id=_conv_id_from(data),
                    model=_route_info.get('model'), seat_events=_seat_events,
                    flags=_lf_flags)
            if isinstance(_sess_ctx, dict):
                _sess_ctx.pop('laya_confidence_floor', None)    # a retry below is never gated

        try:
            if not _routed_local:
                if _provider == 'openai':
                    # OpenAI-compatible cloud path with a full agentic tool loop.
                    # The route decision carries the RESOLVED registry provider
                    # (openrouter / groq / huggingface / a custom endpoint ...), so
                    # each request hits that provider's own base_url + credentials
                    # (multi-provider dispatch, GAP-3 fix). provider_name=None
                    # keeps the legacy single-slot settings behavior.
                    # The cloud gets the same opening set as the local seat and
                    # loads the rest through load_tools (services/tool_catalogue).
                    _turn_tools = _ag_tools_for_turn(workspace, _conversation_id)
                    _cloud_tools, _cloud_catalogue = _cloud_tool_set(
                        _pilot, _ctr.cloud_tools(_laya_plan, _turn_tools) if _laya_plan else _turn_tools)
                    reply, tool_trace = _call_openai(
                        messages, system=system_prompt, model=_route_info.get('model'),
                        temperature=settings.get('temperature'),
                        orb_label=f"☁️ {_orb_label}", orb_icon='☁️',
                        tools=_cloud_tools, catalogue_all=_cloud_catalogue,
                        pii_lookup=pii_lookup, session_ctx=_sess_ctx,
                        provider=_route_info.get('provider_name'),
                    )
                else:
                    # Honor the user's chosen Claude model (orchestrator selection)
                    # rather than always using the Anthropic default. Only forward a
                    # claude-* id; anything unexpected falls back to the default.
                    _cloud_model = _route_info.get('model')
                    _claude_model = _cloud_model if str(_cloud_model or '').startswith('claude') else None
                    reply, tool_trace = _call_claude_agent(
                        messages, system=system_prompt, model=_claude_model,
                        temperature=settings.get('temperature'),
                        pii_lookup=pii_lookup, session_ctx=_sess_ctx,
                        orb_label=_orb_label, orb_category='default', orb_icon='💬',
                    )
                    if _routing_cfg.get('cost_tracking', True):
                        try:
                            from agent_friday.routing.model_router import get_router
                            _router = get_router()
                            _est_tokens = len(str(messages)) // 4 + len(reply) // 4
                            _router.cost_tracker.record(
                                "cloud",
                                settings.get('orchestrator_model') or ANTHROPIC_MODEL_DEFAULT,
                                prompt_tokens=_est_tokens, completion_tokens=len(reply) // 4,
                            )
                        except Exception:
                            pass
        except Exception as _cloud_exc:
            # cloud_preferred only: a connection/transport failure (never a
            # refusal, the spend cap or a policy error) lets the local model
            # answer, and the reply says so. cloud_only re-raises as before.
            _outage_model = (None if _routed_local else _outage_fallback.local_model_for(
                _routing_cfg.get('mode'), _cloud_exc, settings))
            if not _outage_model:
                raise
            _outage_local = {"provider": _outage_fallback.provider_label(_provider, _route_info)}
            _routed_local, _provider = True, 'local'
            _route_info['model'], _route_info['is_local'] = _outage_model, True
            system_prompt, sources, pii_lookup = _prep_for('local', model=_outage_model)
            reply, tool_trace = _call_ollama(
                messages, system=system_prompt, model=_outage_model,
                temperature=settings.get('temperature'),
                orb_label=f"🏠 {_orb_label}", orb_icon='🏠',
                tools=None, pii_lookup=pii_lookup, session_ctx=_sess_ctx,
            )
        if _outage_local:
            reply, _outage_receipt = _outage_fallback.announce(reply, _outage_local["provider"])

        if _laya_entry is not None:
            tool_trace = [_laya_entry] + list(tool_trace or [])

        # ── FR-2: tool-call integrity — scan for fabricated bracket-syntax
        # pseudo-tool-calls (e.g. [query_calendar], [search_email(...)])
        # BEFORE the reply is stored, rendered, or spoken. Corrective-retries
        # through the SAME dispatch path that produced the leak, then falls
        # back to an honest failure — never renders/speaks a fabrication, and
        # never executes the leaked bracket text as a real tool call. ──
        def _redispatch_for_integrity(corrective_note):
            _retry_messages = messages + [{"role": "user", "content": corrective_note}]
            if _routed_local:
                # The FITTED registry, not CLAUDE_TOOLS: the primary dispatch
                # trimmed the tools to what this seat can hold, and a retry
                # that re-sends the full registry is a guaranteed 400 on any
                # seat whose window the connectors do not fit.
                return _call_ollama(
                    _retry_messages, system=system_prompt, model=_route_info['model'],
                    temperature=settings.get('temperature'),
                    orb_label=f"🏠 {_orb_label}", orb_icon='🏠',
                    catalogue_all=_catalogue_all,
                    tools=_local_tools, pii_lookup=pii_lookup, session_ctx=_sess_ctx,
                )
            if _provider == 'openai':
                _cloud_tools, _cloud_catalogue = _cloud_tool_set(
                    _pilot, _ag_tools_for_turn(workspace, _conversation_id))
                return _call_openai(
                    _retry_messages, system=system_prompt, model=_route_info.get('model'),
                    temperature=settings.get('temperature'),
                    orb_label=f"☁️ {_orb_label}", orb_icon='☁️',
                    tools=_cloud_tools, catalogue_all=_cloud_catalogue,
                    pii_lookup=pii_lookup, session_ctx=_sess_ctx,
                    provider=_route_info.get('provider_name'),
                )
            _cloud_model = _route_info.get('model')
            _claude_model = _cloud_model if str(_cloud_model or '').startswith('claude') else None
            return _call_claude_agent(
                _retry_messages, system=system_prompt, model=_claude_model,
                temperature=settings.get('temperature'),
                pii_lookup=pii_lookup, session_ctx=_sess_ctx,
                orb_label=_orb_label, orb_category='default', orb_icon='💬',
            )

        # ── B7: honest-failure ladder — after ONE corrective retry, one
        # last attempt with tools stripped so the model can answer plainly
        # (a single-shot generation, no agentic tool loop — fast), before
        # the honest-failure message. ──
        def _redispatch_no_tools(corrective_note):
            _retry_messages = messages + [{"role": "user", "content": corrective_note}]
            if _routed_local:
                return _call_ollama(
                    _retry_messages, system=system_prompt, model=_route_info['model'],
                    temperature=settings.get('temperature'),
                    orb_label=f"🏠 {_orb_label}", orb_icon='🏠',
                    tools=None, pii_lookup=pii_lookup, session_ctx=_sess_ctx,
                )
            if _provider == 'openai':
                return _call_openai(
                    _retry_messages, system=system_prompt, model=_route_info.get('model'),
                    temperature=settings.get('temperature'),
                    orb_label=f"☁️ {_orb_label}", orb_icon='☁️',
                    tools=None, pii_lookup=pii_lookup, session_ctx=_sess_ctx,
                    provider=_route_info.get('provider_name'),
                )
            _cloud_model = _route_info.get('model')
            _claude_model = _cloud_model if str(_cloud_model or '').startswith('claude') else None
            return _call_claude(
                _retry_messages, system=system_prompt, model=_claude_model,
                temperature=settings.get('temperature'),
            ), []

        reply, tool_trace, _integrity_meta = validate_toolcall_integrity(
            reply, tool_trace, [t['name'] for t in _ag_tools_for_turn(workspace, _conversation_id)],
            redispatch=_redispatch_for_integrity,
            redispatch_no_tools=_redispatch_no_tools,
        )
        if _integrity_meta.get('blocked'):
            _resolved = not (_integrity_meta['final_leaks']
                             or _integrity_meta.get('final_claims'))
            if not _resolved:
                _pilot_error = True
            print(f"  [INTEGRITY] fabrication caught "
                  f"(retries={_integrity_meta['retries']}, "
                  f"tools_stripped={_integrity_meta.get('tools_stripped_retry')}, "
                  f"resolved={'yes' if _resolved else 'no'})")

        # ── Source Production Mode: were there any citations AT ALL? ──
        #
        # The provenance pass below checks whether each citation is BACKED. It
        # never asked whether the reply produced any, so with the mode on a
        # confident unsourced essay passed silently — the toggle promising
        # something the system did not deliver.
        #
        # Enforcement only when the heuristic is confident; see
        # services/citation_enforcement for exactly what it cannot tell. On a
        # confident miss the model gets ONE corrective retry through the same
        # redispatch the tool-integrity ladder uses, and if the retry is still
        # unsourced the reply ships VISIBLY MARKED rather than quietly.
        # MEASUREMENT ONLY, DELIBERATELY. Enforcement is written and NOT wired,
        # because the heuristic that would trigger it cannot do the job. See
        # services/citation_enforcement and the note below; this is a decision
        # pending, not an oversight.
        #
        # Example, with the mode on, for "what changed in EU AI regulation
        # during 2024?": five sentences, zero citations, and the
        # heuristic scored one claim-shaped sentence. The four it missed are
        # the ones that matter --
        #   "It shifted the regulatory focus toward a risk-based approach..."
        #   "It also introduced transparency requirements for GPAI models..."
        #   "Key shifts included the formalization of rules for systemic risk..."
        #   "the legislation introduced strict protections for fundamental
        #    rights..."
        # -- every one a checkable claim about the world, and not one carrying
        # a number, an attribution verb or a proper noun the pattern can see.
        # They are factual because of what they MEAN.
        #
        # Adding verbs of enactment (introduced / established / required) would
        # catch them and would equally catch "the 12b is the better seat",
        # which is a judgement. Fact and opinion are not separable here on
        # surface features, so the honest options are a model call or nothing —
        # and a model call is a latency decision, not a tweak.
        #
        # So the mode still does not enforce, and this says so out loud rather
        # than shipping a trigger that stays silent on the flagship case, which
        # would leave the same hole while looking fixed. What it does do is
        # COUNT, which is real: `citation_check` rides in the chat response, so
        # the gap is measurable per turn instead of invisible.
        #
        # The print below is best-effort only — under the tray's pythonw launch
        # these stdout lines were NOT reaching ~/.friday/server_stderr.log when
        # checked, so the response field is the signal to rely on, not the log.
        # Footnotes from the owner's Library: labels become [lib:doc#block] tokens,
        # backed only by what search_library returned this turn (services/library/cite).
        reply = _library_cite.resolve_labels(reply, tool_trace)
        _cite_meta = None
        if cite_sources:
            from agent_friday.services import citation_enforcement as _ce
            _cite_meta = _ce.assess(reply)
            _cite_meta["enforced"] = False
            # ROUTING (item 4).
            #
            # A vault turn is checked ON THIS MACHINE or not at all. Sending a
            # reply built from vault material to a cloud model to ask whether
            # it makes claims would leak exactly the content the vault exists
            # to keep here, and it would do it inside the feature whose whole
            # purpose is trustworthiness.
            #
            # `_vault_local_only()` is the standing "vault content never goes
            # to the cloud" setting; `_routed_local` says this turn was served
            # on-device. Either makes the check local-only. That is broader
            # than "this turn definitely read the vault", and deliberately so:
            # the safe direction is to over-restrict a one-word check.
            _cite_local_only = bool(_vault_local_only()) or bool(_routed_local)
            if _cite_meta["citations"]:
                # The reply already cited. Nothing to judge, nothing to spend.
                # This is also item 4's other half: a cloud-served turn was
                # told to cite on the first pass and did, so no second call
                # happens at all.
                _cite_meta["judge"] = {"decided": False, "claims": False,
                                       "reason": "reply already cites; no judge needed",
                                       "seconds": 0.0, "via": None}
                _needs = False
            else:
                _j = _ce.judge_claims(reply, local_only=_cite_local_only,
                                      settings=settings)
                _cite_meta["judge"] = _j
                _cite_meta["judge_local_only"] = _cite_local_only
                # Fall back to the regex ONLY when no model could answer. A
                # failed judge must never read as "clean" — that is the silent
                # pass this whole feature exists to remove.
                _needs = _j["claims"] if _j["decided"] else _cite_meta["confident"]
                if not _j["decided"]:
                    _cite_meta["fallback"] = "regex"

            if _needs:
                print("  [CITE] unsourced; retrying once (judge=%s)"
                      % (_cite_meta["judge"].get("via") or "regex"))
                try:
                    _r2, _t2 = _redispatch_for_integrity(_ce.RETRY_INSTRUCTION)
                    _a2 = _ce.assess(_r2 or "")
                    _cite_meta["retried"] = True
                    _cite_meta["after_retry"] = _a2
                    if _r2 and _a2["citations"]:
                        reply = _r2
                        tool_trace = (tool_trace or []) + (_t2 or [])
                        _cite_meta["resolved"] = True
                        _cite_meta["enforced"] = True
                    else:
                        # Keep the better answer and say plainly it is
                        # unchecked. Marking beats suppressing: the content may
                        # be right, and the user is owed the distinction rather
                        # than a blank.
                        if _r2:
                            reply = _r2
                            tool_trace = (tool_trace or []) + (_t2 or [])
                        reply = (reply or "") + _ce.UNSOURCED_NOTICE
                        _cite_meta["resolved"] = False
                        _cite_meta["enforced"] = True
                except Exception as _cee:
                    print(f"  [CITE] retry failed, marking unsourced: {_cee}")
                    reply = (reply or "") + _ce.UNSOURCED_NOTICE
                    _cite_meta["resolved"] = False
                    _cite_meta["enforced"] = True

        # ── FR-3: provenance — only executed-tool-result URLs render clickable.
        # A [web:URL] citation not backed by anything this turn's tools
        # actually touched becomes [unverified-web:URL], which the client
        # renders inert instead of a real link. Also warn-logs a turn that
        # cites a source with zero tools executed at all. ──
        reply, _unverified_urls = _mark_unverified_citations(reply, tool_trace)
        if _unverified_urls:
            print(f"  [PROVENANCE] {len(_unverified_urls)} uncorroborated "
                  f"URL citation(s) rendered inert: {_unverified_urls}")
        _warn_if_ungrounded_claim(reply, tool_trace)

        # ── Rehydrate: restore real PII before returning to the user. ──
        if pii_lookup:
            reply = _rehydrate_pii(reply, pii_lookup)
            # Also rehydrate the tool trace so the UI shows real values.
            for entry in tool_trace:
                if isinstance(entry.get('result'), str):
                    entry['result'] = _rehydrate_pii(entry['result'], pii_lookup)

        # Footnotes are checked and recorded last, on the reply that will be shown and
        # saved (a retry above may have replaced it): live only if this turn's search
        # returned the block, and gone if its source was forgotten meanwhile.
        reply, _lib_flagged = _library_cite.finish(reply, tool_trace, conversation_id=_conversation_id)

        # Decision models, evidence.supports (shadow): does each footnote's passage
        # support its sentence? Read afterwards on the head's own worker; nothing
        # here waits for it or changes. Not for a turn that began off the record.
        _cite_marks = []
        if not _turn_off_record:
            try:
                from agent_friday.services import citation_heads as _cite_head
                _cite_head.shadow_reply(reply, tool_trace, surface="chat", start=_cite_start)
            except Exception:
                pass
            # With the citation check ON (build plan F3, Stephen's press only): one line is ADDED when a cited
            # source doesn't seem to say its sentence; the reply's words and footnotes stay as they are.
            try:
                from agent_friday.services import citation_heads as _cite_head
                reply, _cite_marks = _cite_head.annotate(reply, tool_trace)
            except Exception:
                _cite_marks = []

        # ── Fact-check: flag low-trust news citations. ──
        # When Friday cites a news outlet, consult its Source Trust Graph score
        # and append a verify-independently warning for anything below 0.5.
        # Cheap and self-gating (no-op unless the reply contains a [news:...]).
        reply = _factcheck_news_citations(reply)

        # Store in history with IDs, timestamps, and context metadata
        user_msg = {
            'id': str(uuid.uuid4()),
            'timestamp': datetime.now().isoformat(),
            'role': 'user',
            'text': message,
            'pinned': False,
            'workspace': workspace,
        }
        # ── B1: model attribution on every assistant message, persisted so
        # it survives reloads. seat is the class ("local"/"cloud"/"openai"),
        # model is the exact id that generated this reply. ──
        # ── Badge truth: attribute the ACTUAL responding model, recorded by
        # the primitive that generated the final text — never the router's
        # intent. Otherwise every reply can badge a brain that never bound
        # its port while a substituted seat or the cloud ladder actually
        # answered.
        # Routing intent remains only as a last-resort fallback when no
        # primitive recorded (it always records on success). ──
        _gen = None
        _fallback_chain = []
        _route_rec_out = None
        try:
            if _attr is not None:
                _gen = _attr.last_generation()
                _fallback_chain = public_result(_attr.fallback_chain(),
                                                "A model in the fallback chain failed")
                # Rebuilt from the FINAL decision: _route_info can change after the
                # first record (the one-key OpenRouter swap, "use OpenRouter for
                # this", the no-key and cloud-outage local fallbacks).
                try:
                    from agent_friday.services import route_record as _route_rec2
                    _attr.note_route(_route_rec2.build(
                        _route_info, messages=messages, routing_cfg=_routing_cfg, source="chat"))
                except Exception:
                    pass
                _route_rec_out = _attr.route_record()
        except Exception:
            pass
        if _gen and _gen.get('model'):
            _seat_model = _gen['model']
            _seat_class = _gen.get('seat') or (
                'local' if _routed_local else 'cloud')
        else:
            _seat_class = 'local' if _routed_local else (
                'openai' if _provider == 'openai' else 'cloud')
            _seat_model = (_route_info.get('model')
                           or settings.get('orchestrator_model') or '')
        _lib_turn = _library_cite.turn_used_library(tool_trace, _conversation_id)
        _web_sources = _turn_web_sources(tool_trace, _conversation_id, settings)
        friday_msg = {
            'id': str(uuid.uuid4()),
            'timestamp': datetime.now().isoformat(),
            'role': 'friday',
            'trace_id': _rt_current(),
            'text': reply,
            'pinned': False,
            'sources': sources,
            'model': _seat_model,
            'seat': _seat_class,
            'library': _lib_turn,
        }
        if _web_sources:
            friday_msg['web_sources'] = _web_sources
        if _cite_marks:                                  # the citation check is on and flagged a footnote (F3)
            friday_msg['citation_marks'] = _cite_marks
        if _lib_turn:
            _library_cite.remember_library_reply(reply)
        if _seat_notice:
            friday_msg['seat_notice'] = _seat_notice
        if _fallback_chain:
            friday_msg['fallback_chain'] = _fallback_chain
        if _route_rec_out:
            friday_msg['route'] = _route_rec_out
        try:
            from agent_friday.services import unfinished_requests as _unfinished
            _note_saved = _unfinished.wrote_note(tool_trace)
        except Exception:
            _note_saved = False
        _receipts_kept = _turn_receipts(
            _integrity_meta.get('turn_trace'), tool_trace, pii_lookup=pii_lookup)
        if _receipts_kept:
            friday_msg['receipts'] = _receipts_kept
        _persist_turn(_conversation_id, user_msg, friday_msg,
                      meta={'model': _seat_model, 'seat': _seat_class,
                            'note_saved': _note_saved,
                            **({'receipts': _receipts_kept} if _receipts_kept else {}),
                            **({'web_sources': _web_sources} if _web_sources else {})})
        _record_answering(_seat_model, _seat_class, _gen, workspace, _conversation_id,
                          _route_info, locals().get('_conv_seat'))

        # ── Context log: append both turns unless off-record. ──
        # (The turn's snapshot from its start, like the learning steps below.)
        if not _turn_off_record:
            _log_context("chat_user", {
                "message": message,
                "workspace": workspace,
                "had_image": bool(screenshot_b64),
            })
            _log_context("chat_agent", {
                "reply": reply,
                "sources": sources,
                "tool_count": len(tool_trace or []),
            })

        # Epistemic scoring — score this turn in background. It is Friday's
        # introspection on the turn: an off-record turn is not scored (NS-15.8-2).
        if not _turn_off_record:
            try:
                from agent_friday.epistemic_engine import get_epistemic_engine
                threading.Thread(
                    target=lambda m=message, r=reply: get_epistemic_engine().score_turn(m, r),
                    daemon=True,
                ).start()
            except Exception:
                pass

        # Closed-loop learning — capture the turn trajectory + accumulate skill
        # metrics in the background. Feeds the nightly SkillOpt optimizer.
        # Off the record nothing is learned from the turn (NS-15.8-2), even
        # when the owner lets the transcript be stored.
        if not _turn_off_record:
            try:
                import agent_friday.skill_capture as _skcap
                threading.Thread(
                    target=lambda m=message, r=reply, tt=tool_trace, ws=workspace:
                        _skcap.capture(m, r, tool_trace=tt, workspace=ws),
                    daemon=True,
                ).start()
            except Exception:
                pass

        # Persistent conversation memory — index both turns into ChromaDB in the
        # background so future sessions can recall and cite this exchange. Skip
        # when the user is off-record (the turn's snapshot from its start).
        # Best-effort; never blocks the response.
        if not _turn_off_record:
            try:
                threading.Thread(
                    target=_index_chat_turn,
                    args=(message, reply, session_id, user_msg['id'], friday_msg['id'], friday_msg['library']),
                    kwargs={'web_sources': _web_sources, 'turn_key': _turn_id},
                    daemon=True,
                ).start()
            except Exception:
                pass

        # ── UI actions the model requested via tools → forward to the client. ──
        # When the agent loop calls the `navigate` tool, the on-screen move has to
        # happen in the browser, not the server. Surface it as a structured action
        # (alongside the text) so the frontend can execute it. Extra navigations
        # are deduped; the last one wins for the visible focus.
        actions = []
        _seen_nav = set()
        for _entry in (tool_trace or []):
            if _entry.get('name') != 'navigate':
                continue
            # Only move the UI if the navigate tool ACTUALLY executed. When it was
            # held back for confirmation (or denied by a gate), the result carries
            # a bracketed sentinel and we must NOT navigate — that would be the
            # very surprise the confirmation flow exists to prevent.
            _res = str(_entry.get('result') or '')
            if _res.lstrip().startswith(('[CONFIRMATION REQUIRED]', '[GOVERNANCE DENY]',
                                         '[SANDBOX DENY]', '[VAULT',
                                         '[VERIFIER', 'INVALID ARGUMENTS')):
                continue
            _ws = _resolve_workspace(str((_entry.get('input') or {}).get('workspace', '')))
            if _ws and _ws not in _seen_nav:
                _seen_nav.add(_ws)
                actions.append({"type": "navigate", "workspace": _ws})

        # Prune: keep pinned forever, others for 30 days, cap at 500 messages
        cutoff = (datetime.now() - timedelta(days=30)).isoformat()
        CHAT_HISTORY[:] = [m for m in CHAT_HISTORY if m.get('pinned') or m.get('timestamp', '') >= cutoff][-500:]
        _save_chat_history(CHAT_HISTORY)

        # No receipt, no claim. If the reply names a tool that never ran this
        # turn, say so in the reply itself rather than letting a fabricated
        # tool result stand — the failure that made this necessary was a seat
        # reporting "SUCCESS: Balance retrieved" from a call it never made.
        _unbacked = []
        try:
            _unbacked = _receipts.unbacked_claims(reply)
            if _unbacked:
                reply = (reply or "") + _receipts.correction_note(_unbacked)
                print("  [receipts] UNBACKED CLAIM in reply: %s"
                      % ", ".join(c["tool"] for c in _unbacked))
        except Exception:
            pass

        # The same rule for claims that name no tool. Many fabrications do
        # not name one: an asserted workspace
        # switch with no navigate call, "I'll remove it from your active task
        # list now" on a turn where nothing ran, a cited wiki path that does
        # not exist. Checked here, after `actions` is built, so the navigation
        # check reads the same receipts the UI move depends on.
        _unsupported = []
        try:
            _unsupported = _receipts.unsupported_actions(reply)
            if _unsupported:
                reply = (reply or "") + _receipts.action_correction_note(_unsupported)
                print("  [receipts] UNSUPPORTED ACTION CLAIM in reply: %s"
                      % ", ".join(c["kind"] for c in _unsupported))
        except Exception:
            pass

        return jsonify(public_result({
            # The persisted text: a fenced artifact block has been replaced by
            # its pointer there (see _persist_turn), and the page shows that.
            "response": friday_msg.get('text') if friday_msg.get('text') is not None else reply,
            # Which artifacts this turn put in the panel, so the page opens it.
            "artifact_events": friday_msg.get('artifact_events') or [],
            # WHO ACTUALLY ANSWERED. Every refusal path here already reports
            # the model (seat_missing, cloud_only_no_key, local_only_refused) —
            # the SUCCESS path did not, which left the only way to find out
            # being to ask the model, and a model answers that from its system
            # prompt. A cloud model can then claim to be the local seat with
            # nothing lying at the routing layer: if the picker cannot load and
            # the local model is missing from the catalogue, the turn runs on
            # the configured default exactly as asked — and the prompt
            # supplies an identity the transport never contradicts.
            #
            # Routing already refuses rather than substitutes (§3.8). This is
            # the other half: say what served, every time, from the server's
            # own record of the call rather than from the model's opinion.
            "served_by": {
                "model": _route_info.get('model'),
                "provider": _route_info.get('provider'),
                "local": bool(_route_info.get('is_local')) and (
                    _attr is None or (_attr.last_generation() or {}).get('seat') != 'cloud'),
                "override": _route_info.get('override'),
                # What the dispatch layer recorded as actually generating.
                "answered_by": (_attr.last_generation() if _attr is not None else None),
            },
            # Why the cloud was allowed, when it was called: the intent
            # (user_explicit, laya_escalation, remembered_choice,
            # scheduled_cloud, cloud_mode) and where it came from.
            "cloud_intent": ((_attr.cloud_intents() or [None])[-1]
                             if _attr is not None else None),
            "tools_ran": _receipts.summary(),
            "unbacked_claims": _unbacked,
            "unsupported_actions": _unsupported,
            "user_msg": user_msg,
            "friday_msg": friday_msg,
            "sources": sources,
            "tool_trace": tool_trace,
            "actions": actions,
            "cite_sources": cite_sources,
            # Counts, not a verdict — the heuristic's own limits are in
            # services/citation_enforcement. Present only when the mode is on.
            "citation_check": _cite_meta,
            "session_id": session_id,
            "model": _seat_model,
            "seat": _seat_class,
            "seat_notice": _seat_notice,
            "seat_events": _seat_events,
            # An image reaching a cloud provider, or being withheld because the
            # mode forbids it, is disclosed in the turn. Empty on every turn
            # without an image, which is nearly all of them — a disclosure that
            # fires constantly is wallpaper (KNOWN_ISSUES.md §1).
            "vision_events": _vision_events,
            "fallback_chain": _fallback_chain,
            # Why this reply was answered where it was (services/route_record).
            "route": _route_rec_out,
            # Present only when the user's chosen local seat could not answer and the
            # cloud did instead. The client renders it as a system line so the
            # substitution is visible in the transcript, not just in a log.
            "local_fallback": _fell_back_from_local,
            # cloud_preferred answered locally because the cloud was out: the
            # reply already opens with the fixed notice; this is its receipt.
            "laya": _outage_receipt,
            "outage_local": bool(_outage_local),
            # A capability loss the user did not ask for and cannot otherwise
            # see. When the seat could not carry the whole toolbox, say so in
            # the turn — same principle as local_fallback above. Absent on
            # every turn that kept its tools, which is the normal case.
            "tool_surface": _tool_surface,
        }, "Couldn't answer that message"))
    except Exception as e:
        _pilot_error = True
        traceback.print_exc()  # console launches; a no-op loss under pythonw
        _LOG.exception("chat turn failed")
        # A6: Anthropic failed and OpenRouter is set up. Friday does not switch on her
        # own: the reply says what failed and offers the other provider as a button.
        _offer = _provider_offer_for(e, locals().get('_provider'), locals().get('_routed_local'),
                                     locals().get('_sess_ctx'))
        if _offer is not None:
            return jsonify({"status": "ok", "response": _offer["text"], "local_fallback": _offer,
                            "model": "", "seat": "cloud",
                            "served_by": {"provider": "anthropic", "answered": False}})
        return jsonify({"response": "[Friday offline] " + error_text(e, "Couldn't answer that message"),
                        "served_by": _served_by_no_model("error")})
    finally:
        _settle_accepted_turn()
        _pilot_call(_pilot, "finish", error=_pilot_error,
                    outcome=_sess_ctx.get("_laya_pilot_outcome", _pilot_outcome))
        try:
            core.turn_end()
        except Exception:
            pass
        _end_grant_turn(_sess_ctx, locals().get("session_id"), locals().get("_conversation_id"))


# ═══════════════════════════════════════════════════════════════
#  PERSISTENT CHAT HISTORY ENDPOINTS
# ═══════════════════════════════════════════════════════════════

@chat_bp.route('/api/chat/turn/<turn_id>/liveness', methods=['GET'])
def chat_turn_liveness(turn_id):
    """Is this turn still working? The question the chat UI must ask before
    it gives up on a reply.

    It used to ask a stopwatch: fifteen minutes with no response and the
    composer was released with "check the work view to see whether it is
    still going." On this machine a healthy turn runs 25 tool calls over five
    minutes and longer runs are routine, so the clock was calling live work
    dead. Meanwhile the condition that release was actually built for - the
    recurring silent hang, process up and friday.log dark - can arrive in
    ninety seconds, and a clock has nothing to say about it.

    Three states, and only one of them is a reason to let go:

      * ``working`` - the worker thread is alive. Keep the chat. Always.
      * ``quiet``   - alive, but no orb activity for a while. Still keep it:
                      one model call can legitimately run minutes in silence.
                      Say so; do not release.
      * ``gone``    - the thread is dead, or this turn was never registered.
                      That is a real failure and the only honest release.

    ``hang`` carries services/hang_watchdog's own verdict rather than a second
    invented threshold. If the interpreter is truly wedged this request never
    answers at all, and a client treating repeated no-answer as the hang
    signal is correct - that silence IS the signature.
    """
    out = core.turn_liveness(turn_id)
    try:
        from agent_friday.services import hang_watchdog as _hw
        out["hang"] = _hw.status()
    except Exception:
        out["hang"] = {"armed": False, "stalled": False}
    return jsonify(out)


@chat_bp.route('/api/turns/<turn_id>/receipt', methods=['GET'])
def turn_receipt_get(turn_id):
    """What was sent for one turn: names, sizes, tiers, salted hashes. Read-only."""
    from agent_friday.services import turn_receipt as _tr
    return jsonify(_tr.build(turn_id))


@chat_bp.route('/api/chat/turn/<turn_id>/stop', methods=['POST'])
def chat_turn_stop(turn_id):
    """Stop a running turn, at the user's word.

    The counterpart to raising the local round budget to parity with the cloud
    path. A cap of 50 was the only thing that had ever ended a long interactive
    turn; the replacement limits (loop detection, the clock, the token ceiling)
    are all automatic, and none of them is the user deciding they have seen
    enough. This is that decision, and it is the one limit that needs no
    justification.

    Cooperative: the round loop checks between rounds, so the turn stops with
    its transcript and receipts intact rather than being killed mid-call.

    `stopping` is False when the turn is not running here -- already finished,
    or never registered -- so the UI reports that instead of implying it
    stopped something.
    """
    ok = core.turn_request_stop(turn_id)
    return jsonify({
        "status": "ok",
        "turn_id": turn_id,
        "stopping": bool(ok),
        "detail": ("the turn has been asked to stop at its next round"
                   if ok else
                   "that turn is not running here — it may have already "
                   "finished"),
    })


@chat_bp.route('/api/chat/history', methods=['GET'])
def chat_history():
    """Return chat history (last 30 days, pinned messages included)."""
    # B2: a seat flip that happened while the tab was closed becomes a
    # persisted system line the moment history is rehydrated.
    try:
        from agent_friday.services.seat_transparency import observe_seats
        observe_seats(_load_settings())
    except Exception:
        pass
    messages = _load_chat_history()
    # Per-thread history. Without a conversation_id the response is unchanged
    # (every thread, as before) so existing callers keep working. With one, the
    # caller gets only that thread plus untagged legacy rows written before
    # conversations existed -- which is what stops a voice session and a separate
    # text thread from rendering interleaved in the same chat window.
    #
    # Untagged rows belong to MAIN, not to everyone. Every one of the ~500 rows
    # this file already held predates conversation stamping, so letting `None`
    # match any _cid made a brand-new thread answer with the entire archive --
    # the caller could not tell a fresh chat from the old one. Main inherits the
    # untagged past because that is the thread it was actually typed into.
    _cid = (request.args.get('conversation_id') or '').strip()
    if _cid:
        try:
            from agent_friday.services import conversations as _convs
            _is_main = (_cid == _convs.MAIN_ID)
        except Exception:
            _is_main = False
        messages = [m for m in messages
                    if m.get('conversation_id') == _cid
                    or (_is_main and not m.get('conversation_id'))
                    or m.get('pinned')]
    return jsonify({"status": "ok", "messages": messages,
                    "count": len(messages), "conversation_id": _cid or None})


def _screen_block_for(provider_name, conversation_id):
    """The ON SCREEN block for one provider: the rows on the owner's screen (who and subject),
    scrubbed for a guarded cloud turn as /api/chat scrubs its volatile tail."""
    from agent_friday.services.screen_stage import chat_tail
    block = chat_tail(conversation_id)
    if block and provider_name != 'local':
        from agent_friday.services.egress_gate import is_unrestricted_cloud
        if not is_unrestricted_cloud():
            block, _sub = _scrub_pii(block)
    return block


@chat_bp.route('/api/chat/send', methods=['POST'])
@_stop_everything_gate
@_add_device_gate
@_cloud_fallback_choice
@_withhold_pasted_keys
@_traced_turn
@_privacy_hold_turn
@_cloud_intent.per_turn
def chat_send():
    """Send a message, save to persistent history, return Friday's response.
    Accepts context-aware payload: {message, workspace, includeVision, screenshot}.
    Text reasoning is Claude; vision (screenshot description) stays on Gemini.
    """
    _pilot = None
    _pilot_error = None
    _sess_ctx = {}
    try:
        data = request.get_json(silent=True) or {}
        # Same addressing rule as /api/chat: unaddressed callers reach Main.
        _conversation_id = _conv_id_from(data)
        _cloud_release_conversation(_conversation_id)
        # Turn liveness (core.turn_begin). The client sends a turn_id and can
        # then ask "is my turn still working?" instead of assuming from a
        # stopwatch that it is not. Registered on THIS thread, which is the
        # thread the agent loop runs on, so every process_update inside it
        # pets this record with no plumbing. Released in the finally below —
        # if it were not, a turn whose thread died would read as alive
        # forever, which is the same lie in the other direction.
        _turn_id = (str(data.get('turn_id') or '').strip() or
                    f"turn-{uuid.uuid4().hex[:12]}")
        core.turn_begin(_turn_id, _conversation_id)
        message = data.get('message', '')
        workspace = data.get('workspace', '')
        # Off-record read ONCE for the turn's learning steps (as /api/chat).
        _turn_off_record = _turn_learning_off()
        # v5: feed the LOCAL user model from each user turn (best-effort — never
        # blocks or fails the chat turn). Personalizes future system prompts.
        # Off the record it learns nothing (NS-15.8-2; user_model checks too).
        try:
            from agent_friday.services import user_model as _um
            _um.observe_message(message, role='user', workspace=workspace,
                                off_record=_turn_off_record)
        except Exception:
            pass
        include_vision = data.get('includeVision', False)
        vision_description = None

        if not message.strip():
            return jsonify({"status": "error", "message": "Empty message"}), 400

        # Off the record and the private-memory generation at the turn's very start,
        # for the shadow decision heads: a reading of this turn is written only if
        # the turn began on the record and the generation has not moved since.
        try:
            from agent_friday.services import citation_heads as _cite_head_start
            _cite_start = _cite_head_start.turn_start()
        except Exception:
            _cite_start = (True, None)
        _pilot = _start_pilot(message, _load_settings())

        # Vision capture (Gemini, designer role). Accept either `screenshot`
        # (legacy) or `image` (Camera Mode frames).
        screenshot_b64 = data.get('image') or data.get('screenshot') or None
        if screenshot_b64 and (include_vision or data.get('image') is not None):
            # Same contract as /api/chat (above): Local only means the image
            # does not leave, and every image that does leave is a ledger
            # row.
            from agent_friday.services.cloud_mode_policy import normalize_mode as _norm_mode
            _routing_mode = _norm_mode((_load_settings().get('model_routing') or {})
                                       .get('mode'))
            try:
                _img_len = len(base64.b64decode(screenshot_b64))
            except Exception:
                _img_len = 0

            def _record_send(action, reason, provider='gemini'):
                try:
                    from agent_friday.services.egress_gate import record_binary_egress
                    record_binary_egress(provider, 'vision_image', action=action,
                                         reason=reason, byte_len=_img_len)
                except Exception as _ee:
                    print(f"  [VISION] egress record failed: {_ee}")

            # Local first when the mode asks for it, like /api/chat: the image
            # goes to the cloud only if the local seat could not describe it
            # and the mode allows the cloud.
            if _routing_mode in ('local_only', 'local_preferred'):
                try:
                    from agent_friday.services import local_vision as _lv
                    _send_res = _lv.describe(
                        screenshot_b64,
                        mime='image/jpeg' if data.get('image') else 'image/png',
                        settings=_load_settings())
                except Exception as _lve:
                    _send_res = {"ok": False, "text": None,
                                 "reason": exception_text(_lve, "local vision raised %s")}
                if _send_res.get("ok"):
                    vision_description = _send_res["text"]
                    _record_send('allow', 'described on-device; nothing left the machine',
                                 provider='local:' + str(_send_res.get('model')))

            if vision_description is not None:
                pass
            elif _routing_mode == 'local_only':
                vision_description = (
                    "[I could not look at that image without leaving the "
                    "machine, and you have chosen Local only, so I did not "
                    "send it.]")
                _record_send('block', 'local_only: image withheld from the cloud (/api/chat/send)')
            elif not _gemini_connected():
                vision_description = _NO_VISION_KEY
            else:
                try:
                    _cloud_intent.require("google-gemini", "vision (chat image)", "gemini-2.5-flash")
                    from google import genai
                    from google.genai import types
                    gclient = genai.Client(api_key=core.GEMINI_API_KEY)  # pragma: allowlist secret
                    from agent_friday.services.image_egress import ledger_words, strip_metadata
                    img_bytes, _img_meta = strip_metadata(base64.b64decode(screenshot_b64))
                    _img_len = len(img_bytes)
                    mime = 'image/jpeg' if data.get('image') else 'image/png'
                    vision_resp = gclient.models.generate_content(
                        model='gemini-2.5-flash',
                        contents=[
                            _gate_vision_prompt(VISION_SCREEN_PROMPT),
                            types.Part.from_bytes(data=img_bytes, mime_type=mime),
                        ],
                    )
                    vision_description = vision_resp.text
                    _record_send('allow', 'routing mode %s permits cloud vision; %s'
                                 % (_routing_mode, ledger_words(_img_meta)))
                except Exception as ve:
                    vision_description = f"[Vision unavailable: {ve}]"
                    _record_send('error', f'cloud vision failed: {ve}')

        # Build context-enriched system prompt, gated for whichever provider
        # actually ends up serving this turn.
        #
        # This used to hardcode provider='cloud' unconditionally, on the
        # (once-true) assumption that this endpoint always goes to Anthropic.
        # But _generate_agent below runs the SAME router /api/chat uses,
        # which can correctly route a vault-tier message to a local seat --
        # and a prompt pre-stripped as if bound for the cloud doesn't
        # magically regain the TIER_2/3 content it's entitled to just
        # because a local seat answered instead. Net effect before this fix
        # was never a leak (content was already stripped, not exposed) but a
        # local seat that IS entitled to see full vault content got a
        # degraded, silently-redacted answer with no indication why --
        # exactly the seam /api/chat's own _prep_for(provider) (chat.py:748)
        # was written to close. Mirrors that pattern here.
        settings = _load_settings()
        _session_id = _current_session_id()
        _send_sources = []

        def _sys_for(provider_name):
            # This route has no tier-1 verdict, so the turn gets its id here;
            # the slice-need head then reads it (shadow, and a trim only for
            # an owner who chose that on a cloud leg; services/slice_head).
            from agent_friday.services import slice_head as _slice_head
            from agent_friday.services import turn_plan as _tplan_send
            if _tplan_send.current_turn_id() != _turn_id:
                _tplan_send.begin_turn(_turn_id)
            # The model on a local leg is the conversation's seat or the saved
            # local model; one that Ollama relays to its cloud is sliced as cloud.
            _slice_model = (_conv_seat_model
                            or str((settings.get('model_routing') or {}).get('local_model') or ''))
            _slicer = _slice_head.for_turn(
                message, conversation_id=_conversation_id, provider=provider_name,
                turn_id=_tplan_send.current_turn_id(), settings=settings,
                model=_slice_model)
            prompt, sources = _build_context_prompt(
                message, workspace, vision_description,
                provider=provider_name,
                vault_control=(_get_vault_control() if _vault_local_only() else None),
                vault_fallback=_vault_cloud_fallback(),
                slicer=_slicer,
                **({"pilot": _pilot} if _pilot is not None else {}),
            )
            _send_sources[:] = sources or []
            # Prepend user-configured agent personality + response prefs + cLaws
            personality = _load_agent_personality()
            prompt = _settings_system_prefix(settings, personality) + honest_limits_block() + (prompt or '')
            # Cross-session memory: recall relevant past exchanges + carry
            # forward the last session summary + adapt tone from the
            # accumulated arc. Rebuilt per provider along with everything
            # else above, so a local seat's memory recall isn't scrubbed as
            # if it were headed to the cloud either.
            try:
                _recall = _build_memory_context_block(message, _session_id, turn_key=_turn_id)
                if _RECALL_MARKER in (_recall or ""):
                    # As in /api/chat: no pre-approved send in a turn whose
                    # prompt carried recalled conversations. The prompt is
                    # built inside the loop, so the turn is noted by key.
                    _note_recall_turn(_session_id, _conversation_id)
                _mem_block = (_slicer.gate_block(
                                  "memory", _recall,
                                  name="relevant_past_conversations",
                                  marker="== RELEVANT PAST CONVERSATIONS")
                              + _slicer.gate_block(
                                  "continuity", _build_session_continuity_block(),
                                  name="continuity")
                              + _slicer.gate_block(
                                  "tone", _build_emotional_tone_block(), name="tone"))
                if _mem_block:
                    prompt = prompt + "\n" + _mem_block
            except Exception as _mb_err:
                print(f"  [MEMORY] /chat/send recall skipped: {_mb_err}")
            # A situation the model pinned with check_situation(pin=true):
            # read now, from memory, on every turn of this conversation.
            try:
                from agent_friday.services.situation import pinned_block
                prompt = prompt + pinned_block(_conversation_id)
                prompt = prompt + _slicer.gate_block(
                    "screen", _screen_block_for(provider_name, _conversation_id),
                    name="on_screen")
                if not _slice_head.is_local(provider_name, _slice_model):
                    prompt = prompt + _slice_head.render_released(
                        _conversation_id, _tplan_send.current_turn_id())
            except Exception:
                pass
            try:
                from agent_friday.services import artifacts as _art
                prompt = prompt + _art.context_block(_conversation_id)
            except Exception:
                pass
            try:
                from agent_friday.services import codebases as _cbs
                prompt = prompt + _cbs.context_block(_conversation_id)
            except Exception:
                pass
            try:
                from agent_friday.services import projects as _projs
                prompt = prompt + _projs.context_block(_conversation_id)
            except Exception:
                pass
            try:
                from agent_friday.services import plans as _plans
                prompt = prompt + _plans.context_block(_conversation_id)
            except Exception:
                pass
            # Past outcomes this message is about (services/outcome_memory):
            # wrapped as data, scrubbed for a guarded cloud seat, gated as
            # memory; a turn that carried them is a recall turn.
            try:
                _oc_block, _oc_recalled = _outcome_block_for(provider_name, message, _slicer)
                if _oc_recalled:
                    _note_recall_turn(_session_id, _conversation_id, _OUTCOME_RECALL_WHY)
                prompt = prompt + _oc_block
            except Exception:
                pass
            try:
                # As in /api/chat: memory that could not be read is named (services/recall_health).
                from agent_friday.services import recall_health as _recall_health
                prompt = prompt + _recall_health.context_note()
            except Exception:
                pass
            # Assembled here, not by `_get_friday_system_prompt`: the policy
            # and the override strip are applied here, last.
            return seal_system_prompt(prompt, "/api/chat/send prompt")

        # THE CONVERSATION'S OWN SEAT, ON THE PATH THE UI ACTUALLY USES.
        #
        # `/api/chat` has honoured a per-conversation seat binding for a long
        # time. `/api/chat/send` — which is what index.html posts to, and
        # therefore what every real turn goes through — never read it. So the
        # model picker in the conversation switcher wrote a binding that
        # nothing on the sending path ever looked at: choosing a model for one
        # chat appeared to work, persisted correctly, and changed nothing.
        #
        # Binding one conversation to a local model and another to a cloud
        # model must produce two different answerers. It is the difference between multiple chat windows being a feature and
        # being decoration: two windows are only worth having if they can be
        # two models.
        #
        # Resolved through `effective_seat` so a project's default model
        # reaches the turn. A chat filed under a project and never bound
        # itself has an empty `.seat`, and reading the raw field here would
        # make project defaults decoration in exactly the way unread per-chat
        # bindings would be.
        _conv_seat_model = ''
        try:
            from agent_friday.services import conversations as _cv
            _cs = _cv.effective_seat(_conversation_id)
            if isinstance(_cs, dict):
                _conv_seat_model = (_cs.get('model') or '').strip()
        except Exception as _cse:
            print(f"  [chat/send] could not read the conversation seat: {_cse}")
        # The codebase's routing record wins over the conversation's binding
        # for this turn (salon spec §4.7): big edits to the heavy seat.
        try:
            from agent_friday.services import codebases as _cbs_seat
            _cb_seat = _cbs_seat.seat_for_conversation(_conversation_id, message)
            if _cb_seat and _cb_seat.get('model'):
                _conv_seat_model = str(_cb_seat['model']).strip()
        except Exception:
            pass

        # A conversation bound to a cloud model is the owner's own word for the
        # cloud on this turn; the prediction below and the dispatch both see it.
        try:
            if _conv_seat_model:
                from agent_friday.routing.model_router import get_router as _get_router_cs
                if not _get_router_cs(_load_settings().get('model_routing'))._is_local_choice(
                        _conv_seat_model, ''):
                    _cloud_intent.set_intent('user_explicit', source='chat_seat')
        except Exception:
            pass
        _send_provider = _predict_route_provider(
            keywords=message, workspace=workspace, has_tools=True)
        system_prompt = _sys_for(_send_provider)

        # Anthropic-format message history
        messages = []
        _window = CHAT_HISTORY[_history_start(CHAT_HISTORY):]
        # A turn forget-person took out is replayed only as a placeholder.
        _gone = _forgotten_ids(_window)
        for msg in _window:
            if msg.get('role') == 'system':
                # B2/B5: transparency system lines are never model context.
                continue
            role = 'user' if msg.get('role') == 'user' else 'assistant'
            text = msg.get('text', '')
            if text and _gone and str(msg.get('id')) in _gone:
                messages.append({"role": role, "content": _FORGOTTEN_NOTE})
            elif text:
                if role == 'assistant' and msg.get('library'):
                    _library_cite.remember_library_reply(text)
                if role == 'assistant':
                    text = _with_receipts(text, msg.get('receipts'))
                messages.append({"role": role, "content": text})
        # LIVE STATE IS NEVER ANSWERABLE FROM MEMORY. The transcript above is
        # memory too -- including this assistant's own earlier answers -- so a
        # live-state question carries its live reading here, adjacent to the
        # turn being answered, where nothing sits between them. No-op for
        # every other kind of question. See services/live_state.py.
        try:
            from agent_friday.services import live_state as _live_state
            _final_user = _live_state.annotate_user_turn(message)
        except Exception:
            _final_user = message
        messages.append({"role": "user", "content": _final_user})

        _sess_ctx = {
            "_laya_pilot": _pilot,
            "authenticated": bool(session.get("authenticated")) or not bool(FRIDAY_PASSWORD),
            "interactive_chat": True,                   # a person's chat turn (services/kg_fastpath)
            "conversation_id": _conversation_id,
            "off_record_turn": _turn_off_record,        # household capture (NS-15.8-2)
        }
        # Every metered call in a codebase chat is that codebase's spend, under
        # whose key it runs (salon spec §4.7): the meter reads both from here.
        try:
            from agent_friday.services import codebases as _sess_ctx_cb
            _cb_rec = _sess_ctx_cb.for_conversation(_conversation_id)
            if _cb_rec:
                _sess_ctx['codebase'] = _cb_rec['id']
                _sess_ctx['key_profile'] = _cb_rec.get('key_profile') or 'mine'
        except Exception:
            pass
        # Same ask-first action flow as /api/chat: enforce confirmation and honor
        # a "yes" reply to a question Friday asked on the previous turn.
        _sess_ctx = prepare_confirmation_ctx(_session_id, message, _sess_ctx)
        _confirmed_response = _confirmed_action_response(message, _sess_ctx)
        if _confirmed_response is not None:
            return _confirmed_response
        # Route through the provider-agnostic agent dispatcher rather than the
        # bare Anthropic loop, so this endpoint works on a local/OpenAI setup
        # instead of hard-failing with "ANTHROPIC_API_KEY is not set".
        try:
            from agent_friday.services import attribution as _attr2
            _attr2.reset()
        except Exception:
            _attr2 = None
        try:
            reply, tool_trace = _generate_agent(
                messages, system=system_prompt, temperature=settings.get('temperature'),
                session_ctx=_sess_ctx, workspace=workspace, system_builder=_sys_for,
                conversation_seat=({"model": _conv_seat_model}
                                   if _conv_seat_model else None),
            )
        except _cloud_intent.LocalUnavailable as _lu:
            # A local failure is an offer, never a cloud call (rule 4).
            _pilot_error = True
            _lu_mode = str((settings.get('model_routing') or {}).get('mode') or '')
            _lu_offer = _local_offer.build(_lu, model=_lu.model, mode=_lu_mode)
            return _offer_turn_response(
                message,
                "I could not get an answer out of the local model just now (%s). "
                "Nothing was sent to a cloud model. Try again locally, try a shorter "
                "version, or send this one turn to Claude." % _local_offer.short_reason(_lu),
                _lu_offer, conversation_id=_conversation_id, workspace=workspace,
                model=_lu.model)

        # ── FR-2/A7 on this endpoint too: pseudo-tool-call leaks and
        # unreceipted completion claims are stripped and corrective-retried
        # through the same dispatcher (previously /api/chat/send ran no
        # integrity validation at all). ──
        def _send_redispatch(corrective_note):
            return _generate_agent(
                messages + [{"role": "user", "content": corrective_note}],
                system=system_prompt, temperature=settings.get('temperature'),
                session_ctx=_sess_ctx, workspace=workspace, system_builder=_sys_for,
                # The corrective retry stays on the seat the conversation
                # chose. A retry that silently moves model is how a chat bound
                # to a local seat ends up answered by the cloud halfway
                # through its own turn.
                conversation_seat=({"model": _conv_seat_model}
                                   if _conv_seat_model else None),
            )

        reply, tool_trace, _send_integrity = validate_toolcall_integrity(
            reply, tool_trace, [t['name'] for t in _ag_tools_for_turn(workspace, _conversation_id)],
            redispatch=_send_redispatch,
        )
        if _send_integrity.get('final_leaks') or _send_integrity.get('final_claims'):
            _pilot_error = True
        sources = _send_sources

        # ── B2: seat-change visibility on this endpoint too. ──
        try:
            from agent_friday.services.seat_transparency import (
                effective_seat, observe_seats)
            _seat_events = observe_seats(settings)
            _seat_model, _seat_class = effective_seat(settings)
        except Exception:
            _seat_events, _seat_model, _seat_class = [], '', ''
        # Badge truth: prefer the ACTUAL generator over the configured seat.
        _fallback_chain = []
        _gen = None
        _route_rec_out = None
        try:
            if _attr2 is not None:
                _gen = _attr2.last_generation()
                _fallback_chain = public_result(_attr2.fallback_chain(),
                                                "A model in the fallback chain failed")
                _route_rec_out = _attr2.route_record()
                if _gen and _gen.get('model'):
                    _seat_model = _gen['model']
                    _seat_class = _gen.get('seat') or _seat_class
        except Exception:
            pass

        # ── The seat the user chose vs the seat that answered ──────────────
        #
        # This endpoint backs the "new window" surface (`ConversationWindow` in
        # index.html) and is a SECOND full dispatch path: it had the seat CHANGE
        # feed above but no divergence check, so it could answer from a local
        # model while the reasoning seat held a cloud one and say nothing at
        # all. `_seat_model` is the model that actually generated the
        # reply, so this compares fact against intent rather than two settings.
        _send_seat_notice = None
        try:
            _chosen_send = (_conv_seat_model or '').strip() or None
            if not _chosen_send:
                _cr_send = (settings.get('capability_routing') or {})
                _chosen_send = ((_cr_send.get('reasoning') or {}).get('model')
                                or '').strip() or None
            _send_seat_notice = _seat_divergence_text(
                _chosen_send, _seat_model,
                routing_mode=((settings.get('model_routing') or {}).get('mode')))
            if _send_seat_notice:
                _announce_seat_notice(_conversation_id, _send_seat_notice)
        except Exception as _sne:
            print(f"  [chat/send] seat notice failed: {_sne}")

        # Create persistent message objects
        user_msg = {
            'id': str(uuid.uuid4()),
            'timestamp': datetime.now().isoformat(),
            'role': 'user',
            'text': message,
            'pinned': False,
            'workspace': workspace,
        }
        reply, _lib_flagged = _library_cite.finish(reply, tool_trace, conversation_id=_conversation_id)

        # Decision models, evidence.supports (shadow): does each footnote's passage
        # support its sentence? Read afterwards on the head's own worker; nothing
        # here waits for it or changes. Not for a turn that began off the record.
        _cite_marks = []
        if not _turn_off_record:
            try:
                from agent_friday.services import citation_heads as _cite_head
                _cite_head.shadow_reply(reply, tool_trace, surface="chat_send", start=_cite_start)
            except Exception:
                pass
            # With the citation check ON (build plan F3, Stephen's press only): one line is ADDED when a cited
            # source doesn't seem to say its sentence; the reply's words and footnotes stay as they are.
            try:
                from agent_friday.services import citation_heads as _cite_head
                reply, _cite_marks = _cite_head.annotate(reply, tool_trace)
            except Exception:
                _cite_marks = []
        _lib_turn = _library_cite.turn_used_library(tool_trace, _conversation_id)
        _web_sources = _turn_web_sources(tool_trace, _conversation_id, settings)
        friday_msg = {
            'id': str(uuid.uuid4()),
            'timestamp': datetime.now().isoformat(),
            'role': 'friday',
            'trace_id': _rt_current(),
            'text': reply,
            'pinned': False,
            'sources': sources,
            'model': _seat_model,
            'seat': _seat_class,
            'library': _lib_turn,
        }
        if _web_sources:
            friday_msg['web_sources'] = _web_sources
        if _cite_marks:                                  # the citation check is on and flagged a footnote (F3)
            friday_msg['citation_marks'] = _cite_marks
        if _lib_turn:
            _library_cite.remember_library_reply(reply)
        if _fallback_chain:
            friday_msg['fallback_chain'] = _fallback_chain
        if _route_rec_out:
            friday_msg['route'] = _route_rec_out
        if _send_seat_notice:
            friday_msg['seat_notice'] = _send_seat_notice
        try:
            from agent_friday.services import unfinished_requests as _unfinished
            _note_saved = _unfinished.wrote_note(tool_trace)
        except Exception:
            _note_saved = False
        _receipts_kept = _turn_receipts(_send_integrity.get('turn_trace'), tool_trace)
        if _receipts_kept:
            friday_msg['receipts'] = _receipts_kept
        _persist_turn(_conversation_id, user_msg, friday_msg,
                      meta={'model': _seat_model, 'seat': _seat_class,
                            'note_saved': _note_saved,
                            **({'receipts': _receipts_kept} if _receipts_kept else {}),
                            **({'web_sources': _web_sources} if _web_sources else {})})
        _record_answering(_seat_model, _seat_class, _gen, workspace, _conversation_id,
                          None, {'model': _conv_seat_model} if (_conv_seat_model or '').strip() else None)

        # Prune and save
        cutoff = (datetime.now() - timedelta(days=30)).isoformat()
        CHAT_HISTORY[:] = [m for m in CHAT_HISTORY if m.get('pinned') or m.get('timestamp', '') >= cutoff][-500:]
        _save_chat_history(CHAT_HISTORY)

        # Persistent conversation memory + emotional arc — index this exchange in
        # the background (skip when off-record: the turn's snapshot from its
        # start, NS-15.8-2). Best-effort; never blocks.
        if not _turn_off_record:
            try:
                threading.Thread(
                    target=_index_chat_turn,
                    args=(message, reply, _session_id, user_msg['id'], friday_msg['id'], friday_msg['library']),
                    kwargs={'web_sources': _web_sources, 'turn_key': _turn_id},
                    daemon=True,
                ).start()
            except Exception:
                pass

        return jsonify(public_result({"status": "ok", "user_msg": user_msg, "friday_msg": friday_msg,
                        "sources": sources, "tool_trace": tool_trace,
                        "model": _seat_model, "seat": _seat_class,
                        "seat_events": _seat_events,
                        "seat_notice": _send_seat_notice,
                        "fallback_chain": _fallback_chain,
                        "route": _route_rec_out}, "Couldn't send the message"))
    except Exception as e:
        _pilot_error = True
        from agent_friday.services import provider_fallback as _pf_send
        if isinstance(e, _pf_send.ProviderSwitchWithheld):
            # A6: the cloud provider failed and Friday did not switch on her own.
            # The reply is the offer: what failed, the alternative, two buttons.
            return jsonify({"status": "provider_offer", "error": e.text(),
                            "provider_offer": e.offer()}), 503
        traceback.print_exc()
        return api_error(e, "Couldn't send the message")
    finally:
        _pilot_call(_pilot, "finish", error=_pilot_error,
                    outcome=_sess_ctx.get("_laya_pilot_outcome", "ok"))
        try:
            core.turn_end()
        except Exception:
            pass
        _end_grant_turn(_sess_ctx, locals().get("_session_id"), locals().get("_conversation_id"))


@chat_bp.route('/api/chat/pin/<msg_id>', methods=['POST'])
def chat_pin(msg_id):
    """Toggle pin status on a chat message. Pinned messages are never pruned."""
    for msg in CHAT_HISTORY:
        if msg.get('id') == msg_id:
            msg['pinned'] = not msg.get('pinned', False)
            _save_chat_history(CHAT_HISTORY)
            return jsonify({"status": "ok", "id": msg_id, "pinned": msg['pinned']})
    return jsonify({"status": "error", "message": "Message not found"}), 404


@chat_bp.route('/api/chat/search', methods=['GET'])
def chat_search():
    """Search chat history by text query."""
    query = request.args.get('q', '').lower().strip()
    if not query:
        return jsonify({"status": "ok", "results": [], "count": 0})

    results = [m for m in CHAT_HISTORY if query in m.get('text', '').lower()]
    return jsonify({"status": "ok", "results": results[-50:], "count": len(results)})


@chat_bp.route('/api/chat/clear', methods=['POST'])
def chat_clear():
    """Reset the chat panel's conversation. Pinned messages survive unless
    `pinned=true` is sent in the body. Append-only context log is NOT touched."""
    keep_pinned = True
    try:
        data = request.get_json(silent=True) or {}
        if data.get('include_pinned'):
            keep_pinned = False
    except Exception:
        pass
    before = len(CHAT_HISTORY)
    if keep_pinned:
        CHAT_HISTORY[:] = [m for m in CHAT_HISTORY if m.get('pinned')]
    else:
        CHAT_HISTORY.clear()
    _save_chat_history(CHAT_HISTORY)
    return jsonify({"status": "ok", "removed": before - len(CHAT_HISTORY), "remaining": len(CHAT_HISTORY)})


# ═══════════════════════════════════════════════════════════════
#  PERSISTENT MEMORY & SOURCE PRODUCTION ENDPOINTS
# ═══════════════════════════════════════════════════════════════

@chat_bp.route('/api/memory/search', methods=['POST'])
def memory_search():
    """Semantic search over persistent conversation memory (ChromaDB).

    Body: {query, n?, session_id?, roles?}
    Returns: {status, query, results: [{text, role, timestamp, date,
              session_id, topic_keywords, relevance}], available}
    """
    try:
        data = request.get_json(silent=True) or {}
        query = (data.get('query') or '').strip()
        if not query:
            return jsonify({"status": "error", "error": "query is required",
                            "results": []}), 400
        n = int(data.get('n', 5) or 5)
        session_id = data.get('session_id') or None
        roles = data.get('roles') or None
        mem = _get_conversation_memory()
        results = mem.search(query, n=n, session_id=session_id, roles=roles)
        return jsonify({
            "status": "ok",
            "query": query,
            "results": results,
            "count": len(results),
            "available": mem.available(),
        })
    except Exception as e:
        traceback.print_exc()
        return api_error(e, "Couldn't search memory", key="error", results=[])


@chat_bp.route('/api/sources/dossier/<session_id>', methods=['GET'])
def sources_dossier(session_id):
    """Generate a source sheet for one conversation.

    Walks every Friday turn in the session, then asks Claude to extract each
    factual claim, its source, a confidence level, and a link — rendered as
    branded, exportable markdown. ``session_id`` may be a date (YYYY-MM-DD) or
    the literal 'current' for today's conversation.
    """
    try:
        if session_id in ('current', 'today', ''):
            session_id = _current_session_id()

        # Prefer the persistent memory store (it spans restarts); fall back to
        # the in-process CHAT_HISTORY when memory is unavailable.
        turns = []
        try:
            mem = _get_conversation_memory()
            if mem.available():
                turns = mem.get_session(session_id)
        except Exception:
            turns = []
        if not turns:
            # Fallback: today's CHAT_HISTORY (no session grouping there).
            for m in CHAT_HISTORY:
                if (m.get('timestamp', '')[:10] == session_id):
                    turns.append({
                        "role": 'friday' if m.get('role') == 'friday' else 'user',
                        "text": m.get('text', ''),
                        "timestamp": m.get('timestamp'),
                        "date": m.get('timestamp', '')[:10],
                    })

        friday_turns = [t for t in turns if t.get('role') == 'friday' and t.get('text')]
        if not friday_turns:
            return jsonify({
                "status": "empty",
                "session_id": session_id,
                "markdown": (
                    f"# 📋 Source Dossier — {session_id}\n\n"
                    "_No Friday responses found for this conversation yet._\n"
                ),
            })

        transcript = "\n\n".join(
            f"[{t.get('timestamp') or session_id}] {t.get('text')}"
            for t in friday_turns
        )[:24000]

        dossier_prompt = (
            "Produce a SOURCE DOSSIER for the conversation below. The dossier is "
            "a fact-check sheet: for every verifiable factual claim Friday made, "
            "extract one row.\n\n"
            "Output STRICTLY as branded markdown in this shape:\n\n"
            f"# 📋 Source Dossier — {session_id}\n\n"
            "> Generated by Agent Friday · Source Production System\n\n"
            "| # | Claim | Source | Confidence | Link |\n"
            "|---|-------|--------|------------|------|\n"
            "| 1 | <the claim, one sentence> | <wiki/news/memory/web + name> | "
            "High / Medium / Low | <url or — if none> |\n\n"
            "Then a short '## Notes' section flagging any claim that lacked a "
            "clear source or carried a low-trust warning.\n\n"
            "Rules: include ONLY claims actually present below; do not invent "
            "sources or links; if a claim cited an inline tag like "
            "[wiki:...]/[news:...]/[web:...], use that as the source. If Friday "
            "made no verifiable factual claims, say so plainly.\n\n"
            "=== CONVERSATION (Friday's turns) ===\n"
            f"{transcript}\n"
            "=== END ===\n"
        )

        # Vault-aware system prompt per the all-_call_claude-uses-vault rule.
        #
        # SECURITY: every caller must pass the provider/vault_control params
        # so vault content cannot be assembled into a cloud-bound prompt.
        # Predicting on `dossier_prompt` (the real transcript-bearing
        # content), not the inert 'source dossier' keywords literal used only
        # for context-section selection, mirrors what the real dispatch call
        # below actually routes on.
        system_prompt = _get_friday_system_prompt(
            keywords='source dossier', workspace='chat',
            provider=_predict_route_provider(keywords=dossier_prompt, workspace='chat'),
            vault_control=_get_vault_control() if _vault_local_only() else None)
        markdown = _generate_text(
            [{"role": "user", "content": dossier_prompt}],
            system=system_prompt,
            model=_load_settings().get('subagent_model') or 'claude-sonnet-5',
            workspace='news',
        )
        # Fact-check pass so low-trust news sources in the sheet get flagged too.
        markdown = _factcheck_news_citations(markdown)
        # FR-2: this route offers no tools (pure summarization over past
        # turns), so a leaked CLAUDE_TOOLS name here can only be fabrication,
        # not a real call gone unrendered — no redispatch path exists (there's
        # no tool_trace to retry against), so a leak fails the whole dossier
        # rather than rendering a document that narrates invented tool calls.
        from agent_friday.services.tool_integrity import find_pseudo_toolcalls
        _dossier_leaks = find_pseudo_toolcalls(markdown, [t['name'] for t in CLAUDE_TOOLS])
        if _dossier_leaks:
            print(f"  [INTEGRITY] source dossier draft contained fabricated "
                  f"tool-call syntax {_dossier_leaks} — discarding draft")
            markdown = (
                f"# 📋 Source Dossier — {session_id}\n\n"
                "_Couldn't generate a reliable dossier this time — the draft "
                "referenced tool calls that were never actually executed. "
                "Try again._\n"
            )

        return jsonify({
            "status": "ok",
            "session_id": session_id,
            "claim_turns": len(friday_turns),
            "markdown": markdown,
        })
    except Exception as e:
        traceback.print_exc()
        return api_error(e, "Couldn't load the sources", key="error", session_id=session_id)
