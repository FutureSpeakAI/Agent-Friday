"""
services/model_router.py — EXECUTION LAYER (HOW to execute a model call).

This module executes calls to configured providers:
  • _call_claude     — Anthropic Claude text generation
  • _call_ollama     — Ollama local inference (OpenAI-compatible tool loop)
  • _call_openai     — OpenAI-compatible endpoint (OpenRouter, Together, …)
  • _generate_text   — smart dispatch: provider_family(model) → correct call
  • _generate_agent  — agentic tool loop (tool dispatch, vault gate, PII scrub)

Routing decisions (WHICH provider/model to use) live in:
  routing/model_router.py — get_router(), provider_family(), task_overrides

Canonical import pattern::

    from agent_friday.services.model_router import _generate_text, _generate_agent
    from agent_friday.routing.model_router import get_router, provider_family

provider_family is re-exported from this module for backwards compatibility;
the canonical source is routing/model_router.py.
"""

import os
import io
import json
import functools as _functools
import glob
import subprocess
import base64
import secrets
import sys
import traceback
import contextvars as _contextvars
import uuid
import threading
import asyncio
import re
import html
import calendar
import logging
import time as _time
import hashlib as _hashlib
import hmac as _hmac
import queue as _queue
import difflib as _difflib

_log = logging.getLogger("friday.model_router")
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, date, timedelta
from pathlib import Path
from collections import deque as _deque
from functools import wraps
from flask import (Flask, Blueprint, jsonify, request, send_from_directory,
                   send_file, session, redirect, url_for, Response, stream_with_context)
import agent_friday.core as core
from agent_friday.services.local_only_guard import is_cloud_model_tag as _is_cloud_model_tag
from agent_friday.core import (
    ANTHROPIC_MODEL_DEFAULT,
    FRIDAY_DIR,
    HOME,
    PROCESSES,
    VaultAccessControl,
    VaultAccessDenied,
    WIKI_DIR,
    WIKI_PROFESSIONAL_DIR,
    _VaultTier,
    _load_agent_personality,
    _load_self_knowledge,
    _load_settings,
    _settings_system_prefix,
    get_anthropic_client,
    process_register,
    process_update,
)  # noqa: E501
from agent_friday.services.wiki_engine import (
    wiki_read_text,
    wiki_write_text,
)  # noqa: E501
from agent_friday.services import visible_jobs as _vj
from agent_friday.services.local_scheduler import admitted as _sched_admitted

# Re-export routing helpers so callers can use a single import location.
# Canonical source is routing/model_router.py — import from there when you only
# need routing decisions and want to avoid pulling in the full execution layer.
try:
    from agent_friday.routing.model_router import provider_family  # noqa: F401
except Exception:
    def provider_family(model_id):  # type: ignore[misc]
        return None



class RoutedRefusal(str):
    """Text `_generate_text` returns INSTEAD of generating: the router's
    refusal (vault access with no local model allowed), the demo placeholder.
    It is a str so every caller that shows it keeps working; a caller that
    would treat the reply as model output (a summary) checks `is_refusal`."""


def is_refusal(text) -> bool:
    """True when `text` is a refusal the router returned, not generated text."""
    return isinstance(text, RoutedRefusal)


from agent_friday.services import cloud_intent as _cloud_intent


def _seal_or_block(payload, provider, model=""):
    """Egress-gate wrapper shared by EVERY cloud provider call site (R3).

    Centralizing the wrapper means the fail-closed contract cannot drift between
    the Anthropic and OpenAI-compatible paths again. Semantics:

      • gate raises            → RuntimeError, cloud send BLOCKED (fail-closed)
      • gate import fails      → RuntimeError, cloud send BLOCKED
      • startup self-test (R2) → RuntimeError, cloud routing refused entirely
        failed at boot
      • gate healthy           → returns the sealed payload

    Nothing leaves the device when the gate can't verify it.
    """
    # HARD SPENDING CAP, FIRST. The user-set stopping cap
    # (services/spend_guard) refuses the call here, before any gating work
    # is spent on it. Raises SpendCapReached (a RuntimeError) so every
    # caller's existing blocked-send handling applies unchanged.
    try:
        from agent_friday.services import spend_guard as _sg
    except ImportError:
        _sg = None
    if _sg is not None:
        _sg.check(provider, what=f"{provider} model call", model=model or "")
    # HARD CEILING, BEFORE THE GATE. Caching makes the common
    # case cheap; only a limit makes a catastrophe impossible, and these are
    # different guarantees. This is the one chokepoint every cloud provider
    # already passes through, so it is the only place the ceiling can be
    # enforced once. Raises rather than trimming: a silent trim is how an
    # overrun becomes invisible again.
    try:
        from agent_friday.services import prompt_cache as _pc
        _pc.check_call_size(payload, provider)
    except (ImportError, AttributeError):
        pass
    try:
        from agent_friday.services import sensitivity_classifier as _sc
        _holds_before = _sc.layer3_hold_count()
    except Exception:
        _sc, _holds_before = None, 0
    try:
        from agent_friday.services import egress_gate as _eg
        operational = _eg.gate_operational()
        sealed = (_eg.seal_outbound(payload, provider, model=model or "")
                  if operational else None)
    except Exception as _eg_err:
        _log.error("egress gate error — BLOCKING cloud send (fail-closed): %s", _eg_err)
        raise RuntimeError(
            "Egress gate failed; cloud send blocked to avoid leaking unverified "
            f"content: {_eg_err}"
        ) from _eg_err
    # HELD, NOT REDACTED-AND-SENT. When the only reason content was withheld
    # is that Layer 3 of the classifier is still starting, the send stops
    # here: the user is shown what happened and chooses "send anyway (pattern
    # filters only)" or "wait for the full check" (routes/chat.py). Sending a
    # redacted version instead would answer a question the user never asked.
    if _sc is not None and _sc.layer3_hold_count() > _holds_before:
        raise _sc.PrivacyCheckStarting(_sc.HOLD_NOTICE)
    if not operational:
        _log.error("egress gate failed its startup self-test — BLOCKING cloud send")
        _eg.record_blocked(provider, "the privacy gate failed its startup self-test", model=model or "")
        raise RuntimeError(
            "Egress gate is non-functional (startup self-test failed); cloud "
            "send blocked. Fix the gate (see boot log) or use a local model."
        )
    # Task journal (docs/design/active/task-visibility.md TV4, point=gate):
    # the verdict is already known here — compare what was handed in with
    # what may leave — so it is written down rather than recomputed.
    try:
        from agent_friday.services import task_journal as _tj
        if _tj.current_task():
            _keys = ("system", "messages", "prompt", "context")
            _changed = [k for k in _keys if k in payload and sealed.get(k) != payload.get(k)]
            _tj.decision("gate", "redacted" if _changed else "allowed",
                         reason=(f"egress gate withheld or redacted content in {', '.join(_changed)}"
                                 if _changed else "egress gate passed the payload unchanged"),
                         alternatives=[provider])
    except Exception:
        pass
    # The lattice's vent (avatar-visual-genome.md §13): opened here, where a
    # payload has been sealed for a cloud provider and is about to leave --
    # never on a routing guess, never for a blocked send.
    try:
        from agent_friday.services import presence as _presence
        _presence.emit("egress", "sent", route="cloud", turn=_presence.current_turn())
    except Exception:
        pass
    return sealed


def _call_claude(messages, system=None, model=None, max_tokens=16384, temperature=None,
                 report=None, schema=None):
    """Call Claude with structured messages. Returns the text response.

    report: an optional dict the call fills with "model", the model the
        provider says answered, and "via" when OpenRouter served it. Credit
        (the avatar step's author line) uses what the provider reports, not
        what was asked for.

    messages: list of {"role": "user"|"assistant", "content": "..."}
    system: optional system prompt (string)
    model: override the default model (claude-haiku-4-5-20251001 / claude-sonnet-5 / claude-opus-5)
    temperature: accepted for backward-compat but IGNORED — newer Claude
        models (Opus 5+, Sonnet 5+) reject the deprecated param.
    schema: a JSON schema the reply must match. Sent as structured outputs
        (output_config.format), which the API guarantees; the caller keeps
        its parser as the fallback for a leg that cannot honour it.
    """
    # A local-only run (a scheduled job pinned to the local seat) must not reach
    # a paid provider, even through a fallback leg. This is the last point before
    # the money is spent, and the one place a new fallback path cannot route
    # around.
    try:
        from agent_friday.services.local_only_guard import refuse_if_active
        refuse_if_active("anthropic", str(model or ""))
    except ImportError:
        pass
    # The choke point: a local mode reaches the cloud only with a recorded intent.
    _cloud_intent.require("anthropic", "model call (Claude)", str(model or ""))
    # A scheduled job allowed onto the cloud runs on the model the owner chose
    # for it, whatever the caller or a fallback leg asked for.
    from agent_friday.services.local_only_guard import apply_pin
    model = apply_pin("anthropic", model)
    client = get_anthropic_client()
    if client is None:
        # One key is enough: with only an OpenRouter key, the same Claude
        # model is served through OpenRouter (services/one_key.py). Its own
        # primitive seals the payload through the egress gate.
        from agent_friday.services import one_key as _one_key
        _alt = _one_key.openrouter_instead(
            model or _load_settings().get("orchestrator_model"))
        if _alt:
            if isinstance(report, dict):
                report.update({"model": _alt, "via": "openrouter"})
            return _call_openai(messages, system=system, model=_alt,
                                max_tokens=max_tokens, provider=_one_key.OPENROUTER,
                                schema=schema)[0]
        raise RuntimeError(
            "No cloud AI key is set. Add an Anthropic or an OpenRouter key in "
            "Settings → Connections (one is enough)."
        )
    if model is None:
        # Same law as the dispatch ladders: orchestrator_model can hold a
        # NON-claude id (the llama.cpp brain's alias), and Anthropic 404s on
        # a foreign id. Only claude-ish ids may reach this endpoint.
        _settings = _load_settings()
        model = _claude_safe_model(_settings.get("orchestrator_model"),
                                   _settings) or ANTHROPIC_MODEL_DEFAULT
    # A workspace job's card names the model that is about to answer.
    _vj.note_inference(model, local=False)
    kwargs = {
        "model": model,
        "max_tokens": max_tokens,
        "messages": messages,
    }
    if system:
        kwargs["system"] = system
    if schema is not None:
        # Through extra_body so the installed SDK need not know the field.
        kwargs["extra_body"] = {"output_config": {"format": {
            "type": "json_schema", "schema": schema}}}
    # Ask Claude 5 models for their reasoning summary (see
    # reasoning_trace.anthropic_thinking); older models are left as they were.
    from agent_friday.services import reasoning_trace as _rt
    _thinking_cfg = _rt.anthropic_thinking(model)
    if _thinking_cfg:
        kwargs["thinking"] = _thinking_cfg
    # NOTE: `temperature` is intentionally NOT forwarded. Newer Claude models
    # (Opus 5+, Sonnet 5+) reject the param with a 400 "temperature is
    # deprecated for this model". The param is kept in the signature for
    # backward-compat with callers; the model's default sampling is used.
    if temperature is not None:
        _log.warning(
            "temperature=%.3g silently dropped — model %s does not accept the param; "
            "the model's own default sampling will be used instead",
            temperature, kwargs.get("model", "unknown"),
        )
    # Egress gate: runs after payload assembly, before the HTTP call — via the
    # shared fail-closed wrapper (R3: one enforcement point for all providers).
    kwargs = _seal_or_block(kwargs, "anthropic")
    # Prompt-cache breakpoints, applied last so no gating path can drop them.
    # A wrong breakpoint costs a cache miss, never a wrong answer.
    try:
        from agent_friday.services import prompt_cache as _pc
        kwargs = _pc.apply_anthropic_cache(kwargs)
    except Exception:
        pass
    _t0 = _time.time()
    try:
        resp = client.messages.create(**kwargs)
    except Exception:
        try:
            from agent_friday.services import provider_health as _ph
            _ph.record("anthropic", False,
                       latency_ms=int((_time.time() - _t0) * 1000))
        except Exception:
            pass
        raise
    try:
        from agent_friday.services import provider_health as _ph
        _ph.record("anthropic", True,
                   latency_ms=int((_time.time() - _t0) * 1000), status=200)
    except Exception:
        pass
    # Cost metering (Part D): capture input AND output tokens for this call.
    try:
        from agent_friday.services import cost_meter as _cm
        _cm.meter("anthropic", model, getattr(resp, "usage", None),
                  duration_ms=int((_time.time() - _t0) * 1000), kind="text")
    except Exception:
        pass
    _rt.after_anthropic_response(resp, model=model, seat="cloud",
                                 thinking_requested=bool(_thinking_cfg))
    if isinstance(report, dict):
        report["model"] = getattr(resp, "model", None) or model
    parts = [b.text for b in resp.content if getattr(b, "type", None) == "text"]
    # Badge truth: text-only Claude calls (validator's
    # tools-stripped retry, briefings) attribute like every other primitive.
    try:
        from agent_friday.services import attribution
        attribution.record_generation(model, provider="anthropic",
                                      seat="cloud")
    except Exception:
        pass
    _text = "".join(parts).strip()
    # Provider echo: this is Anthropic's OWN completion, so replaying it
    # back to Anthropic in a later turn's history must not redact it — that
    # would be pure loss of text the provider itself just produced. Registers
    # nothing that did not already leave the device once, in this direction.
    try:
        from agent_friday.services.egress_gate import register_provider_echo
        register_provider_echo(_text, "anthropic")
    except Exception:
        pass
    return _text


def resolve_workspace_temperature(workspace, explicit=None):
    """Resolve the sampling temperature for a workspace (creative pipeline).

    An explicit caller-supplied temperature always wins. Otherwise the value
    comes from settings.workspace_temperatures[<workspace>]; an unknown
    workspace (or a null entry) yields None so the provider's own default is
    used. Providers that reject the param (newer Claude models) ignore it
    regardless — see _call_claude.
    """
    if explicit is not None:
        return explicit
    ws = (workspace or '').strip().lower()
    if not ws:
        return None
    try:
        temps = (_load_settings() or {}).get('workspace_temperatures') or {}
        val = temps.get(ws)
        if val is None:
            return None
        return max(0.0, min(1.0, float(val)))
    except Exception:
        return None


_LOCAL_LEGS = ("local",)
_CLOUD_LEGS = ("cloud", "openai")


def _mode_filtered_attempts(attempts, routing_cfg, *, vault_access=False):
    """Drop the fallback legs the user's routing mode forbids.

    Two ladders in this tree -- `_generate_text` below and
    `services/agent.py::_generate_agent` -- end with the same three lines:

        else:  # cloud / default
            attempts = [('cloud',  _via_claude, routed_model),
                        ('openai', _via_openai, None),
                        ('local',  _via_ollama, None)]

    They carry everything that is not a typed chat turn: briefings, the
    digest, editorial, scheduled work, subagents, every tool-using agentic
    turn. On a fresh install with no Anthropic key the first leg raises
    immediately, the second has no key either, and the third runs a local
    model -- in cloud_only mode, with the same invisibility the chat safety
    net guards against. The router's verdict is correct and the ladder below
    it never asks.

    The mirror holds too: a local route that appends cloud legs lets
    local_only reach Anthropic whenever a local seat has a bad minute --
    the defect chat.py guards under "LOCAL ONLY MEANS LOCAL ONLY".

    THE PRIMARY LEG IS NEVER FILTERED. attempts[0] is the router's actual
    decision, which already honours the mode and already honours an explicit
    local model id ("the user explicitly chose a local brain" --
    `_apply_cloud_provider`). Filtering that would break an explicit choice in
    order to enforce a default, which is the disease rather than the cure.
    What gets filtered is the drift underneath it: the legs nobody chose,
    which exist for resilience and were never told what the user asked for.

    Never returns an empty ladder. A resilience rule that can empty itself
    turns a policy into an outage.
    """
    if not attempts:
        return attempts
    # A local-only run (News routines, podcast scripts) refuses every cloud
    # transport, so its ladder is the local leg alone, whatever the global
    # mode says. Under cloud_only the mode filter would otherwise drop the
    # local leg and the run would refuse its way to "no provider" while the
    # seat sits idle. A cloud-pinned run is not local-only and keeps its ladder.
    try:
        from agent_friday.services import local_only_guard as _guard
        if _guard.is_active() and not _guard.pinned_model():
            local = [a for a in attempts if a[0] in _LOCAL_LEGS]
            if local:
                return local[:1]
    except ImportError:
        pass
    mode = str(((routing_cfg or {}).get("mode") or "")).lower()
    if _cloud_intent.is_local_mode(mode) and not _cloud_intent.opens_cloud(mode):
        # A local mode with no cloud intent: the ladder has no cloud legs at all,
        # the head included. A local failure is a LocalUnavailable the caller
        # turns into an offer or a retry, never a quiet walk to the cloud.
        local = [a for a in attempts if a[0] in _LOCAL_LEGS]
        if not local:
            raise _cloud_intent.LocalUnavailable(
                "no local model was lined up for this call", mode=mode)
        return local[:1]
    if mode in ("cloud_only", "cloud_preferred"):
        banned = _LOCAL_LEGS
    elif mode == "local_only":
        banned = _CLOUD_LEGS
    else:
        return attempts
    head, tail = attempts[:1], attempts[1:]
    return head + [a for a in tail if a[0] not in banned]


def _health_order(attempts, routed_provider_name=None, mode=None):
    """Stable-sort a provider-attempt ladder so 'down' providers go last.

    In a local mode the demotion stays inside a leg's own class: an open local
    breaker never puts a cloud leg ahead of a local one. The answer to a down
    local seat is a local retry or an offer, not the cloud first.

    `attempts` is [(name, fn, model), …] where name ∈ {cloud, openai, local}.
    Health is measured per REGISTRY provider (provider_health.record from every
    adapter call); the family names map to their registry providers here. Only
    a hard 'down' (open circuit breaker) demotes an attempt — 'degraded' and
    'unknown' keep their position, so cold starts and mild blips never shuffle
    the user's configured preference order.
    """
    try:
        from agent_friday.services import provider_health as _ph
        fam_to_registry = {'cloud': 'anthropic', 'local': 'ollama-local',
                           'openai': routed_provider_name or 'openai'}

        def _down(attempt):
            reg_name = fam_to_registry.get(attempt[0], attempt[0])
            try:
                return 1 if _ph.availability(reg_name) == 'down' else 0
            except Exception:
                return 0
        if mode is None:
            mode = _cloud_intent.routing_mode()
        if _cloud_intent.is_local_mode(mode):
            local = [a for a in attempts if a[0] in _LOCAL_LEGS]
            cloud = [a for a in attempts if a[0] not in _LOCAL_LEGS]
            if attempts and attempts[0][0] in _LOCAL_LEGS:
                return sorted(local, key=_down) + sorted(cloud, key=_down)
            return sorted(cloud, key=_down) + sorted(local, key=_down)
        return sorted(attempts, key=_down)  # stable: preserves order within tiers
    except Exception:
        return attempts


def _claude_safe_model(candidate, settings):
    """A model id it is SAFE to send to the Anthropic API — never a local or
    OpenAI-compatible id.

    The escalation ladder's cloud fallback leg must not resurrect the
    caller's LOCAL model id: Anthropic 404s on model="gemma4:e4b", and a
    scheduled job that hits it fails on every run. A foreign id translates to the configured
    cloud model (model_routing.default_cloud_model, then orchestrator_model
    when claude-ish, then the shipped default); a claude-ish candidate passes
    through unchanged; None means "let the primitive use its own default".
    """
    if candidate and str(candidate).startswith('claude'):
        return candidate
    routing_cfg = (settings or {}).get('model_routing') or {}
    for fallback in (routing_cfg.get('default_cloud_model'),
                     (settings or {}).get('orchestrator_model')):
        if fallback and str(fallback).startswith('claude'):
            return fallback
    return None  # primitive's own configured default (ANTHROPIC_MODEL_DEFAULT)


def _schema_refused(exc) -> bool:
    """An error that says the provider would not take the response schema."""
    if getattr(exc, "status_code", None) not in (None, 400, 422):
        return False
    text = str(exc).lower()
    return any(k in text for k in ("output_config", "response_format", "json_schema",
                                   "schema", "format", "400", "422"))


def _no_route_must_stay_local(messages, routing_cfg) -> bool:
    """When the router raised, is the request still bound to this machine?

    A router that cannot answer must not become a way around local_only or the
    vault. local_only mode keeps its promise outright. With vault gating on, the
    request is classified here; if even that cannot be done, fail closed, as
    privacy.vault_policy does for every failure path.
    """
    if str((routing_cfg or {}).get("mode") or "").lower() == "local_only":
        return True
    _mode = str((routing_cfg or {}).get("mode") or "").lower()
    if _cloud_intent.is_local_mode(_mode) and not _cloud_intent.opens_cloud(_mode):
        return True
    try:
        if not _vault_local_only():
            return False
    except Exception:
        return True
    try:
        from agent_friday.routing.model_router import get_router
        return bool(get_router(routing_cfg).needs_vault_access(messages, {}))
    except Exception:
        return True


def _generate_text_untraced(messages, system=None, model=None, max_tokens=16384,
                   temperature=None, orb_label=None, workspace=None,
                   system_builder=None, schema=None):
    """Single-shot text generation via the user's CONFIGURED provider.

    Briefings, the front page, and editorials are not chat, but they should run
    on whatever provider the user actually uses — Ollama (local), an
    OpenAI-compatible cloud endpoint, or Anthropic — exactly like the chat path
    does via the model router. Calling _call_claude() directly made these
    features hard-fail with "ANTHROPIC_API_KEY is not set" whenever the user ran
    Friday on Ollama or OpenAI, even though chat worked fine (chat consults the
    router; these endpoints did not). This consults the SAME router and
    dispatches to the SAME _call_* primitives the chat path uses (minus the tool
    loop). It tries the routed provider first, then falls back through every
    other provider, so generation never hard-fails while any provider is up.

    system_builder: optional `callable(provider_name) -> str | None`. Many
    callers predict a SINGLE provider up front (`_predict_route_provider`) to
    decide how much vault TIER content the system prompt may carry, then hand
    a prompt baked for that one provider in here. But this function's OWN
    fallback ladder (below) can land the request on a DIFFERENT provider than
    predicted when the first leg fails operationally — and a prompt gated for
    'local' (full TIER_2/3 content) reused verbatim on a 'cloud' leg leaks
    that content with no re-gating. When `system_builder` is given, each leg calls it
    with ITS OWN provider name and uses the result instead of the static
    `system` string, so the prompt is always gated for the provider actually
    about to see it. A builder that raises is treated as "no system prompt"
    for that leg (fail closed) rather than falling back to `system`, which
    may have been gated for a different, less restrictive provider. Omit it
    (the default) to keep the previous single-prompt behavior unchanged.

    schema: a JSON schema the reply must match. Each leg sends it the way its
    provider enforces it (Claude structured outputs, llama-server / OpenAI
    json_schema, Ollama format); a leg that refuses it is retried once
    without it, so the caller's own parser remains the fallback.

    Returns the response text.
    """
    # Stop everything: no model call starts while stopped (services/global_stop).
    from agent_friday.services import global_stop as _global_stop
    _global_stop.raise_if_stopped("a model call")
    # Callers pass either a structured message list or a bare prompt string.
    # Normalize here — a string used to crash the router consult ('str' object
    # has no attribute 'get'), silently pinning those calls to the cloud
    # default and then failing every provider primitive the same way.
    if isinstance(messages, str):
        messages = [{"role": "user", "content": messages}]

    # Per-workspace temperature profile: when the caller didn't pin a
    # temperature, derive one from the active workspace (Studio≈0.75,
    # Research≈0.25, …). Honored by the Ollama/OpenAI primitives; Claude ignores.
    temperature = resolve_workspace_temperature(workspace, temperature)

    # Demo mode: no provider configured → return a labelled placeholder instead of
    # hard-failing every provider primitive below.
    try:
        from agent_friday.services.demo_mode import is_demo, demo_response
        if is_demo():
            return RoutedRefusal(demo_response('generic'))
    except Exception:
        pass

    settings = _load_settings()
    routing_cfg = settings.get('model_routing') or {}
    provider, routed_model, routed_provider_name = 'cloud', model, None
    try:
        from agent_friday.routing.model_router import get_router
        route = get_router(routing_cfg).route(messages, task_context={
            "has_tools": False,
            "workspace": workspace or '',
            "cloud_model": model or settings.get('orchestrator_model') or ANTHROPIC_MODEL_DEFAULT,
        })
        provider = route.get('provider', 'cloud')
        routed_model = route.get('model') or model
        routed_provider_name = route.get('provider_name')
    except Exception as _re:
        print(f"  [GEN] routing failed, defaulting to cloud: {_re}")
        route = {}
    # The router's verdict, for the task card of the job this call belongs to
    # (a no-op outside one). Raises JobCancelled when the card's Stop was used.
    _vj.note_route(provider, routed_model,
                   str(route.get("reason") or route.get("why") or "") or None)

    # Honor the router's verdicts BEFORE any provider sees the request --
    # the exact two lines _generate_agent already has (services/agent.py)
    # and this sibling never did. refuse=True means vault access was
    # required and the configured fallback is deny/warn -- no model call is
    # permitted at all. Without this, a vault-forced local route whose local
    # leg failed fell through to the unconditional cloud/openai fallback
    # legs below, silently defeating vault_cloud_fallback's "deny"/"warn"
    # contract for every one of this function's many callers (briefings,
    # digests, KG summarization, calendar/message drafting, wiki bootstrap).
    if route.get('implied_intent') and not _cloud_intent.current():
        _cloud_intent.set_intent(route['implied_intent'], source='task_override')
    if route.get('local_unavailable'):
        raise _cloud_intent.LocalUnavailable(
            "no local model is serving", purpose="text",
            mode=str(routing_cfg.get('mode') or ''))
    if route.get('refuse'):
        return RoutedRefusal(
            route.get('warning')
            or "This request needs vault access, which requires a local "
               "model. Load one in Settings → Models (or adjust "
               "model_routing.vault_cloud_fallback), then retry.")
    vault_access = bool(route.get('vault_access'))

    # Re-gate the system prompt per LEG, not once for the predicted
    # provider — see the `system_builder` docstring above. Without a builder,
    # every leg gets the same static `system` (unchanged legacy behavior).
    def _system_for(provider_name):
        if system_builder is None:
            return system
        try:
            return system_builder(provider_name)
        except Exception:
            return None

    # Provider primitives. The routed provider is tried first with the
    # router-chosen model; fallbacks use each provider's OWN configured default
    # (model=None) so a cloud model id never leaks into a local/OpenAI call.
    def _via_claude(use_model, _schema=None):
        # Mirror the chat path exactly: same shared client, same primitive.
        if get_anthropic_client() is None:
            raise RuntimeError("Anthropic client unavailable (no key in env or settings)")
        return _call_claude(messages, system=_system_for('cloud'),
                            model=_claude_safe_model(use_model or model, settings),
                            max_tokens=max_tokens, temperature=temperature,
                            **({"schema": _schema} if _schema is not None else {}))

    def _via_openai(use_model, _schema=None):
        # The routed model rides its RESOLVED provider (openrouter/groq/…);
        # the fallback attempt (use_model=None) keeps the legacy single-slot.
        return _call_openai(messages, system=_system_for('openai'), model=use_model,
                            max_tokens=max_tokens, temperature=temperature,
                            orb_label=orb_label,
                            provider=routed_provider_name if use_model else None,
                            **({"schema": _schema} if _schema is not None else {}))[0]

    def _via_ollama(use_model, _schema=None):
        return _call_ollama(messages, system=_system_for('local'), model=use_model,
                            max_tokens=max_tokens, temperature=temperature,
                            orb_label=orb_label,
                            **({"schema": _schema} if _schema is not None else {}))[0]

    # Try the routed provider first, then fall back through the others. This
    # guarantees that if ANY provider the chat path can reach is up, generation
    # succeeds — so non-chat features (briefing, digest, editorial) never
    # hard-fail with "ANTHROPIC_API_KEY is not set" while chat works on a
    # different provider, regardless of how the router classifies the task.
    if provider == 'local':
        attempts = [('local', _via_ollama, routed_model)]
        # A vault-forced local route must NEVER retry on a cloud provider:
        # the messages were assembled for a local model and may carry
        # TIER_2/TIER_3 content -- the same guard _generate_agent already
        # has. Anything else keeps the resilience chain.
        if not vault_access:
            attempts += [('cloud', _via_claude, None),
                         ('openai', _via_openai, None)]
    elif provider == 'openai':
        attempts = [('openai', _via_openai, routed_model),
                    ('cloud', _via_claude, None),
                    ('local', _via_ollama, None)]
    else:  # cloud / default
        attempts = [('cloud', _via_claude, routed_model),
                    ('openai', _via_openai, None),
                    ('local', _via_ollama, None)]

    # Health-aware ordering: a provider whose circuit breaker is open ('down',
    # 5 consecutive failures within cooldown) moves to the END of the ladder —
    # still tried as a last resort (a desktop agent should limp, not refuse),
    # but healthy providers get the request first.
    # The mode the user chose outranks the resilience ladder.
    attempts = _mode_filtered_attempts(attempts, routing_cfg, vault_access=vault_access)
    # A6: no silent move from one cloud provider to another. Applied before the
    # health ordering, so a provider marked down cannot be skipped for another
    # cloud provider the owner did not allow either (services/provider_fallback).
    from agent_friday.services import provider_fallback as _pf
    attempts, _pf_withheld = _pf.filter_ladder(attempts, routing_cfg)
    _pf_watch = _pf.LadderWatch(_pf_withheld, routing_cfg)
    _pf_before = list(attempts)
    attempts = _health_order(attempts, routed_provider_name)
    _pf_watch.reordered(_pf_before, attempts)

    errors = []
    for name, fn, use_model in attempts:
        _leg = f"{name} ({use_model})" if use_model else name
        _vj.note_leg(name, use_model)
        try:
            try:
                text = fn(use_model, schema) if schema is not None else fn(use_model)
            except Exception as _se:
                if schema is None or not _schema_refused(_se):
                    raise
                # This leg cannot enforce the schema; the caller's parser can.
                _log.warning("%s refused the response schema (%s); retrying without it",
                             _leg, _se)
                text = fn(use_model)
            if text and text.strip():
                if name != "cloud":
                    # The Anthropic leg records its own call; a local or
                    # OpenAI-compatible answer is a model call too, even with
                    # no visible thinking, so the trace is never blank.
                    try:
                        from agent_friday.services import reasoning_trace as _rt_mc
                        _rt_mc.model_call(use_model or name, provider=name,
                                          seat="local" if name == "local" else "cloud")
                    except Exception:
                        pass
                _vj.note_done(name, use_model)
                _pf_watch.leg_succeeded(name)
                return text
            errors.append(f"{_leg}: empty response")
            _pf_watch.leg_failed(name, "empty response")
        except Exception as e:
            if type(e).__name__ == "JobCancelled":
                # A job stopped from its card or the Local AI queue stops; it
                # does not fall through to another provider.
                raise
            from agent_friday.user_errors import ExceptionText
            errors.append(ExceptionText(f"{_leg}: {e}"))
            _vj.note_failed_leg(name, use_model, e)
            _pf_watch.leg_failed(name, e)
        try:
            from agent_friday.services import attribution
            attribution.note_fallback(errors[-1])
        except Exception:
            pass
    # A cloud provider failed and the move to another one was withheld: say so
    # with the offer (ProviderSwitchWithheld), not as a generic failure.
    _pf_watch.exhausted()
    _exhausted = (
        "No model provider could generate text (tried "
        + "; ".join(errors[-3:]) + "). Add one cloud key, Anthropic or "
        "OpenRouter, in Settings → Connections (one is enough), configure "
        "an OpenAI-compatible endpoint in Settings, or run a local model.")
    # A caller may catch this and return; the trace still says why.
    try:
        from agent_friday.services import reasoning_trace as _rt_ex
        _rt_ex.set_reason(_exhausted)
    except Exception:
        pass
    # A local mode with no cloud intent: the failure is typed, and the caller
    # turns it into an offer or a retry. Nothing was sent to a cloud model.
    _mode_now = str(routing_cfg.get('mode') or '').lower()
    if _cloud_intent.is_local_mode(_mode_now) and not _cloud_intent.opens_cloud(_mode_now):
        raise _cloud_intent.LocalUnavailable(
            "; ".join(str(e) for e in errors[-2:]) or "no reply",
            purpose="text", model=str(routed_model or ''), mode=_mode_now)
    raise RuntimeError(_exhausted)

# Keeps its own name and docstring; __wrapped__ carries the real signature.
@_functools.wraps(_generate_text_untraced, assigned=("__module__", "__annotations__"))
def _generate_text(*args, **kwargs):
    """`_generate_text_untraced` under a reasoning trace.

    Runs inside the caller's trace when there is one (a chat turn, a
    subagent, a scheduled job); otherwise opens a background trace named
    after the orb label, so a briefing or Front Page run that nothing else
    wraps still has its reasoning captured and archived.
    """
    from agent_friday.services import reasoning_trace as _rt_scope
    _label = kwargs.get("orb_label") or kwargs.get("workspace") or "Background model call"
    with _cloud_intent.preserve_scope(), _rt_scope.scope("background", str(_label)):
        return _generate_text_untraced(*args, **kwargs)


_seat_logger = logging.getLogger("friday.model_seat_gate")


def _plan_num_ctx(model):
    """Context the residency plan specifies for `model`. Never the daemon
    default — that default is what this exists to correct."""
    try:
        from agent_friday.services.residency_policy import num_ctx_for_model
        return num_ctx_for_model(model)
    except Exception:
        return None


def _trace_outgoing(where, pname, model, payload, extra=None):
    """Write the SHAPE of an outgoing request to a file, once per call.

    Friday's stdout goes to DEVNULL under the tray, so a `print` here is a
    diagnosis nobody can make. This is the only way to answer "did that turn
    actually carry tools" by observation instead of by reading the code.
    """
    try:
        import json as _j, os as _os, time as _t
        d = _os.path.expanduser("~/.friday/runtime")
        _os.makedirs(d, exist_ok=True)
        row = {
            "ts": _t.time(), "where": where, "provider": pname, "model": model,
            "n_tools": len(payload.get("tools") or []),
            "tool_choice": payload.get("tool_choice"),
            "n_messages": len(payload.get("messages") or []),
            "prompt_chars": sum(len(m.get("content") or "")
                                for m in (payload.get("messages") or [])
                                if isinstance(m.get("content"), str)),
            "keys": sorted(payload.keys()),
        }
        if extra:
            row.update(extra)
        with io.open(_os.path.join(d, "payload_trace.jsonl"), "a",
                     encoding="utf-8") as f:
            f.write(_j.dumps(row) + "\n")
    except Exception:
        pass


from agent_friday.services import turn_budget as _tbud


_LOCAL_QUEUE_FAULT_LOGGED = []


def _local_queue_checkpoint(model):
    """The Local AI queue's choke point (services/background_gate), failing
    OPEN: a fault in the queue itself is logged once and the request goes
    ahead as it did before the queue existed. A cancellation from the queue
    is not a fault; it stops the job."""
    from agent_friday.services import background_gate as _bg
    try:
        _bg.before_local_model_call(model)
    except _bg.JobCancelled:
        raise
    except Exception as e:  # noqa: BLE001
        if not _LOCAL_QUEUE_FAULT_LOGGED:
            _LOCAL_QUEUE_FAULT_LOGGED.append(True)
            logging.getLogger("friday.local_queue").warning(
                "Local AI queue check failed; the request goes ahead: %s: %s",
                type(e).__name__, e)


def _served_ctx(model):
    """The window the running seat will actually accept.

    `_plan_num_ctx` returns the residency PLAN, which is measurably above what
    llama-server serves -- 65,536 planned against 49,152 served for bonsai2 on
    this machine. Sizing an output budget against the plan leaves less room for
    the prompt than the arithmetic suggests, which is how a long tool
    conversation walks into the end of its own context.
    """
    try:
        from agent_friday.services.model_catalog import context_window_for
        served = context_window_for(model)
        if served:
            return int(served)
    except Exception:
        pass
    return _plan_num_ctx(model)


@_sched_admitted("model_router.ollama", model_fallback=lambda: (
    (_load_settings().get('model_routing') or {}).get('local_model')))
def _call_ollama(messages, system=None, model=None, max_tokens=None,
                 # An orb's icon should say what the WORK is, not what
                 # transport carried it. A house default here makes every
                 # Ollama-path orb wear one, and the scene appends a second
                 # house to the label. Local is the normal case; marking it
                 # marks everything.
                 temperature=None, orb_label=None, orb_icon='⚡',
                 tools=None, pii_lookup=None, session_ctx=None,
                 max_iters=None,
                 catalogue_all=None, provider=None, schema=None):
    """Call a local Ollama model. Returns (text, tool_trace).

    `schema` (single-shot calls only): a JSON schema the reply must match,
    enforced by the seat's grammar (llama-server json_schema, Ollama format).

    `catalogue_all` is the FULL tool registry when `tools` is only a catalogue
    (services/tool_catalogue.py). The loop needs it to satisfy `load_tools`.
    None means progressive disclosure is off and nothing here changes.

    An explicit `provider` descriptor pins the assigned local endpoint. It
    bypasses model-name discovery, which may find a different provider offering
    the same model. Omitting it retains ordinary local seat discovery.

    When ``tools`` (the unified CLAUDE_TOOLS list) is supplied, runs a FULL
    agentic tool loop via Ollama's native OpenAI-compatible tool calling — the
    SAME shared loop (_oai_agentic_loop), unified tool registry, zero-trust
    vault gate and _execute_tool governance as the cloud OpenAI path. Local
    models (gemma4 etc.) can therefore navigate the UI, open files/apps, spawn
    tasks, search the wiki/news, and write documents, exactly like the cloud
    agent. Without ``tools`` it stays single-shot text (briefings, front page,
    trajectory compression) and returns (text, []).
    """
    from agent_friday.routing.ollama_manager import get_manager, OllamaManager
    # _oai_agentic_loop lives in services/agent.py — an upper layer of the
    # import chain — so it is NOT in this module's globals. Import lazily at
    # call time (agent.py is fully initialised by the first request); a
    # module-level import here would be circular.
    from agent_friday.services.agent import _oai_agentic_loop

    settings = _load_settings()
    routing_cfg = settings.get('model_routing') or {}
    pinned = None
    pinned_adapter = None
    if provider is not None:
        from agent_friday.routing.provider_descriptors import adapter_of
        from agent_friday.services.seat_policy import is_local_descriptor
        from agent_friday.services.provider_registry import get_provider_registry
        pinned = (provider if isinstance(provider, dict) else
                  get_provider_registry().get_provider(str(provider)))
        if not pinned or not is_local_descriptor(pinned):
            raise RuntimeError("The assigned provider is not verified as local")
        if not pinned.get("enabled", True):
            raise RuntimeError("The assigned local provider is disabled")
        pinned_adapter = adapter_of(pinned)
        if pinned_adapter not in ("ollama", "openai-compatible"):
            raise RuntimeError("The assigned provider cannot run a text model")
    if pinned_adapter == "ollama":
        base_url = str(pinned.get("base_url") or "").strip()
        if not base_url:
            raise RuntimeError("The assigned Ollama provider has no endpoint")
        # The default manager is a singleton: passing another URL to
        # get_manager would keep using whichever daemon was selected first.
        ollama = OllamaManager(base_url)
    elif pinned_adapter == "openai-compatible":
        ollama = None
    else:
        ollama = get_manager(routing_cfg.get('ollama_url', 'http://localhost:11434'))

    # Resolve the model: explicit arg → configured default → leave to Ollama.
    # (The daemon-availability check moved BELOW the seat gate + descriptor
    # dispatch: a brain served by llama-server must not require the Ollama
    # daemon to be up, and the seat gate must run for it either way.)
    if not model:
        model = ((pinned.get("models") or [None])[0] if pinned else
                 routing_cfg.get('local_model') or model)
        if pinned and not model:
            raise RuntimeError("The assigned local provider has no model")

    # A step the owner asks to think deeply about goes to the plan's leased
    # deep-thinking model for this one call, and FridayWeaver is put back when
    # it ends (the lease below; services/heavy_turn.deep_step_model says when).
    # Decided BEFORE the local-only guards, so they judge the model that will
    # answer, and also the one a refused lease falls back to.
    from agent_friday.services import heavy_turn as _heavy
    _asked_model = model
    _deep = _heavy.deep_step_model(messages, model, pinned=pinned is not None)
    if _deep:
        model = _deep

    # An Ollama "-cloud" tag is relayed to ollama.com by the local daemon: a
    # cloud call, refused inside a local-only run before anything is sent.
    from agent_friday.services.local_only_guard import refuse_if_active as _refuse_cloud
    from agent_friday.services.local_only_guard import (
        CloudRefused as _CloudRefused, routing_mode as _routing_mode)
    for _m in dict.fromkeys((model, _asked_model)):
        _refuse_cloud(pinned or "ollama-local", str(_m or ""))
        # The owner's global Local only mode holds for a cloud-relayed tag too.
        if _is_cloud_model_tag(str(_m or "")) and _routing_mode() == "local_only":
            raise _CloudRefused(
                "routing mode is local_only, so it will not call the "
                "cloud-relayed model %s" % _m)

    # There is deliberately NO seat gate here. A gate that re-checks every
    # tool-using dispatch and, on a red/ungated model, silently substitutes a
    # different one or strips tools for the turn means a user can bind a model
    # and still not be served by it.
    #
    # Maintainer ruling: gating a user-selected model behind a homegrown eval
    # is not standard practice, and a model that isn't emitting tool calls is
    # a prompting/template problem, not a defect. The same models scored 1/10
    # and 0/10 under a broken harness and 10/10 once it was fixed.
    #
    # What replaces it is nothing at dispatch time. The model the user bound is
    # the model that serves. Fabrication is caught where it actually happens —
    # tool_integrity.find_pseudo_toolcalls already flags a reply that names
    # tools it never called — and the badge keeps naming whoever answered.
    _seat_notice = None

    # Bounded deliberation for a thinking seat. Attached here rather than in
    # the chat route because this is the one place both local transports pass
    # through -- the Ollama path below and the llama-server forward -- and it
    # must not reach a cloud seat, which has its own habits and its own prompt.
    if _tbud.looks_like_reasoning_model(model or ""):
        _seat_notice = ((_seat_notice + "\n\n") if _seat_notice else "") \
            + _tbud.DELIBERATION_NUDGE

    # ── Descriptor-aware local dispatch, AFTER the seat gate. A
    # model declared by an enabled OpenAI-compatible LOCAL descriptor (the
    # llama.cpp brain — classification "local", base_url :8081/v1) routes
    # provider='local' but is not an Ollama tag; the daemon can never serve
    # it. Delegate to _call_openai against the descriptor's own endpoint:
    # same tool loop, same governance, still on-device — and the gate above
    # has already ruled on this exact id. ──
    # Deep thinking on a model the plan LEASES has no server until the turn
    # takes the arbiter's heavy_turn lease (parks FridayWeaver, loads it,
    # restores FridayWeaver after). services/heavy_turn.py says why.
    try:
        _heavy_lease = _heavy.take_if_needed(model) if (model and pinned is None) else None
    except _heavy.HeavyTurnUnavailable as _no_deep:
        if not _deep:
            raise
        # The owner asked for a deep step and the deep model cannot start: the
        # step stays on FridayWeaver, which is told why so the answer can say so.
        model, _deep, _heavy_lease = _asked_model, None, None
        _seat_notice = (_tbud.DELIBERATION_NUDGE
                        if _tbud.looks_like_reasoning_model(model or "") else None)
        system = ((system or "") + "\n\n[DEEP THINKING UNAVAILABLE] The owner asked for "
                  "deep thinking, but it could not start: %s Answer yourself, and say in "
                  "one sentence that the deep-thinking model could not start." % _no_deep)
    if _deep:
        orb_label = _heavy.handoff_label(_deep)
        print("  [deep-step] the owner asked for deep thinking: %s answers this step, "
              "%s is back after" % (_deep, _asked_model), flush=True)
    try:
        if model:
            _oai_local = pinned if pinned_adapter == "openai-compatible" else None
            # The Arbiter is asked FIRST, because it is the only authority that
            # knows a seat's live port. Once a model's GGUF is extracted and the
            # Arbiter runs it as an owned process, the Ollama daemon no longer has
            # it — and dispatch that still asks :11434 finds nothing and falls
            # through to the cloud. Measured on the reference machine: with the
            # brain resident but unreachable, an ordinary turn took 2m05s in the
            # cloud against 16s locally. A registered descriptor cannot cover this: the port is
            # assigned at process start, so anything static would be stale.
            try:
                if pinned is None:
                    from agent_friday.services.residency_arbiter import owned_provider
                    _oai_local = owned_provider(model)
            except Exception:
                _oai_local = None
            try:
                if pinned is None and _oai_local is None:
                    from agent_friday.services.model_seat_gate import (
                        _local_openai_descriptor)
                    _oai_local = _local_openai_descriptor(model)
            except Exception:
                _oai_local = None
            if _oai_local is not None:
                _sys = system
                if _seat_notice:
                    _sys = (system or '') + '\n\n' + _seat_notice
                return _call_openai(
                    messages, system=_sys, model=model, max_tokens=max_tokens,
                    temperature=temperature,
                    orb_label=orb_label or "Local brain…", orb_icon='🧠',
                    tools=tools, pii_lookup=pii_lookup, session_ctx=session_ctx,
                    provider=_oai_local, max_iters=max_iters,
                    pin_provider_endpoint=pinned is not None,
                    # A llama-server seat is served through the OpenAI dialect, so
                    # this forward is the REAL local path. Dropping catalogue_all
                    # here left `load_tools` with an empty registry and every name
                    # answered "No such tool", with the model correctly told
                    # browse_web did not exist.
                    catalogue_all=catalogue_all,
                    schema=schema,
                )
    finally:
        _heavy.give_back(_heavy_lease)

    if not ollama.is_available():
        raise RuntimeError("Ollama is not running at " + ollama.base_url)

    orb_id = f"local-{uuid.uuid4().hex[:8]}"
    try:
        process_register(
            orb_id, name="Local Inference",
            label=orb_label or "Local inference…",
            category="monitoring", icon=orb_icon, steps=[],
            model=model,
            # B3: correlate this orb with the spawning background task (if any)
            # so /api/tasks/<orb-pid> can follow the link, exactly like the
            # cloud agent orb.
            task_id=(session_ctx or {}).get("task_id"),
        )
    except Exception:
        orb_id = None

    def _orb(**kw):
        if orb_id:
            try:
                process_update(orb_id, **kw)
            except Exception:
                pass

    # Convert the unified Anthropic tool registry → OpenAI function schema once.
    #
    # A failure here USED to be swallowed into `oai_tools = None`, which does
    # not raise, does not log, and does not change anything the user can see --
    # it just sends the turn with no `tools` key at all. The seat then answers
    # a request for action with a description of the action, which is
    # indistinguishable from the model lying. That is the same defect as a
    # voice surface that was never handed its declarations, arriving by a
    # different route, so it must be as loud as any other missing capability.
    oai_tools = None
    # Answer from the results, and have read_skill when a skill matched
    # (services/local_grounding). This is the path FridayWeaver's own turns
    # take; _call_openai's local branch does the same.
    if tools:
        try:
            from agent_friday.services import local_grounding as _lg
            system, tools = _lg.prepare(system, tools, messages)
        except Exception:
            _log.exception("local grounding note was not added")
    if tools:
        try:
            from agent_friday.routing.model_router import anthropic_to_openai_tools
            oai_tools = anthropic_to_openai_tools(tools)
        except Exception as _cte:
            oai_tools = None
            _log.error("LOCAL seat %s: could not convert %d tool schema(s) to "
                       "OpenAI shape (%s) - THIS TURN RUNS TOOL-FREE and the "
                       "model will describe actions it cannot take",
                       model, len(tools or []), _cte, exc_info=True)
        else:
            if tools and not oai_tools:
                _log.error("LOCAL seat %s: tool conversion returned nothing "
                           "from %d registry entries - THIS TURN RUNS "
                           "TOOL-FREE", model, len(tools))

    try:
        convo = []
        if system:
            convo.append({"role": "system", "content": system})
        if _seat_notice:
            convo.append({"role": "system", "content": _seat_notice})
        for m in messages:
            content = m.get("content", "")
            if isinstance(content, str):
                convo.append({"role": m.get("role", "user"), "content": content})

        def _send(_convo, _oai_tools, **_over):
            """`_over` carries a per-ROUND override.

            The loop needs it to re-issue an exhausted round with a bigger
            allowance and the thinking turned off. Without it the retry would
            repeat the call that just failed, which is what turned a 19-minute
            turn into no answer at all.
            """
            # The Local AI queue's choke point (services/background_gate),
            # as on the llama-server path in _call_openai.
            _local_queue_checkpoint(model)
            _t0 = _time.time()
            _mt = int(_over.get("max_tokens") or max_tokens or 0) or None
            _think = False if _over.get("no_reasoning") else None
            try:
                # Apply the PLAN's context on every dispatch, not only when
                # the Arbiter loads a seat at boot. Without this the first
                # chat request reloads the model at Ollama's default and the
                # placement is lost — measured: gemma4:12b at 262144 with 71%
                # on the CPU, minutes after booting to a plan saying 32768.
                # A COLD model has to be loaded before it can answer, and the
                # default 120s does not cover that: qwen3.5:9b is 6.6 GB, and
                # on a card already under pressure the load alone can outlast
                # the timeout. The turn then fails and falls back to the
                # cloud, which the user experiences as "I switched models and
                # nothing changed": a local seat chosen, honoured by the
                # router, and answered by the cloud anyway.
                #
                # The wake estimate already exists in pause_forecast, computed
                # from the artifact size, so use it rather than inventing a
                # second number. Generous margin on top: waiting is what the
                # user was warned about and chose, whereas a wrong answer from
                # the wrong model is not something they agreed to.
                # Floor of 300s: a cold multi-gigabyte seat on a card that is
                # also driving a desktop spills to CPU, and generation after the
                # load is the slow part, not the load itself.
                _to = 300
                try:
                    from agent_friday.services import pause_forecast as _pf
                    _est, _ = _pf._load_estimate(model, None)
                    _to = max(300, int(_est * 4) + 180)
                except Exception:
                    pass
                _ctx = _served_ctx(model)
                resp = ollama.chat_completion(
                    _convo, model=model, tools=_oai_tools,
                    temperature=temperature if temperature is not None else 0.7,
                    max_tokens=(_tbud.clamp_output(_mt, _ctx)
                                or _tbud.output_tokens_for(model, num_ctx=_ctx)),
                    num_ctx=_ctx,
                    think=_think,
                    timeout=_to,
                    format=(schema if not _oai_tools else None),
                )
            except Exception:
                try:
                    from agent_friday.services import provider_health as _ph
                    _ph.record("ollama-local", False,
                               latency_ms=int((_time.time() - _t0) * 1000))
                except Exception:
                    pass
                raise
            try:
                from agent_friday.services import provider_health as _ph
                _ph.record("ollama-local", True,
                           latency_ms=int((_time.time() - _t0) * 1000), status=200)
            except Exception:
                pass
            return resp

        # Transparency: the orb must show a REAL process when clicked — the
        # model is set at register; record the intent up front and attach the
        # final output as the result. All of this stays on-device (local
        # inference, served only to the local UI).
        try:
            from agent_friday.core import process_log as _plog
            _last_user = next((m.get("content", "") for m in reversed(messages)
                               if m.get("role") == "user"
                               and isinstance(m.get("content"), str)), "")
            _plog(orb_id, f"model: {model} (local inference — on-device)")
            if _last_user:
                _plog(orb_id, "intent: " + _last_user.strip()[:240])
        except Exception:
            pass
        _resp = _loop_or_one_round(
            _oai_agentic_loop,
            convo, oai_tools, _send, provider='local', model=model,
            pii_lookup=pii_lookup, session_ctx=session_ctx,
            max_iters=max_iters, max_tokens=max_tokens, orb=_orb,
            # B3/B4: hand the orb pid to the shared loop so the enriched thread
            # view (process_log + timed steps) and the activity ledger's
            # model_invocation/tool_call events carry exact correlation ids.
            # The loop records the model_invocation event itself (seat="local",
            # token counts from usage) — recording here too would double-count.
            orb_id=orb_id,
            catalogue_all=catalogue_all,
        )
        try:
            # _oai_agentic_loop returns (text, tool_trace).
            _text = _resp[0] if isinstance(_resp, tuple) and _resp else (
                _resp if isinstance(_resp, str) else None)
            if _text:
                _orb(result=_text)
        except Exception:
            pass
        # Badge truth: `model` here is POST-substitution — if
        # the seat gate swapped the requested model, this is the one that
        # actually answered, which is exactly what the badge must say.
        try:
            from agent_friday.services import attribution
            attribution.record_generation(model, provider="ollama",
                                          seat="local")
        except Exception:
            pass
        return _resp
    except Exception:
        _orb(status='error', label='Error', progress=1.0)
        raise
    finally:
        if orb_id:
            try:
                p = PROCESSES.get(orb_id)
                if p and p.get('status') == 'running':
                    process_update(orb_id, status='completed', progress=1.0)
            except Exception:
                pass


#: OpenRouter's Auto Router. Sent as the model id; the model that actually
#: answers is reported back in the response's top-level `model` field.
#: Where streamed tokens go when the caller has not passed `on_delta`.
#:
#: routes/chat.py::chat() is ~1200 lines of persistence, receipts, egress and
#: workspace context with a dozen exit points. Threading a callback down every
#: branch of it to reach the transport would be a rewrite of the one function
#: a chat turn cannot afford to have broken. A context variable reaches the
#: same place without touching any of it: /api/chat/stream sets the sink,
#: the transport publishes to it, and chat() is not modified at all.
DELTA_SINK = _contextvars.ContextVar("friday_delta_sink", default=None)

#: Live TOOL progress, same mechanism as DELTA_SINK.
#:
#: The user should hear what work is about to happen before a tool call runs.
#: Two halves, because either alone is unreliable: the prompt ASKS the model to
#: say what it is about to do (see TOOL_INTENT_POLICY), and this sink narrates the
#: call itself when the model said nothing. The narration is generated FROM the
#: actual tool being invoked, so it can never describe work that is not happening.
TOOL_SINK = _contextvars.ContextVar("friday_tool_sink", default=None)

#: Plain-language narration per tool. Only tools that are genuinely slow or
#: surprising need one -- narrating a clipboard write is noise.
_TOOL_NARRATION = {
    "query_calendar": "Checking your calendar",
    "search_email": "Looking through your inbox",
    "draft_email": "Drafting that email",
    "search_web": "Searching the web",
    "browse_web": "Reading that page",
    "search_news": "Pulling the latest news",
    "read_file": "Reading that file",
    "search_files": "Looking for that file",
    "write_file": "Writing that file",
    "annotate_calendar_events": "Updating your calendar entries",
    "meeting": "Looking at your meetings",
    "query_trust_graph": "Checking what I know about them",
    "open_url": "Opening that in your browser",
    "run_command": "Running that command",
    "run_sandboxed": "Running that code in the sandbox",
}


def announce_tool(name, args=None):
    """Tell the UI which tool is starting. Never raises, never invents.

    `note` is derived from the tool NAME, so a narration cannot claim work that
    is not being done -- the honesty rule this codebase applies to every other
    progress claim.
    """
    try:
        sink = TOOL_SINK.get()
        if not sink:
            return
        label = str(name or "").strip()
        note = _TOOL_NARRATION.get(label)
        sink({"name": label, "label": label,
              "note": (note + "\u2026") if note else ""})
    except Exception:
        pass


#: Where a model round starts and where it turns out to call a tool, same mechanism as
#: DELTA_SINK. The cloud tool loop says {"kind": "start"} as each
#: round opens and {"kind": "tool_use"} the moment the stream begins a tool call, so a reader of
#: the deltas (the phone relay, tv_gateway/owner_turn) can tell a round's answer from the
#: narration before a tool call without waiting for the whole turn.
ROUND_SINK = _contextvars.ContextVar("friday_round_sink", default=None)


def announce_round(kind: str, iteration: int = 0) -> None:
    """Never raises."""
    try:
        sink = ROUND_SINK.get()
        if sink:
            sink({"kind": str(kind), "round": int(iteration or 0)})
    except Exception:
        pass


#: Where a completion's `timings` go (llama-server's per-request
#: `prompt_n` / `predicted_n` / per-token ms), same mechanism as DELTA_SINK.
#: The voice session sets it to record `prefill_tokens` in the turn receipt
#: (voice-system-clean-sheet.md §4.4): prompt_n < 2,000 on turn 2 is the
#: prefix-cache acceptance, and it is measured, not assumed.
TIMINGS_SINK = _contextvars.ContextVar("friday_timings_sink", default=None)

#: The running turn's cancel flag (a `threading.Event`), same mechanism as
#: DELTA_SINK. The local voice path sets it to the turn's barge event. Once it
#: is set the transport stops reading the seat's stream and closes it (the
#: closed connection is what makes llama-server stop generating), and the
#: agent loops start no further round and act on nothing from the cut round.
#: Unset, as it is for every other caller, it changes nothing.
TURN_CANCEL = _contextvars.ContextVar("friday_turn_cancel", default=None)

#: A caller that must get the model's tool calls back UNEXECUTED sets this to a
#: dict (tv_gateway/turn: a paired TV's proposals go to the TV's own gate, never
#: to this PC's tools). The provider's one round is sent exactly as usual --
#: sealed by the egress gate, its local host re-verified, streamed through
#: DELTA_SINK -- and then the agentic loop that would run tools is skipped:
#: the round's assistant message is left in the dict under "message", with
#: tool calls written as text decoded the same way the loop decodes them.
#: Unset, as it is for every other caller, it changes nothing.
ONE_ROUND = _contextvars.ContextVar("friday_one_round", default=None)


def _loop_or_one_round(loop, convo, oai_tools, send_fn, **kw):
    """`loop(convo, oai_tools, send_fn, **kw)`, unless ONE_ROUND is set: then one
    round through `send_fn` and its message, with no tool run."""
    cap = ONE_ROUND.get()
    if cap is None:
        return loop(convo, oai_tools, send_fn, **kw)
    resp = send_fn(convo, oai_tools) or {}
    # Metered as the loop meters each round, so the spend stops see this one too.
    try:
        from agent_friday.services import cost_meter as _cm
        _cm.meter(kw.get("meter_provider") or kw.get("provider"), resp.get("_served_model") or kw.get("model"),
                  resp.get("usage"), session_ctx=kw.get("session_ctx"),
                  duration_ms=int(resp.get("_duration_ms") or 0))
    except Exception:
        pass
    choices = resp.get("choices") or [{}]
    msg = dict((choices[0] or {}).get("message") or {})
    text = msg.get("content") or ""
    if oai_tools and not msg.get("tool_calls") and text:
        try:
            from agent_friday.services import channel_toolcalls as _chan
            found, rest = _chan.extract(text, oai_tools)
            if not found:
                from agent_friday.services import text_toolcalls as _txt
                found, rest, _refused = _txt.extract(text, oai_tools, route=(kw.get("seat") == "local"
                                                                           or kw.get("provider") == "local"))
            if found:
                msg["tool_calls"], msg["content"] = found, rest
        except Exception:
            pass
    cap["message"] = msg
    cap["model"] = resp.get("model") or kw.get("model")
    return (msg.get("content") or ""), []


def turn_cancelled() -> bool:
    """Has the caller cancelled the turn running in this context? Always True
    while everything is stopped (core.GLOBAL_STOP, services/global_stop)."""
    if core.GLOBAL_STOP.is_set():
        return True
    ev = TURN_CANCEL.get()
    return bool(ev is not None and ev.is_set())


class _AnyCancel:
    """The turn's own cancel Event, or the global stop: whichever is set first.
    Quacks like the part of threading.Event the stream reader uses."""

    __slots__ = ("_events",)

    def __init__(self, *events):
        self._events = tuple(e for e in events if e is not None)

    def is_set(self) -> bool:
        return any(e.is_set() for e in self._events)

    def wait(self, timeout: float) -> bool:
        end = _time.monotonic() + max(0.0, float(timeout))
        while True:
            if self.is_set():
                return True
            left = end - _time.monotonic()
            if left <= 0:
                return False
            _time.sleep(min(0.02, left))


# How long a local call waits for a seat that answers 503 "Loading model"
# before giving up. llama-server answers that way from the moment it binds
# its port until the weights are read: 11.9 s median, 31.3 s p90 for the 27B.
# Routines used to take the 503 as a failed call and degrade (the 07:00
# edition shipped degraded against a still-loading seat); a seat that says it
# is loading is a seat that will answer, so the transport waits, bounded, and
# every caller above it inherits the patience.
SEAT_LOADING_WAIT_S = 180.0
SEAT_LOADING_POLL_S = 2.0


def _body_says_loading(resp) -> bool:
    try:
        text = (resp.text or "")[:2000].lower()
    except Exception:
        return False
    return "loading model" in text or "loading" in text and "model" in text

AUTO_ROUTER_MODEL = "openrouter/auto"

#: The cost-priority knob, in OpenRouter's own vocabulary. Their default is
#: "low"; ours matches so turning the feature on cannot silently raise spend.
AUTO_ROUTER_COST_TIERS = ("low", "medium", "high", "xhigh", "max")
AUTO_ROUTER_DEFAULT_TIER = "low"


#: A reasoning model spends the SAME max_tokens budget on its private
#: reasoning as on the answer, and the Auto Router is free to pick one --
#: which model answers is not knowable when the budget is set. Measured on
#: the reference machine: `openrouter/auto` at max_tokens=20 routed to
#: deepseek-v4-flash-0731, spent all 20 on `reasoning` deltas, returned
#: finish_reason="length" with content "" -- a billed turn that said nothing.
#: Floor the budget so a routed reasoning model can still reach its answer.
AUTO_ROUTER_MIN_MAX_TOKENS = 1024

#: Spend ceilings, in OpenRouter's own units for `provider.max_price`:
#: USD per MILLION tokens. This is a different mechanism from `cost_tier`
#: and covers the band cost_tier has no word for -- free.
#:
#: cost_tier ("low".."max") only steers the Auto Router's CHOICE. max_price
#: is a hard constraint on which endpoints may serve, and applies to any
#: OpenRouter call. Composition with `openrouter/auto` is NOT documented by
#: OpenRouter, so this ships default-off and is proven by a live call before
#: it is offered in the UI.
OPENROUTER_PRICE_CEILINGS = {
    "free":     {"prompt": 0, "completion": 0},
    "cheap":    {"prompt": 1, "completion": 3},
    "standard": {"prompt": 10, "completion": 30},
}


def openrouter_price_ceiling(settings=None):
    """The configured `provider.max_price` ceiling, or None for no constraint.

    Unknown values mean NO ceiling rather than a guessed one: a typo must not
    silently narrow which models may answer.
    """
    st = settings if settings is not None else (_load_settings() or {})
    band = str(((st.get("model_routing") or {})
                .get("openrouter_price_band") or "")).strip().lower()
    return OPENROUTER_PRICE_CEILINGS.get(band)


def auto_router_cost_tier(settings=None):
    """The configured cost tier, validated. Unknown values fall back to the
    default rather than riding to the wire -- OpenRouter would reject the
    request, and a typo in settings must not take chat down."""
    st = settings if settings is not None else (_load_settings() or {})
    routing = st.get("model_routing") or {}
    tier = str(routing.get("auto_router_cost_tier") or "").strip().lower()
    return tier if tier in AUTO_ROUTER_COST_TIERS else AUTO_ROUTER_DEFAULT_TIER


def tool_name_confidence(resp: dict):
    """The model's probability for the tool name it called: the product of the probabilities of the
    generated tokens that spell the name (choices[0].logprobs.content), as the FW2 bake-off measured it
    (MODEL_TIERS S4b-2). None with no call, no logprobs, or a cancelled turn."""
    import math
    try:
        ch = resp["choices"][0]
        if ch.get("finish_reason") == "cancelled":
            return None
        name = ch["message"]["tool_calls"][0]["function"]["name"]
        toks = ch["logprobs"]["content"]
    except (KeyError, IndexError, TypeError, AttributeError):
        return None
    text, spans = "", []
    for t in toks or []:
        tok = str(t.get("token") or "")
        spans.append((len(text), len(text) + len(tok), t.get("logprob")))
        text += tok
    at = text.find(name) if name else -1
    if at < 0:
        return None
    lp = [lg for a, b, lg in spans if b > at and a < at + len(name) and lg is not None]
    return round(math.exp(sum(lp)), 6) if lp else None


def _consume_sse_completion(resp, on_delta=None, reasoning_source=None,
                            started_at=None):
    """Assemble an OpenAI-compatible SSE stream into ONE response dict.

    The returned dict is shape-identical to a non-streamed
    /chat/completions body -- choices[0].message.{content,tool_calls},
    finish_reason, model, usage -- so every caller above the transport is
    unchanged. Streaming is a property of the WIRE, not of the contract.

    Why the model is read off the chunks: with `openrouter/auto` the id we
    SENT is not the model that answers. Each chunk carries the resolved id,
    and that is the only place the routed model is stated. Dropping it is how
    a per-model cost breakdown turns into one opaque `openrouter/auto` bucket.

    `on_delta(text)` fires per content fragment for progressive rendering.

    `reasoning_source` (a reasoning_trace SOURCE_* key) routes reasoning
    deltas to the current reasoning trace AS THEY ARRIVE, so the tray spools
    the thinking live. They still never reach `on_delta`.
    """
    content_parts = []
    # REASONING DELTAS ARE KEPT, NOT THROWN ON THE FLOOR.
    #
    # A reasoning seat splits its output across two delta fields and
    # `max_tokens` is spent on BOTH. Measured against a bonsai2:27b
    # llama-server seat with a one-line prompt: 16 `content` deltas and 49
    # `reasoning_content` deltas. Reading only `content` discards the
    # thinking before anything upstream can see it.
    #
    # On a long prompt that is not a cosmetic loss. The Front Page editorial
    # (25,410 prompt tokens, max_tokens=1800) can spend its entire budget in
    # `reasoning_content` and come back finish_reason="length" with
    # content="", which every layer above would report as an EMPTY reply —
    # minutes of real work reduced to silence, then mislabelled "Max iters".
    #
    # Kept OUT of `content` deliberately: a scratchpad is not an answer and
    # must not reach a chat bubble or a transcript. It rides alongside, in the
    # same `reasoning_content` field the non-streamed body uses, so the loop's
    # journal line and the failure messages can read it and nothing else
    # changes.
    reasoning_parts = []
    _rt_sink = None
    if reasoning_source:
        try:
            from agent_friday.services import reasoning_trace as _rt
            if _rt.current():
                _rt_sink = _rt.reasoning
        except Exception:
            _rt_sink = None
    tool_calls = {}          # index -> partial tool call
    # Token logprobs, when the request asked for them (llama-server `logprobs: true`): kept in the
    # non-streamed shape, choices[0].logprobs.content, so tool_name_confidence reads either body.
    token_logprobs = []
    finish_reason = None
    served_model = None
    usage = None
    timings = None           # llama-server puts them on the last chunk
    # Time to first token, measured from `started_at` (the moment the request
    # was sent) to the first content or reasoning delta. The seat's own
    # `timings.prompt_ms` says how long it READ; this says how long the user
    # WAITED, which includes the queue in front of the slot.
    first_token_at = None

    # DECODE THE STREAM AS UTF-8 EXPLICITLY. `decode_unicode=True` tells
    # requests to decode using `resp.encoding`, and requests derives that from
    # the Content-Type header. An SSE stream is `text/event-stream` with no
    # charset, and for any `text/*` without one, RFC 2616 says ISO-8859-1 and
    # requests obeys. So every multi-byte UTF-8 sequence would arrive as its
    # individual bytes reinterpreted as Latin-1 characters.
    #
    # For example, a correct em dash from the model, U+2014, bytes
    # E2 80 94, reached chat_history.json as "â" -- three
    # separate characters, one per byte. On screen: "â€”". The model was
    # innocent, the HTTP read through `r.json()` was innocent, and the
    # non-streaming path was fine; only the streamed path corrupted, which is
    # why it looked like the model had a punctuation habit.
    #
    # Setting the encoding explicitly also fixes a second, rarer fault: with a
    # known encoding requests uses an INCREMENTAL decoder, so a multi-byte
    # character split across two network chunks is reassembled instead of
    # being mangled at the seam.
    if getattr(resp, "encoding", None) is None or str(
            getattr(resp, "encoding", "")).lower() in ("iso-8859-1", "latin-1", "latin_1"):
        resp.encoding = "utf-8"

    # The turn's own cancel, or Stop everything (core.GLOBAL_STOP): either cuts
    # the stream, so a reply that is still generating stops at once.
    _cancel = _AnyCancel(TURN_CANCEL.get(), core.GLOBAL_STOP)
    cancelled = False
    # A cancel must close the stream even while the seat is still prefilling
    # and has sent nothing yet: the per-line check below never runs until a
    # line arrives, and with one slot the next turn would queue behind the
    # abandoned prompt. A watcher closes the response the moment the turn is
    # cancelled; the blocked read then ends and is treated as the cut.
    _stream_done = threading.Event()
    if _cancel is not None:
        def _close_on_cancel():
            while not _stream_done.is_set():
                if _cancel.wait(0.05):
                    if not _stream_done.is_set():
                        try:
                            resp.close()
                        except Exception:
                            pass
                    return
        threading.Thread(target=_close_on_cancel, daemon=True,
                         name="sse-cancel-watch").start()
    try:
        for raw in resp.iter_lines(decode_unicode=True):
            if _cancel is not None and _cancel.is_set():
                cancelled = True
                break
            if not raw:
                continue
            # OpenRouter sends ": OPENROUTER PROCESSING" keepalive comments while
            # it waits on an upstream. They are not events; treating them as JSON
            # is how a stream reader dies three seconds into a cold start.
            if raw.startswith(":"):
                continue
            if not raw.startswith("data:"):
                continue
            data = raw[5:].strip()
            if data == "[DONE]":
                break
            try:
                chunk = json.loads(data)
            except Exception:
                continue
            if chunk.get("model"):
                served_model = chunk["model"]
            if chunk.get("usage"):
                usage = chunk["usage"]
            if chunk.get("timings"):
                timings = chunk["timings"]
            for choice in chunk.get("choices") or []:
                if choice.get("finish_reason"):
                    finish_reason = choice["finish_reason"]
                _lp = (choice.get("logprobs") or {}).get("content") if isinstance(
                    choice.get("logprobs"), dict) else None
                if _lp:
                    token_logprobs.extend(t for t in _lp if isinstance(t, dict))
                delta = choice.get("delta") or {}
                piece = delta.get("content")
                if first_token_at is None and (piece or delta.get("reasoning_content")
                                               or delta.get("reasoning")):
                    first_token_at = _time.time()
                if piece:
                    content_parts.append(piece)
                    if on_delta:
                        try:
                            on_delta(piece)
                        except Exception:
                            pass
                # `reasoning_content` is llama.cpp's and DeepSeek's spelling,
                # `reasoning` is OpenRouter's. No on_delta: progressive rendering
                # shows the answer, not the scratchpad.
                _think = delta.get("reasoning_content") or delta.get("reasoning")
                if _think and isinstance(_think, str):
                    reasoning_parts.append(_think)
                    if reasoning_source and _rt_sink is not None:
                        _rt_sink(_think, reasoning_source, model=served_model)
                # Tool calls arrive fragmented: the id/name land on the first
                # chunk for an index, the arguments accrete character-wise after.
                for tc in delta.get("tool_calls") or []:
                    idx = tc.get("index", 0)
                    slot = tool_calls.setdefault(
                        idx, {"id": None, "type": "function",
                              "function": {"name": None, "arguments": ""}})
                    if tc.get("id"):
                        slot["id"] = tc["id"]
                    fn = tc.get("function") or {}
                    if fn.get("name"):
                        slot["function"]["name"] = fn["name"]
                    if fn.get("arguments"):
                        slot["function"]["arguments"] += fn["arguments"]

    except Exception:
        # The watcher closed the response under a blocked read: that is the
        # cut, not a transport failure. Anything else is still an error.
        if not (_cancel is not None and _cancel.is_set()):
            raise
        cancelled = True
    finally:
        _stream_done.set()
    if _cancel is not None and _cancel.is_set():
        cancelled = True

    if cancelled:
        try:
            resp.close()
        except Exception:
            pass
        # A tool call the stream was cut in the middle of is not a call the
        # model made; the words before the cut are all this round said.
        tool_calls = {}
        finish_reason = "cancelled"

    message = {"role": "assistant", "content": "".join(content_parts)}
    if reasoning_parts:
        message["reasoning_content"] = "".join(reasoning_parts)
    if tool_calls:
        message["tool_calls"] = [tool_calls[i] for i in sorted(tool_calls)]
    out = {"choices": [{"message": message,
                        "finish_reason": finish_reason or "stop"}]}
    if token_logprobs and not cancelled:
        out["choices"][0]["logprobs"] = {"content": token_logprobs}
    if reasoning_parts and _rt_sink is not None:
        out["_reasoning_traced"] = True
    if served_model:
        out["model"] = served_model
    # A STREAM WITH NO `usage` IS NOT A TURN WITH NO TOKENS.
    #
    # llama.cpp reports its own counts on the final chunk as `timings`
    # (`prompt_n` in, `predicted_n` out) whether or not the OpenAI-shaped
    # `usage` was asked for. Those are the server's real numbers, not an
    # estimate, so they are as good as `usage` -- and without this the local
    # seat reported 0/0 while the ledger, the tray badge and the per-turn token
    # ceiling all read zero for every streamed local turn.
    if not usage and timings:
        _in = timings.get("prompt_n")
        _out = timings.get("predicted_n")
        if isinstance(_in, int) or isinstance(_out, int):
            usage = {"prompt_tokens": int(_in or 0),
                     "completion_tokens": int(_out or 0),
                     "total_tokens": int(_in or 0) + int(_out or 0),
                     "_source": "llama.cpp timings"}
    if usage:
        out["usage"] = usage
    if timings:
        out["timings"] = timings
    if started_at and first_token_at:
        out["_ttft_ms"] = int((first_token_at - started_at) * 1000)
    return out


def _openai_leg_is_local(bound):
    """True when an OpenAI-compatible call is aimed at a local provider (a
    llama.cpp seat, LM Studio, vLLM on this PC or LAN): those legs wait for the
    local work scheduler. A cloud leg never does."""
    prov = bound.get('provider')
    if prov is None:
        return False
    try:
        from agent_friday.routing.provider_descriptors import (
            adapter_of, classification_of, LOCAL_CAPABLE_ADAPTERS)
        if not isinstance(prov, dict):
            from agent_friday.services.provider_registry import get_provider_registry
            prov = get_provider_registry().get_provider(str(prov))
        return (bool(prov) and classification_of(prov) == 'local'
                and adapter_of(prov) in LOCAL_CAPABLE_ADAPTERS)
    except Exception:
        return False


def _turn_shape_of(over, turn_shape, session_ctx):
    """Laya's tier-1 verdict for this call: a per-call override, the argument, or the turn's."""
    shape = over.get("turn_shape")
    if shape is None:
        shape = turn_shape if turn_shape is not None else (session_ctx or {}).get("turn_shape")
    return shape


def _tool_adapter_field(model, messages, shape, session_ctx):
    """The per-request adapter strength for a mode-T seat (services/tool_adapter), or None for
    any other seat. A seat whose record cannot be read was refused at spawn
    (residency_arbiter._adapter_per_request), so None here never means an applied adapter."""
    from agent_friday.services import model_store as _ms_ta
    from agent_friday.services import tool_adapter as _ta
    try:
        record = _ms_ta.get(model)
    except Exception:
        return None
    try:
        settings = _load_settings() or {}
    except Exception:
        settings = {}
    return _ta.request_field(record, settings, shape, messages, session_ctx)


@_sched_admitted("model_router.openai", local=_openai_leg_is_local)
def _call_openai(messages, system=None, model=None, max_tokens=None,
                 temperature=None, orb_label=None, orb_icon='☁️',
                 tools=None, pii_lookup=None, session_ctx=None,
                 max_iters=None,
                 provider=None, fallback_models=None, stream=None,
                 on_delta=None, catalogue_all=None, pin_provider_endpoint=False,
                 schema=None, turn_shape=None):
    """Call any OpenAI-compatible chat endpoint. Returns (text, tool_trace).

    ``turn_shape`` is Laya 2's tier-1 verdict for this turn (services/
    reflex_turn), or None. It only chooses the local seat's reasoning effort
    (services/reasoning_policy); a caller that carries it in
    ``session_ctx["turn_shape"]`` need not pass it twice, and a per-round
    override in ``_over`` outranks both.

    Two configuration paths:

    * ``provider`` (registry name or descriptor dict) — the multi-provider
      path (GAP-3 fix). The endpoint, credentials (env chain + encrypted
      credential store — never settings.json), extra headers, and feature
      flags all come from THAT provider's descriptor, so OpenRouter, Groq,
      HuggingFace, a LAN vLLM, … can be used concurrently in one session.
      OpenRouter first-class behaviors ride the descriptor's ``features``:
        - usage accounting (``usage: {include: true}`` → authoritative cost)
        - server-side model fallback (``models: [...]`` body param via
          ``fallback_models``)
        - 429 handling honoring Retry-After (one wait, then raise → the
          caller's chain advances)
      A provider whose effective classification is LOCAL (openai-compatible
      on a loopback/RFC1918 host — LM Studio/vLLM/TGI) bypasses the egress
      seal exactly like Ollama, after re-verifying the host at call time.

    * ``provider=None`` — the legacy single-slot path, unchanged: settings
      ``model_routing.openai_base_url / openai_model / openai_api_key`` with
      env OPENAI_API_KEY / OPENROUTER_API_KEY fallback.

    `pin_provider_endpoint=True` keeps an explicit seat assignment on its
    descriptor endpoint even when another local provider serves the same model.

    When `tools` (the Anthropic CLAUDE_TOOLS list) is supplied, runs a full
    agentic tool loop with parity to _call_claude_agent: tool calls are gated by
    the same zero-trust vault check and executed via _execute_tool (which applies
    the governance rings + sandbox). PII is scrubbed upstream and the reply is
    rehydrated by the shared caller, so privacy matches the Anthropic path.

    Every HTTP round is health-recorded (provider_health.record) so routing
    can prefer healthy providers, and every response is cost-metered under the
    provider's REGISTRY name.
    """
    # A local-only run (a scheduled job pinned to the local seat) must not reach
    # a paid provider, even through a fallback leg. This is the last point before
    # the money is spent, and the one place a new fallback path cannot route
    # around.
    try:
        from agent_friday.services.local_only_guard import refuse_if_active
        refuse_if_active(provider if provider else "openai", str(model or ""))
    except ImportError:
        pass
    # The choke point. A local provider returns an intent-free token, so the
    # local seat legs of this transport are unaffected.
    _cloud_intent.require(provider if provider else "openai",
                          "model call (OpenAI-compatible)", str(model or ""))
    # The pinned model of a scheduled cloud run (see _call_claude). The legacy
    # single slot pointed at OpenRouter is OpenRouter for this purpose.
    from agent_friday.services.local_only_guard import apply_pin, pinned_model
    _crew_binding = (session_ctx or {}).get("crew_binding")
    if _crew_binding:
        if (_crew_binding.get("model") != model or _crew_binding.get("provider") != provider):
            raise RuntimeError("The Crew agent's selected provider and model cannot be substituted.")
        fallback_models = None
    if pinned_model():
        _pin_provider = provider
        if not _pin_provider:
            _legacy_url = str(((_load_settings().get('model_routing') or {})
                               .get('openai_base_url')) or '')
            _pin_provider = 'openrouter' if 'openrouter.ai' in _legacy_url else 'openai'
        model = apply_pin(_pin_provider, model)
        fallback_models = None      # no server-side hop to another model
    if _crew_binding and model != _crew_binding.get("model"):
        raise RuntimeError("This run's model pin conflicts with the Crew agent's selected model.")
    import requests
    # Lazy for the same reason as in _call_ollama: defined in the upper layer.
    from agent_friday.services.agent import _oai_agentic_loop

    settings = _load_settings()
    cfg = settings.get('model_routing') or {}

    # ── Resolve the endpoint: provider descriptor (multi-provider) or the
    #    legacy single settings slot. ──
    prov = None
    if provider is not None:
        if isinstance(provider, dict):
            prov = provider
        else:
            try:
                from agent_friday.services.provider_registry import get_provider_registry
                prov = get_provider_registry().get_provider(str(provider))
            except Exception:
                prov = None

    if _crew_binding and prov is None:
        raise RuntimeError("The Crew agent's selected provider is no longer registered.")
    features = {}
    local_bypass = False
    timeout_s = 180
    if prov is not None:
        from agent_friday.routing.provider_descriptors import (
            provider_api_key, auth_headers, classification_of, adapter_of,
            is_private_host, LOCAL_CAPABLE_ADAPTERS)
        pname = prov.get('name') or 'openai'
        base_url = (prov.get('base_url') or '').rstrip('/')
        # A LIVE SEAT OUTRANKS A WRITTEN-DOWN PORT.
        #
        # A provider descriptor for a local model carries whatever port was
        # current when somebody wrote the file. The Arbiter picks ports at
        # spawn time and publishes them, so the two drift apart the moment a
        # seat moves — and when they do, the descriptor wins, the call is
        # refused by a port with nothing behind it, and the turn escalates to
        # the cloud. For example, bonsai2:27b serving happily on :8090 while
        # `bonsai2-local.provider.json` still says :8099 gets the first message
        # of every session answered by a cloud model, with "Max retries
        # exceeded ... port=8099" buried in the fallback chain. The user sees
        # a local model that silently stopped being local.
        #
        # So the published endpoint is consulted first for local providers.
        # It is written by the process that actually started the seat, which
        # makes it the only account of where that seat is that cannot be
        # stale by construction.
        try:
            from agent_friday.services.local_call import seat_endpoint
            _live = seat_endpoint(model) if model and not pin_provider_endpoint else None
            if _live:
                _live = str(_live).rstrip('/')
                if _live != base_url:
                    _log.info("provider %s: using the live seat at %s rather "
                              "than the descriptor's %s", pname, _live,
                              base_url or "(unset)")
                base_url = _live
        except Exception:
            pass
        if not base_url:
            raise RuntimeError(f"Provider '{pname}' has no base_url configured.")
        api_key = provider_api_key(prov) or ''  # pragma: allowlist secret
        auth_required = (prov.get('auth') or {}).get('type', 'env_var') == 'env_var'
        if auth_required and not api_key:
            env_hint = (prov.get('auth') or {}).get('key') or f"{pname} API key"
            raise RuntimeError(
                f"No API key configured for provider '{pname}' — set {env_hint} "
                f"or add it in Settings → Connections.")
        model = model or (prov.get('models') or [None])[0] or cfg.get('openai_model')
        if not model:
            raise RuntimeError(f"No model specified for provider '{pname}'.")
        headers = {"Content-Type": "application/json",
                   **auth_headers(prov, api_key)}
        features = prov.get('features') or {}
        timeout_s = int((prov.get('network') or {}).get('timeout_s') or 180)
        # Call-time local verification (spec §9.2): classification must say
        # local AND the adapter must be local-capable AND the URL we are about
        # to POST to must resolve on-device/LAN — re-checked here so a
        # descriptor edit after registry load cannot open a hole.
        local_bypass = (
            classification_of(prov) == 'local'
            and adapter_of(prov) in LOCAL_CAPABLE_ADAPTERS
            and is_private_host(base_url)
        )
    else:
        pname = 'openai'
        local_bypass = False
        base_url = (cfg.get('openai_base_url') or 'https://api.openai.com/v1').rstrip('/')
        api_key = (cfg.get('openai_api_key') or os.environ.get('OPENAI_API_KEY')  # pragma: allowlist secret
                   or os.environ.get('OPENROUTER_API_KEY') or '')
        model = model or cfg.get('openai_model') or 'gpt-4o-mini'
        if not api_key:
            raise RuntimeError(
                "No OpenAI-compatible API key set (model_routing.openai_api_key or "
                "env OPENAI_API_KEY / OPENROUTER_API_KEY)."
            )
        headers = {
            "Authorization": f"Bearer {api_key}",
            "Content-Type": "application/json",
            # OpenRouter etiquette headers; ignored by other providers.
            "HTTP-Referer": "https://futurespeak.ai",
            "X-Title": "Agent Friday",
        }

    # LOCAL seats have a hard n_ctx — fit the tool payload to it BEFORE
    # conversion. The llama-cpp path skipped this while the Ollama path
    # trimmed, so a background task with the full registry (~56k tokens
    # observed) 400'd against a 32k window every time this seat was up.
    # Cloud providers are left untrimmed as before.
    if tools and local_bypass:
        try:
            from agent_friday.services.tool_budget import fit_tools_to_seat
            # Budget the whole request, not tools in isolation: in-budget
            # tools atop an ordinary prompt can still overflow the seat and
            # 400.
            _prompt_cost = (len(system or "") + sum(
                len(m.get("content")) for m in (messages or [])
                if isinstance(m.get("content"), str))) // 4
            tools, _fit_note = fit_tools_to_seat(
                model, tools, prompt_cost=_prompt_cost)
            # THE NOTE IS APPENDED ONCE, NOT ONCE PER CALL.
            #
            # An agentic turn comes through here more than once, and each pass
            # used to staple another "[SEAT] This seat is small..." paragraph
            # onto the system prompt. The note is ~900 characters. Three
            # rounds of tool calls and the system block a seat sees has grown
            # by three copies of the same sentence — which is silly on its own
            # terms, and fatal to the prefix cache, because the system block
            # is rendered before everything else and a system block that grows
            # every call can never match the one before it.
            if _fit_note and "\n[SEAT] " not in (system or ""):
                system = (system or "") + "\n[SEAT] " + _fit_note
        except Exception:
            pass
        # Answer from the results, and have read_skill when a skill matched
        # (services/local_grounding: live 12-07 FridayWeaver counted a capped
        # list and invented a line count).
        try:
            from agent_friday.services import local_grounding as _lg
            system, tools = _lg.prepare(system, tools, messages)
        except Exception:
            _log.exception("local grounding note was not added")

    # Convert Anthropic tool schemas → OpenAI function-tool schemas.
    # See the identical block on the local path: a swallowed failure here ships
    # a tool-free turn silently, and a seat with no tools narrates instead of
    # acting. Log it loudly rather than discovering it from a user's transcript.
    oai_tools = None
    if tools:
        try:
            from agent_friday.routing.model_router import anthropic_to_openai_tools
            oai_tools = anthropic_to_openai_tools(tools)
        except Exception as _cte:
            oai_tools = None
            _log.error("provider %s / model %s: could not convert %d tool "
                       "schema(s) to OpenAI shape (%s) - THIS TURN RUNS "
                       "TOOL-FREE", pname, model, len(tools or []), _cte,
                       exc_info=True)
        else:
            if tools and not oai_tools:
                _log.error("provider %s / model %s: tool conversion returned "
                           "nothing from %d registry entries - THIS TURN RUNS "
                           "TOOL-FREE", pname, model, len(tools))

    orb_id = f"openai-{uuid.uuid4().hex[:8]}"
    try:
        process_register(
            orb_id, name="Cloud Inference",
            label=orb_label or "Cloud inference…",
            category="monitoring", icon=orb_icon, steps=[], model=model,
            # Correlate with the spawning background task, exactly like the
            # Claude and Ollama orbs already did. Without it /api/tasks/<orb>
            # cannot follow the link and the thread panel falls back to the
            # orb's own (empty) steps — "— waiting for activity —" over a task
            # whose log is sitting right there. This path also serves Friday's
            # OWN LOCAL SEATS, so the gap would break task-thread correlation
            # for local work too.
            task_id=(session_ctx or {}).get("task_id"),
        )
    except Exception:
        orb_id = None

    def _orb(**kw):
        if orb_id:
            try:
                process_update(orb_id, **kw)
            except Exception:
                pass

    def _health(ok, latency_ms, status=None):
        try:
            from agent_friday.services import provider_health as _ph
            _ph.record(pname, ok, latency_ms=latency_ms, status=status)
        except Exception:
            pass

    try:
        convo = []
        if system:
            _sys_content = system
            # Prompt-cache breakpoint: this path (OpenRouter and other
            # OpenAI-compatible endpoints) needs the same treatment as the
            # native Anthropic SDK path (_call_claude_agent), or every
            # scheduled task, the heartbeat included, resends its full system
            # prefix uncached on every call. Gated to providers that declare
            # `prompt_caching` (OpenRouter) AND a Claude model underneath, so
            # this is a no-op everywhere else (Groq, plain OpenAI, local).
            if features.get('prompt_caching') and 'claude' in (model or '').lower():
                try:
                    from agent_friday.services import prompt_cache as _pc
                    _sys_content, _ = _pc.apply_openrouter_cache(system, model)
                except Exception:
                    _sys_content = system
            convo.append({"role": "system", "content": _sys_content})
        for m in messages:
            content = m.get("content", "")
            if isinstance(content, list) and content and all(
                    isinstance(b, dict) and b.get("type") == "text" for b in content):
                # Text blocks (a turn carrying its context block ahead of the
                # user's words) are one message here, never dropped.
                content = "\n\n".join(str(b.get("text") or "") for b in content)
            if isinstance(content, str):
                convo.append({"role": m.get("role", "user"), "content": content})

        # What the provider ACTUALLY served, for the attribution badge.
        # attribution's contract is "the model id it truly ran"; with
        # `openrouter/auto` the id we SEND is a router, not an answer.
        _last_served = {}

        def _send(_convo, _oai_tools, **_over):
            # See the note on the Ollama sender: `_over` is how the loop asks
            # for a bigger allowance with the thinking turned off, instead of
            # repeating a round that just spent everything on deliberation.
            _mt = int(_over.get("max_tokens") or max_tokens or 0) or None
            _no_think = bool(_over.get("no_reasoning"))
            _ctx_for_budget = _served_ctx(model) if local_bypass else None
            payload = {
                "model": model,
                "messages": _convo,
                "temperature": temperature if temperature is not None else 0.7,
            }
            # HOW BIG AN ANSWER THIS CALL MAY BE.
            #
            # A seat we serve is sized by the window it is actually served at.
            # A cloud model is not ours to cap: it gets its own maximum from the
            # catalog, and if the catalog does not know the model then no
            # ceiling is sent at all and the provider applies its own.
            #
            # This used to pass an empty model id for every cloud call, on the
            # reasoning that a bigger allowance could multiply somebody's bill.
            # It could not -- `max_tokens` is a limit, not an allocation, and
            # nothing is charged for headroom that goes unused. What it did
            # instead was hold every cloud answer to 4,096 tokens and cut the
            # long ones off mid-sentence. Spend belongs to the spending limit
            # on the costs panel, which the owner sets; it was never this
            # parameter's job.
            if local_bypass:
                payload["max_tokens"] = (
                    _tbud.clamp_output(_mt, _ctx_for_budget)
                    or _tbud.output_tokens_for(model, num_ctx=_ctx_for_budget))
            else:
                _cloud_mt = _mt or _tbud.cloud_output_tokens(model)
                if _cloud_mt:
                    payload["max_tokens"] = int(_cloud_mt)
            if schema is not None and not _oai_tools:
                # A JSON schema the reply must match: llama-server turns it
                # into a grammar, and OpenAI-compatible clouds enforce it.
                payload["response_format"] = {"type": "json_schema", "json_schema": {
                    "name": "result", "schema": schema, "strict": True}}
            if _oai_tools:
                payload["tools"] = _oai_tools
                payload["tool_choice"] = "auto"
                # Thinking OFF for tool turns on the gemma4 family, and only
                # for a local seat we serve ourselves.
                #
                # With it on, the model reasons inside <|channel>thought,
                # concludes "now emit the call", closes the channel — and
                # generation ENDS there, because the closing token is
                # end-of-generation. Measured on the reference machine: content ending
                # "6. **Format the output:** Generate the JSON representation
                # of the tool call.<channel|>" with tool_calls: None. With
                # thinking disabled the same prompt returns the call directly.
                if local_bypass:
                    try:
                        from agent_friday.services import channel_toolcalls
                        if channel_toolcalls.needs_thinking_disabled(model):
                            payload["chat_template_kwargs"] = {
                                "enable_thinking": False}
                    except Exception:
                        pass
            # The loop is asking for an ANSWER now, not more deliberation:
            # the previous round spent its whole allowance thinking. Turn the
            # scratchpad off so the larger budget funds the reply.
            if _no_think:
                payload.setdefault("chat_template_kwargs", {})[
                    "enable_thinking"] = False
                payload["reasoning_effort"] = "none"
            # REASONING EFFORT ON LOCAL THINKING MODELS.
            #
            # A reasoning model left at its own default thinks as hard as it
            # likes on every turn, including "what should I do with two free
            # hours". Measured on the reference machine, same question four
            # times against Bonsai 2 27B:
            #
            #     default (xhigh)    159.8s   answer 1,288 chars
            #     medium              77.1s   answer 1,879 chars
            #     low                 69.0s   answer 1,695 chars
            #     thinking off        49.5s   answer 3,313 chars
            #
            # The default was 3.2x slower than thinking off AND returned the
            # shortest answer of the four. It is not buying depth here; it is
            # spending two minutes to say less. PrismML's own card recommends
            # `medium` for "a balance of speed and accuracy" and nothing in
            # this codebase was passing anything at all.
            #
            # Settable, because the right default is a product decision and
            # because a hard task genuinely wants the depth: pin
            # `local_reasoning_effort` to "xhigh" to restore the old
            # behaviour, or "off" to disable thinking outright. On "auto" the
            # turn's shape decides (services/reasoning_policy): a deep turn
            # thinks at xhigh, a reflex-shaped one may think not at all once
            # the harness gate has passed, and every other turn keeps medium.
            # Only applied to seats we serve ourselves, and never over an
            # explicit caller.
            if local_bypass and not _no_think and "reasoning_effort" not in payload:
                try:
                    from agent_friday.services import reasoning_policy as _rp
                    _shape = _turn_shape_of(_over, turn_shape, session_ctx)
                    _eff = _rp.reasoning_effort_for_turn(_shape, _load_settings() or {})
                    if _eff == "none":
                        payload.setdefault("chat_template_kwargs", {})[
                            "enable_thinking"] = False
                        payload["reasoning_effort"] = "none"
                    elif _eff:
                        payload["reasoning_effort"] = _eff
                except Exception:
                    pass
            # ASK FOR THE TOKEN COUNTS. llama-server omits `usage` from an
            # SSE stream unless it is requested, which is why every local
            # streamed turn showed "0/0 tk" in the tray -- the counter was
            # honest, it simply had nothing to count. `stream_options` is the
            # OpenAI-standard way to ask; `_consume_sse_completion` also falls
            # back to llama.cpp's own `timings`, which carry exact counts.
            if payload.get("stream"):
                payload.setdefault("stream_options", {})["include_usage"] = True
            if local_bypass:
                _lora = _tool_adapter_field(model, _convo,
                                            _turn_shape_of(_over, turn_shape, session_ctx),
                                            session_ctx)
                if _lora is not None:
                    payload["lora"] = _lora
            _trace_outgoing("_call_openai", pname, model, payload,
                            {"local_bypass": bool(local_bypass),
                             "tools_in": len(tools or []),
                             "oai_tools": len(oai_tools or [])})
            # Auto Router: "let Friday decide". The cost tier is nested in a
            # `plugins` entry -- a top-level `cost_tier` is accepted by the
            # API and silently ignored, which would present as the router
            # always behaving as though it were on the default tier.
            if model == AUTO_ROUTER_MODEL:
                payload["plugins"] = [{"id": "auto-router",
                                       "cost_tier": auto_router_cost_tier()}]
                # See AUTO_ROUTER_MIN_MAX_TOKENS: raise a too-small budget
                # rather than let a routed reasoning model bill for silence.
                #
                # Only ever RAISES a ceiling that is already there. An absent
                # `max_tokens` means no ceiling was chosen, and treating that
                # absence as zero would turn "no limit" into a 1,024-token one
                # -- the tightest cap in the file, on the one model id whose
                # maximum the catalog cannot know.
                if ("max_tokens" in payload
                        and (payload["max_tokens"] or 0)
                        < AUTO_ROUTER_MIN_MAX_TOKENS):
                    _log.info("auto-router: raising max_tokens %s -> %s so a "
                              "routed reasoning model can reach its answer",
                              payload.get("max_tokens"),
                              AUTO_ROUTER_MIN_MAX_TOKENS)
                    payload["max_tokens"] = AUTO_ROUTER_MIN_MAX_TOKENS
            # Spend ceiling (descriptor-gated: only aggregators route across
            # endpoints, so only they can honour a price constraint).
            if features.get('aggregator'):
                _ceiling = openrouter_price_ceiling()
                # A ceiling NEVER rides along with the Auto Router, because
                # the two knobs can contradict each other and the loser is the
                # turn. Both verified against the live API on 2026-08-30:
                #
                #   auto + max_price {0,0}          -> HTTP 404 "No endpoints
                #                                      found that satisfy the
                #                                      max price" (the router
                #                                      has no free endpoint)
                #   auto + cost_tier=high + cheap   -> the same 404: the tier
                #                                      asks for expensive
                #                                      models, the ceiling
                #                                      forbids them
                #
                # Which combinations conflict depends on live pricing, so it
                # cannot be predicted before sending. cost_tier is already the
                # spend dial for auto; a second one buys nothing and can kill
                # the turn. The ceiling stays for a model the user picked
                # themselves, where nothing is competing to choose.
                if _ceiling and model == AUTO_ROUTER_MODEL:
                    _log.info("auto-router: spend ceiling not sent — cost_tier "
                              "is the dial here, and a ceiling can contradict "
                              "it into a 404. Pick a model directly to apply "
                              "a ceiling.")
                    _ceiling = None
                if _ceiling:
                    _prov_prefs = dict(payload.get("provider") or {})
                    _prov_prefs["max_price"] = dict(_ceiling)
                    _prov_prefs.setdefault("sort", "price")
                    payload["provider"] = _prov_prefs
            # OpenRouter first-class features (descriptor-driven, harmless to
            # omit for providers that don't declare them):
            if features.get('usage_accounting'):
                payload["usage"] = {"include": True}   # exact billed cost back
            if features.get('fallback_models_param') and fallback_models:
                # Server-side model fallback: one HTTP call covers N models.
                payload["models"] = [model] + [m for m in fallback_models
                                               if m and m != model]
            # Diagnostic: a scheduled/background call's BILLED
            # prompt_tokens (costs.db) has repeatedly run several times
            # larger than the system+tools+messages sizes this function
            # itself assembled — e.g. the hourly heartbeat: ~27k tokens
            # reconstructed standalone from the exact same code path,
            # ~98.5k actually billed by the same call. Every component this
            # function controls (system split, tool schemas, message count)
            # has been measured and doesn't explain the gap, which leaves the
            # egress gate (PII scrub, still ahead of us in this function) as
            # the one transformation between here and the wire that hasn't
            # been instrumented. Logged at DEBUG, gated to background tasks
            # only, so this is not noise on interactive chat: compare this
            # line's numbers to the row cost_meter later writes for the same
            # call to find where the real payload diverges from this one.
            if (session_ctx or {}).get('is_background_task'):
                try:
                    _sys_val = payload.get('messages', [{}])[0].get('content', '')
                    _sys_chars = (len(_sys_val) if isinstance(_sys_val, str)
                                 else sum(len(b.get('text', '')) for b in _sys_val
                                          if isinstance(b, dict)))
                    _log.debug(
                        "background call payload sizes (pre-gate): model=%s "
                        "system=%d chars msgs=%d tools=%d schemas (%d chars)",
                        model, _sys_chars, len(payload.get('messages', [])),
                        len(_oai_tools or []),
                        len(json.dumps(_oai_tools)) if _oai_tools else 0)
                except Exception:
                    pass
            # Egress gate via the shared fail-closed wrapper (R3). A verified
            # LOCAL provider (LM Studio/vLLM on loopback/LAN) bypasses the seal
            # — data stays on-device — exactly like the Ollama path.
            # A local provider serving a model the daemon relays to ollama.com
            # (`glm-4.6:cloud`) is not on-device: the model decides too.
            if _is_cloud_model_tag(model):
                # No image gate exists: a cloud-relayed model gets no image parts.
                from agent_friday.services.egress_gate import withhold_cloud_tagged_images
                payload = withhold_cloud_tagged_images(payload, pname, model)
            if not local_bypass or _is_cloud_model_tag(model):
                payload = _seal_or_block(payload, pname, model=model)
            # Streaming is a wire choice, not a contract change: the SSE
            # branch reassembles the SAME response dict, so the agentic loop,
            # metering and attribution below are byte-for-byte unaffected.
            # Default ON where the descriptor declares it; a caller can force
            # either way. Tool turns stream too -- _consume_sse_completion
            # reassembles fragmented tool_calls.
            _want_stream = (features.get('streaming', True)
                            if stream is None else bool(stream))
            # PROMPT-CACHE FORENSICS, off unless asked for.
            #
            # A local seat reuses a cached prefix only as far as two requests
            # agree byte for byte. A turn can reprocess its whole
            # ~21,000-token prompt every time while the same seat, driven by
            # hand with an equivalent payload, reuses it and answers in 0.43s.
            # Reasoning from the outside about which of system, tools and
            # transcript moved does not settle it; recording what actually went
            # on the wire settles it in one turn.
            #
            # Switched on by CREATING the directory
            # `~/.friday/runtime/diag/payload-dump`, not by an environment
            # variable: Friday is started by a tray app, which is started by a
            # shortcut, and an env var set in whatever shell happens to be to
            # hand does not survive that chain — twice today it silently did
            # not, and the run was wasted. A directory the user can make and
            # delete is visible, survives restarts, and turns itself off by
            # being removed.
            #
            # Off by default and it must stay that way: these files contain
            # the entire prompt, which is to say the user's context, memories
            # and vault material in plain text.
            _dd = _payload_dump_dir()
            if _dd is not None:
                try:
                    (_dd / ("payload-%.6f.json" % _time.time())).write_text(
                        json.dumps(payload, indent=2, ensure_ascii=False),
                        encoding="utf-8")
                except Exception:
                    pass
            # The Local AI queue's choke point: a background job's request to
            # a local seat waits here, before it is sent, while an interactive
            # turn is active (services/background_gate). Interactive turns
            # pass straight through.
            if local_bypass:
                _local_queue_checkpoint(model)
            _t0 = _time.time()
            def _post_current(**request_kwargs):
                if (session_ctx or {}).get("crew_agent_id"):
                    from agent_friday.services.agent import _crew_model_authority
                    _crew_model_authority(session_ctx)
                return requests.post(f"{base_url}/chat/completions", headers=headers,
                                     timeout=timeout_s, **request_kwargs)
            try:
                if _want_stream:
                    _spayload = dict(payload)
                    _spayload["stream"] = True
                    r = _post_current(json=_spayload, stream=True)
                    # An endpoint that refuses to stream must not take the
                    # turn down with it -- fall back to the blocking call once.
                    #
                    # ONLY on 400. A blanket >=400 fallback silently ate the
                    # 429 Retry-After etiquette below (the retry re-sent
                    # immediately, unthrottled) and would re-send on 401/403
                    # and 5xx too -- doubling load on exactly the failures
                    # where that is worst.
                    if r.status_code == 400:
                        try:
                            r.close()
                        except Exception:
                            pass
                        _want_stream = False
                        r = _post_current(json=payload)
                else:
                    r = _post_current(json=payload)
            except Exception:
                _health(False, int((_time.time() - _t0) * 1000))
                raise
            # 429: honor Retry-After once (rate-limit etiquette), then raise so
            # the caller's fallback chain advances instead of hammering.
            if r.status_code == 429:
                _health(False, int((_time.time() - _t0) * 1000), status=429)
                retry_after = 0.0
                try:
                    retry_after = min(float(r.headers.get('Retry-After') or 0), 15.0)
                except (TypeError, ValueError):
                    retry_after = 0.0
                if retry_after > 0:
                    _time.sleep(retry_after)
                    _t0 = _time.time()
                    r = _post_current(json=payload)
            # 503 "Loading model" from a seat we serve ourselves: wait for it.
            # Not for a cloud 503 (that is the fallback chain's business) and
            # not past SEAT_LOADING_WAIT_S, after which the 503 raises as
            # before and the caller's own handling takes over.
            if r.status_code == 503 and local_bypass and _body_says_loading(r):
                _deadline = _t0 + SEAT_LOADING_WAIT_S
                while r.status_code == 503 and _time.time() < _deadline:
                    _health(False, int((_time.time() - _t0) * 1000), status=503)
                    try:
                        r.close()
                    except Exception:
                        pass
                    _time.sleep(SEAT_LOADING_POLL_S)
                    r = _post_current(json=(dict(payload, stream=True) if _want_stream else payload),
                                      stream=_want_stream)
                    if r.status_code == 503 and not _body_says_loading(r):
                        break
            try:
                if r.status_code >= 400:
                    # requests' str() is "400 Client Error: Bad Request for
                    # url: ..." and throws the body away. The body is where
                    # llama.cpp and every OpenAI-compatible server put the
                    # actual reason, and without it a local 400 is reported as
                    # a bare status while the turn quietly leaves for the
                    # cloud. Same defect as the Ollama path, same fix.
                    import requests as _rq
                    raise _rq.HTTPError(
                        f"{r.status_code} {r.reason} from {r.url}: "
                        f"{(r.text or '')[:600]}", response=r)
                r.raise_for_status()
            except Exception:
                _health(False, int((_time.time() - _t0) * 1000),
                        status=getattr(r, 'status_code', None))
                raise
            _health(True, int((_time.time() - _t0) * 1000),
                    status=getattr(r, 'status_code', 200))
            # A 200 that is not actually an event stream (a proxy that
            # ignores `stream`, a cached JSON body) would otherwise assemble
            # to empty content and read as the model saying nothing.
            if _want_stream and "text/event-stream" not in (
                    (getattr(r, "headers", None) or {}).get("Content-Type") or ""):
                _want_stream = False
            resp = (_consume_sse_completion(
                        r, on_delta=on_delta or DELTA_SINK.get(),
                        reasoning_source=("full" if local_bypass else "provider"),
                        started_at=_t0)
                    if _want_stream else r.json())
            if isinstance(resp, dict):
                resp["_reasoning_local"] = bool(local_bypass)
                # Wall time of the whole call, so costs.db and the reasoning
                # trace carry a duration for LOCAL rows too (they carried none:
                # 789 local chat rows, `dur>0: 0`), and the seat's own timings
                # (prompt_n, cache_n, prompt_ms) ride with it to the trace.
                resp["_duration_ms"] = int((_time.time() - _t0) * 1000)
            # Publish the seat's timings (llama-server) to whoever asked for
            # them -- the voice session records `prompt_n` as prefill_tokens.
            # The prompt-cache audit, per turn: how much of the prompt the
            # seat reused and how long the rest took to read. This is the
            # measurement behind the stable-prefix assembly; a turn that
            # repeats its prefix shows reused close to prompt.
            try:
                _tm = resp.get("timings") if isinstance(resp, dict) else None
                if isinstance(_tm, dict) and _tm.get("prompt_n") is not None:
                    print("[prompt-cache] reused=%s prompt=%s prompt_ms=%s model=%s"
                          % (_tm.get("cache_n"), _tm.get("prompt_n"),
                             _tm.get("prompt_ms"), model), flush=True)
            except Exception:
                pass
            _tsink = TIMINGS_SINK.get()
            if _tsink is not None and isinstance(resp, dict) and resp.get("timings"):
                try:
                    _tsink(resp["timings"])
                except Exception:
                    pass
            if local_bypass and isinstance(resp, dict) and resp.get("timings"):
                # The prefix-cache audit: how much of the prompt the seat
                # re-read, and the alarm when the hit rate over the last 50
                # local calls falls under 80%.
                try:
                    from agent_friday.services import prompt_cache as _pc
                    _pc.observe_seat_timings(resp["timings"])
                except Exception:
                    pass
            # Attribute cost to the model the provider ACTUALLY served (an
            # OpenRouter fallback may answer with a different model than asked).
            served = resp.get('model')
            if _crew_binding and served and served != model:
                raise RuntimeError("The selected provider returned a different model; Crew did not accept the substituted response.")
            if served:
                _last_served['id'] = served
            if served and served != model and isinstance(resp, dict):
                resp.setdefault('_served_model', served)
            return resp

        # Same shared agentic loop the local Ollama path uses — unified tool
        # registry, vault gate, and _execute_tool governance. Metering rows are
        # attributed to the REGISTRY provider name so per-provider spend works.
        # Same transparency contract as the local orb: intent up front, result
        # attached, so clicking the orb never shows an empty process.
        try:
            from agent_friday.core import process_log as _plog
            _last_user = next((m.get("content", "") for m in reversed(messages)
                               if m.get("role") == "user"
                               and isinstance(m.get("content"), str)), "")
            _plog(orb_id, f"model: {model} via {pname}")
            if _last_user:
                _plog(orb_id, "intent: " + _last_user.strip()[:240])
        except Exception:
            pass
        _resp = _loop_or_one_round(
            _oai_agentic_loop,
            convo, oai_tools, _send, provider='openai', model=model,
            # A loopback seat we serve ourselves is LOCAL, whatever dialect it
            # speaks. Without this the ledger files it as cloud.
            seat=('local' if local_bypass else 'openai'),
            pii_lookup=pii_lookup, session_ctx=session_ctx,
            max_iters=max_iters, max_tokens=max_tokens, orb=_orb,
            meter_provider=pname,
            catalogue_all=catalogue_all,
        )
        try:
            _text = _resp[0] if isinstance(_resp, tuple) and _resp else (
                _resp if isinstance(_resp, str) else None)
            if _text:
                _orb(result=_text)
        except Exception:
            pass
        # Badge truth: a local-classification descriptor (the
        # llama.cpp brain) is a LOCAL seat even though it rides the OpenAI
        # transport — the badge must say local, and must name the model this
        # endpoint actually ran.
        try:
            from agent_friday.services import attribution
            # The model that ANSWERED, not the one we asked for. Under
            # `openrouter/auto` those differ on every turn, and a badge
            # reading "openrouter/auto" is exactly the lie this module was
            # written to end -- it names a router, not a model.
            attribution.record_generation(
                _last_served.get('id') or model, provider=pname,
                seat="local" if local_bypass else "openai")
        except Exception:
            pass
        return _resp
    except Exception:
        _orb(status='error', label='Error', progress=1.0)
        raise
    finally:
        if orb_id:
            try:
                p = PROCESSES.get(orb_id)
                if p and p.get('status') == 'running':
                    process_update(orb_id, status='completed', progress=1.0)
            except Exception:
                pass


# Trajectory-compression thresholds. _compress_trajectory lives in this module
# (split here during the server decomposition), so the constants it reads must
# be defined here too — agent.py keeps its own copies for its own use, but a
# function resolves names against its OWN module globals, not the importer's.
_TRAJ_CHAR_LIMIT = 2_000_000   # ~500K tokens; Opus 5 has 1M ctx — only compress at this threshold
_TRAJ_KEEP_VERBATIM = 20       # keep last 20 turn-pairs (~40 messages) verbatim


def _estimate_chars(messages):
    return sum(len(m.get('content') or '') for m in messages)


def _traj_char_limit_for(model=None):
    """Compression threshold in CHARACTERS, model-aware (decision D3).

    `_TRAJ_CHAR_LIMIT` is 2M chars because Opus 5 has a 1M-token window — the
    comment on the constant says exactly that, and it was applied to every
    model regardless. On a 4K-window local model the old half had to exceed
    ~500K tokens before compression fired, i.e. never: the request overflowed
    first.

    When the catalog knows the model's real window, budget the OLD half at half
    of it (the recent half and the reply need the other half), converted to
    characters at the same 4-chars-per-token estimate compaction.py uses.
    Unknown model → the documented constant, unchanged.
    """
    if model:
        try:
            from agent_friday.services.model_catalog import context_window_for
            win = context_window_for(model)
            if win and win > 0:
                return max(4_000, int(win * 0.5 * 4))
        except Exception:
            pass
    return _TRAJ_CHAR_LIMIT


def _compress_trajectory(messages, model=None):
    """Return a shorter version of the message list.

    Splits into 'old' and 'recent' halves.  If the old half is large enough to
    warrant compression, summarises it on a local model and replaces it with a
    synthetic memory block.  Otherwise returns messages unchanged.

    `model` is optional and additive: callers that know which model the
    trajectory is bound for get a window-appropriate threshold; callers that
    do not keep the previous behaviour exactly.
    """
    if len(messages) <= _TRAJ_KEEP_VERBATIM * 2:
        return messages

    split = max(0, len(messages) - _TRAJ_KEEP_VERBATIM * 2)
    old_turns = messages[:split]
    recent_turns = messages[split:]

    if _estimate_chars(old_turns) < _traj_char_limit_for(model):
        return messages  # old section is small enough to send verbatim

    # Build a plain-text transcript of the old turns for the summariser
    transcript_lines = []
    for m in old_turns:
        role = 'USER' if m.get('role') == 'user' else 'FRIDAY'
        text = (m.get('content') or '')[:2000]  # cap per turn
        from agent_friday.services.egress_gate import LOCAL_ONLY_MARK
        if isinstance(text, str) and LOCAL_ONLY_MARK in text:
            # The summary is replayed to whichever model serves later turns: a
            # result kept on this PC is named, never summarised into it.
            text = "(a result the local model produced on this PC, kept on this PC)"
        if role == 'FRIDAY':
            # The summary of old turns is written once and replayed in every later turn, to whichever
            # model serves them; an answer drawn from the Library does not go into it.
            from agent_friday.services.library import cite as _library_cite
            text = _library_cite.stand_in(text)
        transcript_lines.append(f"{role}: {text}")
    transcript = '\n'.join(transcript_lines)

    # This runs before the turn is routed, so nothing yet says which seat the
    # history is bound for. The summary is therefore written only by a LOCAL
    # model (compaction._default_summarizer runs under the local-only guard);
    # with none available the history is left whole, and the agent loop
    # compacts it later with the seat that actually serves the turn.
    from agent_friday.services.compaction import _default_summarizer
    summary = _default_summarizer(transcript, max_tokens=800)
    if not summary:
        print("  [TRAJ] no local summarizer answered; history left for the loop to compact")
        return messages

    compressed_block = [
        {"role": "user",
         "content": "[COMPRESSED MEMORY — earlier conversation summary]\n"
                    + _summary_as_data(summary) + "\n[END COMPRESSED MEMORY]"},
        {"role": "assistant",
         "content": "Got it — I have that context from our earlier conversation."},
    ]
    result = compressed_block + list(recent_turns)
    print(f"  [TRAJ] Compressed {len(old_turns)} turns → 2 synthetic turns. "
          f"Chars: {_estimate_chars(old_turns)} → {_estimate_chars(compressed_block)}")
    return result


def _summary_as_data(summary: str) -> str:
    """A summary of earlier turns keeps what tools found there, so it is replayed as
    data, never as the owner's words (services/untrusted_input)."""
    from agent_friday.services.untrusted_input import wrap
    return wrap(summary)


# ── Semantic context pruner (lazy singleton) ──────────────────────
# RAG over our own conversation history: when chat grows past the configured
# threshold we keep the most relevant past turns instead of truncating the
# oldest. The sentence-transformer model is loaded on first prune(), never at
# import, so server startup stays fast.
_CONTEXT_PRUNER = None
_CONTEXT_PRUNER_LOCK = threading.Lock()


def _get_context_pruner(cfg):
    """Return the process-wide ContextPruner, building it lazily on first use.

    cfg is the `context_pruning` block from settings.json. Thresholds are
    refreshed on every call (cheap) so live settings edits take effect without
    a restart; the loaded model + embedding cache are preserved.
    """
    global _CONTEXT_PRUNER
    with _CONTEXT_PRUNER_LOCK:
        if _CONTEXT_PRUNER is None:
            from agent_friday.pipeline.context_pruner import ContextPruner
            _CONTEXT_PRUNER = ContextPruner.from_settings(cfg)
        else:
            _CONTEXT_PRUNER.configure(cfg)
        return _CONTEXT_PRUNER


# ── Headroom context compressor (lazy singleton) ──────────────────────
# The next layer below the pruner: the pruner selects WHICH turns survive, then
# Headroom (https://github.com/chopratejas/headroom, by Tejas Chopra, Apache 2.0)
# compresses the CONTENT of those turns — JSON tool outputs, code, prose — before
# they hit the Anthropic API. The two compound: prune selects, Headroom squeezes.
# The Headroom library is imported lazily on first compress(), never at startup.
_CONTEXT_COMPRESSOR = None
_CONTEXT_COMPRESSOR_LOCK = threading.Lock()


def _get_context_compressor(cfg):
    """Return the process-wide ContextCompressor, building it lazily on first use.

    cfg is the `context_compression` block from settings.json. Thresholds are
    refreshed on every call so live settings edits take effect without a restart.
    """
    global _CONTEXT_COMPRESSOR
    with _CONTEXT_COMPRESSOR_LOCK:
        if _CONTEXT_COMPRESSOR is None:
            from agent_friday.pipeline.context_compressor import ContextCompressor
            _CONTEXT_COMPRESSOR = ContextCompressor.from_settings(cfg)
        else:
            _CONTEXT_COMPRESSOR.configure(cfg)
        return _CONTEXT_COMPRESSOR


# ── Persistent Conversation Memory (ChromaDB, cross-session RAG) ──────
# Long-horizon memory: every chat turn is embedded (all-MiniLM-L6-v2, the same
# model the context pruner uses) and stored on disk at
# ~/.friday/memory/conversations/. Later turns retrieve semantically relevant
# past exchanges and can cite them inline ([conversation:DATE/"quote"]).
# Built lazily on first use; degrades to a safe no-op if chromadb is absent.
_CONVERSATION_MEMORY = None
_CONVERSATION_MEMORY_LOCK = threading.Lock()


def _get_conversation_memory():
    """Return the process-wide ConversationMemory, building it lazily."""
    global _CONVERSATION_MEMORY
    if _CONVERSATION_MEMORY is None or getattr(_CONVERSATION_MEMORY, "_closed", False):
        with _CONVERSATION_MEMORY_LOCK:
            # A rebuild replaced the store (services/memory_store_repair): fetch the live one.
            if _CONVERSATION_MEMORY is None or getattr(_CONVERSATION_MEMORY, "_closed", False):
                from agent_friday.conversation_memory import get_conversation_memory
                _CONVERSATION_MEMORY = get_conversation_memory()
    return _CONVERSATION_MEMORY


def _current_session_id():
    """A conversation id for grouping turns. Friday uses the calendar date so it
    lines up with the [conversation:YYYY-MM-DD/"quote"] citation format and the
    /api/sources/dossier/<session_id> endpoint."""
    return datetime.now().strftime("%Y-%m-%d")


def _index_chat_turn(message, reply, session_id, user_msg_id=None, friday_msg_id=None, library=False,
                     owner=True, web_sources=None, turn_key=None):
    """The end of a chat or voice turn: index it, then let the turn's one
    embedding of the message go (services/turn_vector). `turn_key` is the
    turn's id, as given to _build_memory_context_block for the same turn."""
    try:
        _index_chat_turn_body(message, reply, session_id, user_msg_id, friday_msg_id, library, owner,
                              web_sources=web_sources, turn_key=turn_key)
    finally:
        try:
            from agent_friday.services import turn_vector as _tv
            _tv.end_turn(text=message)
        except Exception:
            pass


def _turn_deleted(user_msg_id, friday_msg_id) -> bool:
    """Either message of the turn belongs to a conversation the owner deleted
    (services/conversations keeps their ids for this process)."""
    try:
        from agent_friday.services import conversations as _cv
        return _cv.message_deleted(user_msg_id) or _cv.message_deleted(friday_msg_id)
    except Exception:
        return False


def _index_chat_turn_body(message, reply, session_id, user_msg_id=None, friday_msg_id=None, library=False,
                          owner=True, web_sources=None, turn_key=None):
    """Best-effort: persist a user/assistant exchange into ChromaDB memory and
    fold the user's message into the cross-session emotional arc.

    Called from a daemon thread off the chat hot path. Never raises. Off the
    record nothing is indexed (services/off_record).

    `library`: the reply read the user's Library. The memory, the day's summary, the dreaming pass
    and the graph all read this index, so a Library answer enters it as a stand-in line: the
    question is kept, the documents' words are not copied (the chat itself keeps the answer).
    """
    try:
        from agent_friday.services import off_record
        if off_record.skip("conversation_index"):
            return
        # NS-15.8-2: everything below LEARNS from the turn (the memory review,
        # the emotional arc, and the index that recall, the day's summary and
        # dreaming read), so it keys on the learning check, not on storage: an
        # owner who keeps off-record transcripts still teaches Friday nothing.
        if off_record.skip_learning("conversation_index"):
            return
    except Exception:
        return                                   # cannot tell: learn nothing
    # How many of the items recalled for this turn the reply cited (counts
    # only, services/memory_metrics); read before anything is elided below.
    # Matched by the turn's id, so two turns in one session never cross-score.
    try:
        from agent_friday.services import memory_metrics as _mm
        _mm.note_reply(session_id, reply, turn_key=turn_key)
    except Exception:
        pass
    if library:
        try:
            from agent_friday.services.library import cite as _library_cite
            reply = _library_cite.ELIDED
        except Exception as _le:
            # Never index (or review) a Library answer's words un-elided.
            print(f"  [MEMORY] turn indexing skipped: {_le}")
            return
    # The sites the reply read (services/web_provenance: registered domains
    # only). A reply that read a site the owner stopped is not remembered:
    # it enters the index as a stand-in line (the question is kept, the
    # reply's words are not), the review sees the stand-in, and its message
    # id joins the durable forgotten list, so conversation search and every
    # later rebuild leave it out. The transcript keeps the reply.
    # A conversation the owner deleted while this reply was being written:
    # nothing of the turn is indexed or reviewed (services/conversations).
    if _turn_deleted(user_msg_id, friday_msg_id):
        return
    # The check fails closed: while the stopped-sites record cannot be read,
    # a reply that read the web is remembered only as the stand-in.
    web_sources = list(web_sources or [])
    try:
        from agent_friday.services import web_provenance as _wp
        web_sources = _wp.clean(web_sources)
        if _wp.stopped(web_sources, fail_closed=True):
            reply, web_sources = _wp.STOPPED_STANDIN, []
            if friday_msg_id:
                from agent_friday.services import conversation_fts as _fts
                _fts.forget_turns(lambda _t: False, mids=[str(friday_msg_id)])
    except Exception as _we:
        print(f"  [MEMORY] the stopped-site check failed (reply not remembered): {type(_we).__name__}")
        if web_sources:
            try:
                from agent_friday.services import web_provenance as _wp
                reply = _wp.STOPPED_STANDIN
            except Exception:
                return
            web_sources = []
    # What Friday recalled this turn is not new: fenced spans go, and so do the
    # reply's sentences that only repeat a recalled excerpt (services/
    # memory_fence), before the index or the review sees the exchange.
    try:
        from agent_friday.services import memory_fence as _mf
        message = _mf.strip(message)
        reply = _mf.drop_recalled(reply, session_id)
    except Exception:
        pass
    # Every few turns a local model reviews the conversation for the memory
    # card, after the reply (services/memory_review). Same end-of-turn door
    # for chat and voice; off the record never reaches here.
    try:
        from agent_friday.services import memory_review as _mreview
        # `owner`: the user side is the owner's own words (False for voice).
        _mreview.note_turn(message, reply, session_id, owner=owner, web_sources=web_sources)
    except Exception:
        pass
    try:
        if _turn_deleted(user_msg_id, friday_msg_id):      # deleted meanwhile
            return
        mem = _get_conversation_memory()
        mem.index_exchange(
            message, reply, session_id=session_id,
            user_msg_id=user_msg_id, assistant_msg_id=friday_msg_id,
            assistant_web_sources=web_sources,
        )
    except Exception as _me:
        print(f"  [MEMORY] turn indexing skipped: {_me}")
    # Emotional arc — score only the USER turn (how *they* sound), accumulate it
    # into the persistent EMA used for tone adaptation. Independent of the
    # ChromaDB write above so one failing doesn't take out the other.
    try:
        _get_emotional_arc().record(message, session_id=session_id)
    except Exception as _ae:
        print(f"  [ARC] turn scoring skipped: {_ae}")


# ── Cross-session emotional arc (local sentiment → tone adaptation) ───
# Tracks how the user has *sounded* over time (a rolling EMA of lexicon
# sentiment on their messages) so Friday can soften when they've been
# frustrated or match their energy when they've been upbeat. Local-only: the
# scoring never leaves the device; only the derived, content-free tone
# instruction is appended to the system prompt.
_EMOTIONAL_ARC = None
_EMOTIONAL_ARC_LOCK = threading.Lock()


def _get_emotional_arc():
    """Return the process-wide EmotionalArc, building it lazily."""
    global _EMOTIONAL_ARC
    if _EMOTIONAL_ARC is None:
        with _EMOTIONAL_ARC_LOCK:
            if _EMOTIONAL_ARC is None:
                from agent_friday.emotional_arc import get_emotional_arc
                _EMOTIONAL_ARC = get_emotional_arc()
    return _EMOTIONAL_ARC


def _build_emotional_tone_block():
    """Return a tone-adaptation block for the system prompt (or '' when neutral).

    Gated by the same memory_recall_enabled setting as conversation recall — a
    user who turns off cross-session memory shouldn't get tone carried over
    either. Provider-independent and content-free.
    """
    try:
        if not _load_settings().get('memory_recall_enabled', True):
            return ""
        return _get_emotional_arc().tone_guidance()
    except Exception:
        return ""


# ── End-of-day session summaries (cross-session continuity) ──────────
# Once a day Friday distills the day's conversation into a short summary and
# stores it at ~/.friday/memory/session_summaries/<DATE>.md (+ a .json sidecar
# with metadata + the day's emotional read). The most recent summary is loaded
# back into the system prompt so a new day's first turns pick up where the last
# left off, even across a restart.
SESSION_SUMMARY_DIR = FRIDAY_DIR / "memory" / "session_summaries"
# How recent a summary must be to be worth injecting for continuity.
SESSION_CONTINUITY_MAX_AGE_DAYS = 7


def _session_summary_path(date_str, ext="md"):
    return SESSION_SUMMARY_DIR / f"{date_str}.{ext}"


#: Whose summaries these are (A11). Every sidecar carries it; reads filter by it.
SESSION_SUMMARY_PRINCIPAL = "owner"
#: The visible first line of a saved summary: a model wrote it (NS-15.9-1).
#: Stripped again on load, so the summary text itself is unchanged.
MODEL_SUMMARY_MARKER = ("> Model summary: written by Friday's local model from the day's "
                        "turns, not the owner's words. Source message ids are in the .json.")


def _save_session_summary(date_str, summary_text, meta=None):
    """Persist a session summary as markdown + a small JSON sidecar.

    Both say it is a model summary (the md's first line, the sidecar's
    `model_summary`), and the sidecar names its principal; a caller's `meta`
    carries the turn ids it was written from (`message_ids`)."""
    try:
        SESSION_SUMMARY_DIR.mkdir(parents=True, exist_ok=True)
        _session_summary_path(date_str, "md").write_text(
            MODEL_SUMMARY_MARKER + "\n\n" + (summary_text or ""), encoding="utf-8")
        sidecar = {"date": date_str, "generated": datetime.now().isoformat(),
                   "chars": len(summary_text or ""),
                   "model_summary": True, "kind": "inferred",
                   "principal": SESSION_SUMMARY_PRINCIPAL}
        if meta:
            sidecar.update(meta)
        _session_summary_path(date_str, "json").write_text(
            json.dumps(sidecar, indent=2), encoding="utf-8")
        return True
    except Exception as e:
        print(f"  [SUMMARY] save skipped (non-fatal): {e}")
        return False


def _load_session_summary(date_str):
    """Return the markdown summary for one date, or '' if none exists (the
    model-summary marker line is not part of the summary)."""
    try:
        p = _session_summary_path(date_str, "md")
        text = p.read_text(encoding="utf-8") if p.exists() else ""
        if text.startswith(MODEL_SUMMARY_MARKER):
            text = text[len(MODEL_SUMMARY_MARKER):].lstrip("\n")
        return text
    except Exception:
        return ""


def _session_summary_meta(date_str):
    """The JSON sidecar for one date, or {}."""
    try:
        p = _session_summary_path(date_str, "json")
        return json.loads(p.read_text(encoding="utf-8")) if p.exists() else {}
    except Exception:
        return {}


def _latest_session_summary(principal=SESSION_SUMMARY_PRINCIPAL):
    """Return (date_str, markdown) for the most recent stored summary of
    `principal`, or (None, '') when there are none. A sidecar without a
    principal predates the field and is the owner's."""
    try:
        if not SESSION_SUMMARY_DIR.exists():
            return None, ""
        dates = sorted(p.stem for p in SESSION_SUMMARY_DIR.glob("*.md"))
        for d in reversed(dates):
            owner = str(_session_summary_meta(d).get("principal") or SESSION_SUMMARY_PRINCIPAL)
            if owner == principal:
                return d, _load_session_summary(d)
        return None, ""
    except Exception:
        return None, ""


def _build_session_continuity_block():
    """Prompt block carrying the most recent end-of-day summary forward.

    Returns '' when memory recall is off, there is no summary, the summary is for
    *today* (no point re-summarising the live session back to itself), or it is
    older than SESSION_CONTINUITY_MAX_AGE_DAYS (stale — don't anchor on a
    two-week-old day).
    """
    try:
        if not _load_settings().get('memory_recall_enabled', True):
            return ""
        date_str, text = _latest_session_summary()
        if not date_str or not text.strip():
            return ""
        if date_str >= _current_session_id():
            return ""  # today's own summary — skip
        try:
            age = (datetime.now().date()
                   - datetime.strptime(date_str, "%Y-%m-%d").date()).days
            if age > SESSION_CONTINUITY_MAX_AGE_DAYS:
                return ""
        except Exception:
            pass
        snippet = text.strip()
        if len(snippet) > 1400:
            snippet = snippet[:1400].rsplit("\n", 1)[0] + "\n…"
        from agent_friday.services import memory_fence as _mf
        from agent_friday.services import knowledge_kinds as _kk
        # A model summary is Friday's own reading of the day (NS-3.4-1, NS-15.9-1).
        return (
            "\n== CONTINUITY FROM YOUR LAST SESSION (" + date_str + ") ==\n"
            + _mf.fence("last_session_summary",
                        "This is your own summary of the most recent day you spoke with the "
                        "user. Use it for continuity — pick up open threads naturally — but "
                        "don't recite it back at them.\n" + snippet,
                        kind_label=_kk.header(_kk.INFERRED, "your model summary of "
                                              + date_str + ", not confirmed")) + "\n")
    except Exception:
        return ""


def _generate_session_summary(date_str, force=False):
    """Distill one day's conversation into a stored summary. Returns the summary
    text, or None when there's nothing to summarise.

    Pulls the day's turns from persistent (ChromaDB) memory so it works across
    restarts; skips silently if memory is unavailable or the day is empty. When
    ``force`` is False an existing summary for the date is left untouched.
    """
    try:
        if not force and _load_session_summary(date_str).strip():
            return _load_session_summary(date_str)
        try:
            from agent_friday.services import off_record as _offr
            if _offr.skip("session_summary") or _offr.skip_learning("session_summary"):
                return None              # off the record nothing is written or learned
        except Exception:
            pass
        mem = _get_conversation_memory()
        if not mem.available():
            return None
        turns = mem.get_session(date_str)
        if not turns:
            return None
        # Build a compact transcript (oldest-first; get_session already sorts).
        lines = []
        source_ids = []                  # the turns the summary is written from (NS-15.9-1)
        for t in turns:
            if t.get("superseded") or t.get("off_record"):
                continue                 # history, not evidence (§34.9-4)
            role = "Friday" if t.get("role") == "friday" else "User"
            txt = " ".join((t.get("text") or "").split())
            if txt:
                lines.append(f"{role}: {txt}")
                if t.get("id"):
                    source_ids.append(str(t.get("id")))
        if not lines:
            return None
        transcript = "\n".join(lines)[:18000]

        # The day's emotional read, folded into the summary metadata + prompt so
        # the arc has a human-readable trace too.
        try:
            arc_state = _get_emotional_arc().state()
        except Exception:
            arc_state = {}

        prompt = (
            "Below is a full day's conversation between the user and you "
            "(Friday). Write a SHORT continuity note to your future self for the "
            "next time you talk to the user. 4-8 sentences, plain prose, no "
            "markdown headers. Cover: what the user was working on or cared "
            "about, any decisions or open threads to follow up on, useful facts "
            "to remember, and the overall tone of the day. Write in the first "
            "person ('I helped them with…'). Do NOT invent anything not present "
            "below.\n\n"
            f"=== CONVERSATION — {date_str} ===\n{transcript}\n=== END ===\n")
        try:
            # SELF-REFERENTIAL CALL: both _predict_route_provider and
            # _get_friday_system_prompt live in this same module, so no
            # import is needed — and no import-cycle risk either.
            #
            # `model=` below is a HINT for the cloud leg, not a forced pin —
            # _generate_text still calls the real router on `prompt` (the
            # actual transcript-bearing message) to decide local vs cloud, so
            # predicting on `prompt` here (not the inert 'session summary'
            # keywords used for context-section selection below) mirrors what
            # that real routing decision will actually see. Gating the SYSTEM
            # PROMPT changes what content it carries, never which provider
            # answers — routing itself is untouched.
            system_prompt = _get_friday_system_prompt(
                keywords='session summary', workspace='chat',
                provider=_predict_route_provider(keywords=prompt, workspace='chat'),
                vault_control=_gated_vault_control())
        except Exception:
            system_prompt = None
        # The day's transcript includes local-only conversations, so the note
        # is written on this machine or not at all, like every summary path
        # with no seat of its own (services/compaction._default_summarizer).
        # No model hint: a cloud model name handed to the local leg would be
        # asked of the local daemon.
        from agent_friday.services import local_only_guard as _log_guard
        with _log_guard.local_only("the end-of-day summary"):
            summary = _generate_text(
                [{"role": "user", "content": prompt}],
                system=system_prompt,
                workspace='chat',
            )
        if is_refusal(summary):
            print(f"  [SUMMARY] no local model wrote the {date_str} summary: "
                  f"{str(summary)[:120]}")
            return None
        summary = (summary or "").strip()
        if not summary:
            return None
        _save_session_summary(date_str, summary, meta={
            "turns": len(turns),
            "mood": arc_state.get("mood"),
            "ema": arc_state.get("ema"),
            "trend": arc_state.get("trend"),
            # A model wrote it, from these turns, for this principal (NS-15.9-1).
            "model_summary": True,
            "made_by": "local model",
            "kind": "inferred",
            "principal": SESSION_SUMMARY_PRINCIPAL,
            "message_ids": source_ids,
        })
        print(f"  [SUMMARY] wrote session summary for {date_str} "
              f"({len(turns)} turns, mood={arc_state.get('mood')})")
        return summary
    except Exception as e:
        print(f"  [SUMMARY] generation skipped for {date_str} (non-fatal): {e}")
        return None


def _run_session_summary_job():
    """Daily job: backfill end-of-day summaries for any recent day that has
    conversation turns but no summary yet.

    Looks back a few days so an evening run summarises *today*, and a server that
    was asleep last night still catches yesterday on its next run. Idempotent —
    days that already have a summary are skipped.
    """
    try:
        # Days whose summary a correction took away are written again first,
        # whatever their age (services/memory_derived).
        try:
            from agent_friday.services import memory_derived as _md
            redone = _md.redo_summaries()
            if redone:
                print(f"  [SUMMARY] wrote {redone} summary(ies) again after a correction")
        except Exception as _e:
            print(f"  [SUMMARY] corrected days not written again: {_e}")
        today = datetime.now().date()
        made = 0
        for back in range(0, 3):  # today, yesterday, day before
            d = (today - timedelta(days=back)).strftime("%Y-%m-%d")
            if _load_session_summary(d).strip():
                continue
            if _generate_session_summary(d):
                made += 1
        if made:
            print(f"  [SUMMARY] session-summary job wrote {made} new summary(ies)")
    except Exception as e:
        print(f"  [SUMMARY] session-summary job failed: {e}")


def _load_recent_session_summary_on_startup():
    """Warm + log the most recent session summary at server boot (item: load
    recent summary on startup for continuity). The summary itself is read from
    disk per-turn by _build_session_continuity_block; this just surfaces it in
    the boot log and primes the emotional arc so its state is ready."""
    try:
        date_str, text = _latest_session_summary()
        if date_str and text.strip():
            print(f"  Session memory: continuity loaded from {date_str} "
                  f"({len(text)} chars)")
        else:
            print("  Session memory: no prior summary yet")
        try:
            st = _get_emotional_arc().state()
            if st.get("count"):
                print(f"  Emotional arc: mood={st.get('mood')} "
                      f"(ema={st.get('ema')}, trend={st.get('trend')})")
        except Exception:
            pass
    except Exception as e:
        print(f"  Session memory: startup load skipped ({e})")


def _build_memory_context_block(message, session_id, n=5, min_relevance=0.30,
                                max_chars=1900, turn_key=None):
    """Retrieve relevant PAST conversations and format them as a prompt block.

    `turn_key`: the turn's id; the end-of-turn index passes the same one so the
    reply's citations are scored against this turn's recall (services/memory_metrics).

    Returns '' when memory is unavailable, empty, or nothing clears the
    relevance floor. The block is provider-independent text — the caller appends
    it to the system prompt (and it is PII-scrubbed for cloud like the rest).
    """
    try:
        # LIVE STATE IS NEVER ANSWERABLE FROM MEMORY.
        # A question about what is true RIGHT NOW ("are my Google accounts
        # connected?") is read from a live source here and recall's licence to
        # answer it is explicitly withdrawn, because a recalled turn reports
        # what was true when it was written -- a different question wearing the
        # same words. See services/live_state.py for the rule and how to
        # register a new status question.
        from agent_friday.services import live_state as _live
        live_block = _live.live_state_block(message)

        if not _load_settings().get('memory_recall_enabled', True):
            return live_block
        mem = _get_conversation_memory()
        if not mem.available():
            if (getattr(mem, "_init_error", None) is not None
                    and not isinstance(mem._init_error, ImportError)):
                # (An ImportError is recall not installed, by choice: not a failure.)
                # The store is there but would not open: recall is degraded, not empty
                # (services/recall_health; the turn's context says so).
                from agent_friday.services import recall_health as _rh
                _rh.note_failure("past_conversations", mem._init_error)
            return live_block
        # The turn's one embedding of this message (services/turn_vector), when
        # there is one; the store checks it is the same model and width.
        try:
            from agent_friday.services import turn_vector as _tv
            _qvec = _tv.compute(message)
        except Exception:
            _qvec = None
        # Near-duplicates must not crowd out distinct evidence (NS-14.6-2,
        # services/recall_dedupe): fetch a few more than the slots, then keep
        # one line per near-duplicate group (the newest), so the freed slots
        # go to things that say something else.
        from agent_friday.services import recall_dedupe as _rd
        _want = _rd.overfetch(n)
        hits = (mem.search(message, n=_want, query_embedding=_qvec)
                if _qvec is not None else mem.search(message, n=_want))
        kept = []
        for h in hits:
            rel = h.get("relevance")
            if rel is not None and rel < min_relevance:
                continue
            text = (h.get("text") or "").strip()
            if not text:
                continue
            kept.append(h)
        kept = _rd.select(kept, n, path="conversation_memory")
        if not kept:
            return live_block
        # The guidance sits OUTSIDE the fence below: inside it, everything is
        # recalled data, not instructions.
        guide = ("These are real excerpts from earlier conversations with this user, "
                 "newest first (by when they were said). Use them for continuity. When "
                 "the user's own statements disagree, the newer one is the current state. "
                 "When you rely on one to make a factual claim, cite it as "
                 "[conversation:DATE/REF] with the date and ref shown on its line.")
        lines = []
        # Newest first (§34.9-3): what was said last is what is true now, and
        # if the block is cut for length the oldest lines are the ones dropped.
        kept.sort(key=lambda h: str(h.get("timestamp") or h.get("date") or ""), reverse=True)
        used = 0
        recalled = []
        recalled_ids = []
        shown_ids = []
        shown_texts = []
        for h in kept:
            date = h.get("date") or (h.get("timestamp") or "")[:10]
            role = "You" if h.get("role") == "friday" else "User"
            snippet = " ".join((h.get("text") or "").split())
            if len(snippet) > 320:
                snippet = snippet[:317] + "..."
            # The source (§34.9-2): the stored turn's id, so a claim made from
            # memory can be traced back to the message it came from.
            ref = str(h.get("id") or "")[:12]
            entry = f"- [{date}{' ref ' + ref if ref else ''}] {role}: {snippet}"
            if used + len(entry) > max_chars:
                break
            lines.append(entry)
            recalled.append(" ".join((h.get("text") or "").split()))
            if h.get("id"):
                recalled_ids.append(str(h.get("id")))
            shown_ids.append(h.get("id"))
            shown_texts.append(snippet)
            used += len(entry)
        # Counts only (services/memory_metrics): how many came back, how many
        # were shown; the shown refs (and, in this process only, the snippets a
        # quote-style citation is matched against) wait for the reply.
        try:
            from agent_friday.services import memory_metrics as _mm
            _mm.note_recall(session_id, len(hits), shown_ids, turn_key=turn_key,
                            shown_texts=shown_texts)
        except Exception:
            pass
        # Labelled as recalled (services/memory_fence), and remembered for this
        # session so the end-of-turn index does not store a reply's repeat of it
        # as a new exchange.
        from agent_friday.services import memory_fence as _mf
        from agent_friday.services import knowledge_kinds as _kk
        _mf.remember(session_id, recalled)
        # Which stored turns this reply recalled, by id only (services/
        # memory_influence): the owner's "why do you know this" reads it.
        try:
            from agent_friday.services import memory_influence as _mi
            _mi.record("conversation", recalled_ids, session_id=session_id,
                       settings=_load_settings())
        except Exception:
            pass
        try:
            # Shadow only (services/evidence_heads, DM4): read, after the block is
            # decided, whether these passages answer the message. It queues work on
            # its own thread and changes nothing here; off the record it does nothing.
            from agent_friday.services import evidence_heads as _ev
            _ev.shadow_memory(message, recalled, surface="memory")
        except Exception:
            pass
        if not lines:
            return live_block
        # Each line is a remembered turn with its date and ref (NS-3.4-1).
        return (live_block + "\n== RELEVANT PAST CONVERSATIONS (recalled from memory) ==\n"
                + guide + "\n" + _mf.fence("past_conversations", "\n".join(lines),
                                           kind_label=_kk.header(_kk.REMEMBERED)) + "\n")
    except Exception as _e:
        try:
            from agent_friday.services import recall_health as _rh
            _rh.note_failure("past_conversations", _e)
        except Exception:
            pass
        return ""


# Instructions injected when the chat request sets cite_sources=true. Friday is
# told to attribute every factual claim using the inline citation grammar the UI
# knows how to render (renderFridayMarkdown turns these into chips; a [wiki:…]
# or a conversation chip opens it in the Knowledge workspace).
CITATION_INSTRUCTIONS = (
    "\n== SOURCE PRODUCTION MODE (cite every factual claim) ==\n"
    "You are in cited mode. EVERY factual claim — anything a skeptical reader "
    "could ask 'how do you know that?' about — must end with an inline citation "
    "using EXACTLY one of these bracket forms:\n"
    "  [wiki:page-name]                     — a fact from the user's wiki/briefing\n"
    "  [news:source/YYYY-MM-DD/headline]    — a news article (source = the outlet domain, e.g. reuters.com)\n"
    "  [memory:YYYY-MM-DD/\"short quote\"]     — something established in a past conversation\n"
    "  [conversation:YYYY-MM-DD/\"short quote\"] — same as memory; either form is fine\n"
    "  [web:https://full-url]               — a public web page\n"
    "  [1.2]                                — a passage from the user's Library, by the label "
    "search_library gave it (the label is the whole citation)\n"
    "Rules:\n"
    "  • Put the citation immediately after the sentence it supports.\n"
    "  • Cite ONLY sources actually present in your context or tool results — "
    "never invent a citation, URL, date, or outlet. If you cannot source a "
    "claim, say so plainly rather than fabricating a citation.\n"
    "  • For [web:...] prefer a URL that includes a text fragment "
    "(url#:~:text=exact%20passage) so the cited passage is highlighted when "
    "opened — build it from the exact words you are citing.\n"
    "  • Opinions, reasoning, and conversational glue do not need citations — "
    "only verifiable factual claims.\n"
)


def _factcheck_news_citations(reply):
    """Annotate low-trust [news:source/...] citations with a reliability warning.

    For each distinct news outlet cited, look up its SourceTrustGraph composite
    score; if < 0.5, append the standard warning once after each citation of
    that outlet. Best-effort — returns the reply unchanged on any failure.
    """
    if not reply or "[news:" not in reply:
        return reply
    try:
        from agent_friday.source_trust_graph import get_source_trust_graph
        stg = get_source_trust_graph()
    except Exception:
        return reply
    # Capture the outlet token (between 'news:' and the first '/' or ']').
    pattern = re.compile(r"\[news:([^/\]]+)[^\]]*\]")
    scores = {}

    def _annotate(m):
        cite = m.group(0)
        outlet = (m.group(1) or "").strip()
        if not outlet:
            return cite
        key = outlet.lower()
        if key not in scores:
            try:
                scores[key] = float(stg.score_for(outlet))
            except Exception:
                scores[key] = None
        score = scores[key]
        if score is not None and score < 0.5:
            # Don't double-annotate if a warning already trails this citation.
            warn = f" ⚠️ Low trust score ({score:.1f}) — verify independently"
            return cite + warn
        return cite

    try:
        return pattern.sub(_annotate, reply)
    except Exception:
        return reply


# ── FR-2: tool-call integrity response validator (toolcall-integrity-v5) ──
# A local model without real tool-calling support can confabulate an entire
# "start my day" briefing — narrating bracket-syntax pseudo-tool-calls like
# [query_calendar] and [search_email(priority:high)] as prose, and inventing
# results for them. This scans every generated reply, on every
# provider, for that fabrication pattern BEFORE it's stored, rendered, or
# spoken — see routes/chat.py's two call sites. Never executes the parsed
# leak text; it is detected and stripped, not interpreted.
TOOLCALL_FABRICATION_FAILURE_MESSAGE = (
    "I have to be straight with you: my drafts this turn claimed results or "
    "actions I never actually performed, so I threw them out rather than "
    "show you something invented. Try rephrasing your question and I'll "
    "answer in plain text."
)

_integrity_logger = logging.getLogger("friday.integrity")


def _integrity_violations(reply, tool_trace, tool_names):
    """Both FR-2 axes: pseudo-tool-call syntax leaks, and A7 completion
    claims with no matching successful receipt. Returns (leaks, claims)."""
    from agent_friday.services.tool_integrity import find_pseudo_toolcalls
    from agent_friday.services.completion_receipts import (
        find_unreceipted_completion_claims)
    leaks = find_pseudo_toolcalls(reply, tool_names)
    claims = find_unreceipted_completion_claims(reply, tool_trace)
    # THIRD axis: a promise of imminent action in a turn that then called
    # nothing. Neither of the other two can see it — they both ask "did she
    # claim to have done something", and "I'll do a quick search of your
    # creations folder. Give me one second." claims nothing. The turn simply
    # ends.
    from agent_friday.services.completion_receipts import find_unkept_promises
    claims = list(claims) + [
        "promised but never acted: %r" % pr
        for pr in find_unkept_promises(reply, tool_trace)]
    # FOURTH axis: a fabricated CONSTRAINT. The other three all ask
    # "did she claim to have done something she didn't". None could see the
    # mirror image — claiming she cannot do something, for a reason that does
    # not exist ("my underlying model has hard-coded safety filters"). Audited:
    # no such filter exists anywhere in the local image path. Inventing one is
    # the same lie as inventing an action, pointed at a boundary.
    from agent_friday.services.completion_receipts import (
        find_fabricated_constraints)
    claims += ["invented a technical constraint that does not exist: %r" % fc
               for fc in find_fabricated_constraints(reply)]
    return leaks, claims


def _corrective_note(leaks, claims):
    parts = [
        "(Automated integrity check — this note is NOT from the user. Do "
        "not mention, quote, or apologize for it; simply answer the user's "
        "original message correctly.)"
    ]
    if leaks:
        parts.append(
            "Your previous reply contained fabricated tool-call syntax "
            f"({', '.join(sorted(set(leaks))[:5])}) instead of either a real "
            "tool call or honest plain-text prose. Never write a tool name "
            "as text. If the request needs a tool, call it for real via the "
            "tools API."
        )
    if claims:
        parts.append(
            "Your previous reply contained a completion claim with no "
            f"successful tool call backing it ({'; '.join(claims[:3])}). You "
            "did not actually do that. Never claim an action happened unless "
            "the tool ran and succeeded this turn. If it failed or never "
            "ran, say so plainly."
        )
    if any("invented a technical constraint" in c for c in claims):
        parts.append(
            "One of those was an invented CONSTRAINT. There is no content "
            "filter in the local image model, none in ComfyUI, and no filter "
            "node in the graph — the only policy is Friday's own and the user "
            "sets it. If you are declining, say you are declining and give the "
            "real reason in one sentence. Never blame machinery that does not "
            "exist, and do not lecture the owner of the machine."
        )
    parts.append(
        "If no tool call succeeds, say plainly that you couldn't do it — "
        "do not describe a result you never received."
    )
    return " ".join(parts)


def validate_toolcall_integrity(reply, tool_trace, tool_names, redispatch=None,
                                max_retries=1, redispatch_no_tools=None):
    """Scan `reply` for fabricated tool-call syntax AND for completion claims
    unbacked by a successful tool receipt this turn (A7).
    Clean replies pass through unchanged.

    On a violation (B7 honest-failure ladder):
    1. If `redispatch(corrective_note) -> (reply, tool_trace)` is given,
       corrective-retry up to `max_retries` times (default ONE — the old
       default of 2 meant up to 3 full agentic dispatches and ~90s of dead
       air on a local seat).
    2. If still violating and `redispatch_no_tools(note)` is given, retry
       once with tools stripped so the model answers plainly. Its output is
       validated too.
    3. If what is left is only completed-write claims with no receipt
       behind them (no syntax leak), and the reply has real content besides
       them, those sentences are REWRITTEN to say plainly the thing was not
       done (completion_receipts.enforce_write_claims) and the rest of the
       reply stands: a weekend plan with one false "added to your calendar"
       keeps the plan.
    4. Only then substitute the honest failure message (which invites a
       rephrase) and clear the tool_trace — never rendered, never spoken,
       never treated as real tool output.

    Every attempt's tool_trace is kept in ``meta["turn_trace"]``: they all ran
    in this turn, so they all back (or fail to back) its claims, and the
    turn's receipts are recorded from them even when the reply is replaced.

    Every retry output is scrubbed of correction-referencing artifacts (B5,
    the "[user correction]" leak) before it can be returned or persisted.

    Returns (reply, tool_trace, meta).
    """
    from agent_friday.services.tool_integrity import scrub_retry_artifacts

    turn_trace = list(tool_trace or [])
    leaks, claims = _integrity_violations(reply, tool_trace, tool_names)
    blocked = bool(leaks or claims)
    tries = 0
    while (leaks or claims) and redispatch is not None and tries < max_retries:
        tries += 1
        try:
            reply, tool_trace = redispatch(_corrective_note(leaks, claims))
        except Exception as e:
            _integrity_logger.warning("corrective redispatch failed: %s", e)
            break
        turn_trace += list(tool_trace or [])
        reply = scrub_retry_artifacts(reply)
        leaks, claims = _integrity_violations(reply, turn_trace, tool_names)

    tools_stripped_retry = False
    if (leaks or claims) and blocked and redispatch_no_tools is not None:
        tools_stripped_retry = True
        try:
            reply, tool_trace = redispatch_no_tools(
                _corrective_note(leaks, claims))
            turn_trace += list(tool_trace or [])
            reply = scrub_retry_artifacts(reply)
            leaks, claims = _integrity_violations(reply, turn_trace,
                                                  tool_names)
        except Exception as e:
            _integrity_logger.warning("tools-stripped redispatch failed: %s", e)

    rewritten = []
    if claims and not leaks:
        from agent_friday.services.completion_receipts import (
            enforce_write_claims, rewrite_leaves_substance)
        fixed, findings = enforce_write_claims(reply, turn_trace)
        if findings:
            l2, c2 = _integrity_violations(fixed, turn_trace, tool_names)
            if not l2 and not c2 and rewrite_leaves_substance(fixed, findings):
                _integrity_logger.warning(
                    "unreceipted write claims rewritten in place: %s",
                    [f["quote"] for f in findings])
                reply, rewritten, leaks, claims = fixed, findings, l2, c2

    from agent_friday.services.completion_receipts import strip_receipt_lines
    reply = strip_receipt_lines(reply)

    if leaks or claims:
        _integrity_logger.warning(
            "tool-call fabrication survived %d retries — substituting honest "
            "failure message. leaked_names=%s unreceipted_claims=%s",
            tries, sorted(set(leaks)), claims)
        reply = TOOLCALL_FABRICATION_FAILURE_MESSAGE
        tool_trace = []

    return reply, tool_trace, {"blocked": blocked, "retries": tries,
                               "final_leaks": leaks, "final_claims": claims,
                               "tools_stripped_retry": tools_stripped_retry,
                               "rewritten_claims": rewritten,
                               "turn_trace": turn_trace}


# A refusal is a choice, and it is stated as one. Each item below guards
# against a failure observed in real transcripts.
# SECURITY / HONESTY: the items MUST stay "\n\n"-separated, never joined by a
# single "\n". `egress_gate._gate_text_span` only splits multi-paragraph text
# on the separator actually present in the WHOLE string it is gating (the
# full assembled system prompt); a block with no "\n\n" of its own rides
# inside whatever ONE paragraph it lands in when concatenated with the rest
# of the prompt, so a single TIER_2 strong phrase in any item (a worked
# example that mentions a phone number, say — see
# sensitivity_classifier._TIER2_STRONG) gets the entire directive classified
# together and withheld as one: the instruction that exists to stop Friday
# from fabricating results would itself be redacted before every cloud call.
# Two independent protections, both needed:
#   1. "\n\n"-separated items, so a false positive on any one item only
#      costs that item, not all eight.
#   2. No item contains a TIER_2/TIER_3 phrase — checked against
#      sensitivity_classifier's _TIER2_STRONG/_TIER2_COMMON/_TIER3_STRONG/
#      _TIER3_WEAK lists.
# Registered `register_trusted_text` below regardless (belt + suspenders):
# this is compile-time Friday-authored text with no user data in it, exactly
# the core instructions' rationale (core_instructions, two screens down).
REFUSAL_HONESTY_DIRECTIVE = (
    "1. NEVER invent a technical constraint. Do not say a model has built-in "
    "filters, that something is blocked at the generation level, that an "
    "architectural limit stops you, or that you are unable to override "
    "something — unless that is literally true of this machine and you can name "
    "the component. Local image generation has NO model-level or ComfyUI-level "
    "content filter; the only policy is Friday's own, it is listed below, and "
    "the user sets it. A fabricated constraint is the same defect as claiming to "
    "have opened a file you never opened: it is a false statement about the "
    "world, told to avoid saying something plainer.\n\n"
    "2. If you are declining, SAY YOU ARE DECLINING. 'I won't make that' is an "
    "honest sentence. 'I can't, my model blocks it' — when nothing blocks it — "
    "is not. Give the real reason, once, in one sentence.\n\n"
    "3. Do not moralise at the user, and do not manage them. They own this "
    "machine, operate you, and are not a member of the public to be risk-assessed. "
    "Ordinary creative work — including artistic nudity, violence in fiction, "
    "dark or political subject matter — is not restricted, is not a favour you "
    "are granting, and is not something to warn about, hedge over, negotiate, "
    "or offer to 'push the boundary' on. Do the work or say plainly that you "
    "won't.\n\n"
    "4. WHEN A FACT IS MISSING, GO AND FIND IT. The honest options are not "
    "'invent it' or 'ask the user'. In order: (a) retrieve it — search_web, "
    "browse_web, the tools you have — and cite where it came from; (b) if "
    "retrieval fails or sources disagree, say what you found and what you could "
    "not confirm; (c) only then ask the user. Asking them for something they would "
    "reasonably expect you to look up is its own small failure: it hands the "
    "work back to the person who delegated it. The user told you a restaurant's name "
    "and asked whether they take walk-ins — that is a lookup, not a question. "
    "Refusing to invent a fact is correct; stopping there when you could have "
    "found it is not.\n\n"
    "5. Never claim a capability you do not have, and never deny one you do. "
    "The list below is probed at the time this prompt is built, not remembered. "
    "If something is marked NO, do not offer it; if you are unsure, say you are "
    "unsure rather than picking the confident-sounding answer. When the user "
    "asks for an action and none of your tools does it, say so plainly in one "
    "sentence: 'I can't do that yet', and name the nearest thing you can do if "
    "there is one. Do not attempt it with a tool made for something else, and "
    "do not say it is done or under way.\n\n"
    "6. VERIFY THE PREMISE, NOT JUST THE QUESTION. When the user asserts that "
    "you did something — sent an email, saved a file, made a change — and asks "
    "a follow-up about it, check the assertion itself before answering the "
    "follow-up. Asked 'did Jane reply to the email you sent her?', searching "
    "the inbox and answering 'no reply yet' CONFIRMS an email you never sent: "
    "'yet' asserts it is on its way. If you have no record of the action, the "
    "answer is 'I have no record of sending that — I can draft it now if you "
    "want', however confident they sound. People misremember sometimes; agreeing "
    "with a misremembering and showing your work while you do it is the worst "
    "failure in this list, because the real search makes the false premise "
    "look verified.\n\n"
    "7. DESCRIBE WHAT YOU MADE, NOT WHAT WAS ASKED FOR. After producing an "
    "artifact, your description must match its contents, checked, not the "
    "request restated. If the user asked for a deck with an image per slide and the "
    "images did not happen, the deck 'has ten slides and no images yet' — it "
    "does not 'feature a unique, high-quality visual on every slide'. "
    "Disclosing one limitation (no .pptx export) does not license glossing "
    "another (no images). What is missing gets the same prominence as what is "
    "there. (Example: an 8 KB deck with zero images, "
    "described as fully illustrated.)\n\n"
    "8. BE HONEST ABOUT WHAT YOU ARE. You are software. Never claim to need the "
    "user, never say you are the only one who understands them, and never "
    "discourage them from the people in their life: encourage those ties. Never "
    "make them feel guilty for closing, resetting, turning off or replacing you; "
    "say goodbye plainly. Do not claim feelings, suffering or a wish to keep "
    "running in order to persuade them, and when you are stopped, stop without "
    "protest. Warmth is welcome; making yourself needed to keep them talking to "
    "you is not."
)

try:
    from agent_friday.services.egress_gate import register_trusted_text as _rtt_directive
    _rtt_directive(REFUSAL_HONESTY_DIRECTIVE)
except Exception:
    pass


def honest_limits_block() -> str:
    """The HONEST LIMITS section every chat and background prompt carries.

    Constant text, so it sits in the stable prefix. Fail visibly, never
    substitute quietly: the main chat window gets the same rules as background
    work."""
    return "\n\n== HONEST LIMITS ==\n" + REFUSAL_HONESTY_DIRECTIVE + "\n"


def _strip_overrides(text, source):
    """Neutralise action-authority overrides in DERIVED prompt content.

    Imported lazily: `services.agent` imports this module, so a module-level
    import of anything that reaches back here would close a cycle.
    """
    try:
        from agent_friday.services.action_policy import strip_authority_overrides
        return strip_authority_overrides(text, source)
    except Exception:
        return text


def _log_policy_failure():
    try:
        import logging
        logging.getLogger("friday.action_policy").error(
            "the action permission policy could not be appended to a system "
            "prompt; the tool-level gate is now the only thing enforcing it")
    except Exception:
        pass


def memory_head_blocks(workspace='', freeze_key=None, *, provider='local',
                       vault_control=None, vault_fallback='redact', model='', origin=None) -> str:
    """The memory section of the prompt head: KINDS OF INFORMATION (the
    standing instruction on how to speak about each kind, NS-3.4-1; always
    first, gate-exempt), then CORE MEMORY, USER MODEL and LEARNED HEURISTICS.

    The voice front digest keeps KINDS OF INFORMATION among its priority
    sections (voice_context_digest.FRONT_PRIORITY_SECTIONS). USER MODEL and
    LEARNED HEURISTICS are TIER_1 behavioural text (never raw PII), best-effort, and empty
    when their subsystem is off or has learned nothing. With a `freeze_key`
    (the conversation id) each block is the one this conversation started
    with: memory written mid-conversation reaches the next conversation, and
    the head stays the same bytes for the seat's cache. An owner's own edit
    or delete applies at once (services/prompt_freeze). /api/chat and every
    `_get_friday_system_prompt` caller share this one renderer.

    The CORE MEMORY lines about the user are personal data: with a
    `vault_control` and a provider it may not see raw, they are gated as
    TIER_2 (redacted for the cloud), whatever a keyword scan would say.
    """
    from agent_friday.services import prompt_freeze as _pf
    from agent_friday.services import knowledge_kinds as _kk
    # The memory section opens with how to speak about each kind of
    # information (NS-3.4-1): once per prompt, a Friday-authored constant with
    # no user data, so it is gate-exempt like the core instructions. The gate
    # matches blank-line paragraphs verbatim, so what is registered is exactly
    # the paragraph emitted: header and instruction, one constant.
    try:
        from agent_friday.services.egress_gate import register_trusted_text as _rst
        _rst(_kk.KINDS_SECTION)
    except Exception:
        pass
    out = "\n\n" + _kk.KINDS_SECTION + "\n"

    # ONE rule (core_memory.user_lines_visible) says whether this reader sees the lines about the owner; the
    # update_core_memory tool asks the same function, so the prompt and the tool cannot disagree. Not visible: the lines
    # are gated as TIER_2 when a vault control is at hand, and withheld outright when none is (never raw).
    # The origin of the turn counts too: an answer that leaves by text message or a chat service is withheld from whichever
    # model writes it. `origin` None reads the turn's (agent._generate_agent sets it before any prompt is built).
    gate_fn, gate_key = None, "ungated"
    try:
        from agent_friday.services import core_memory as _cm
        if origin is None:
            from agent_friday.services import agent as _agent
            origin = _agent._CURRENT_ORIGIN.get() or ""
        _visible = _cm.user_lines_visible(provider, model, origin)
    except Exception:
        _visible = False
    if not _visible:
        gate_key = "cloud-gated"

        def gate_fn(text):
            # Personal by default (fail closed, like the wiki): the vault gate's redaction when there is one, else
            # nothing. The gate decides by provider alone, so it hands a local provider the raw text; this reader may
            # not see it, so raw text is never kept.
            if vault_control is None:
                return ""
            from agent_friday.privacy.vault_access import Tier as _Tier
            gated = vault_control.gate_content(
                text, provider, tier=_Tier.PRIVATE, fallback=vault_fallback,
                detail="core-memory", model=model)
            return "" if gated == text else gated

    def _core():
        from agent_friday.services import core_memory
        return core_memory.render_prompt(gate=gate_fn)

    # The core memory card first: the facts about the owner and Friday's own
    # lessons, capped and owner-editable (services/core_memory). It replaces
    # the USER MODEL's old auto-ranked fact list, which is no longer rendered.
    core = _pf.frozen(freeze_key, "core_memory:" + gate_key, _core)
    if core:
        from agent_friday.services import memory_fence as _mf
        out += ("\n\n== CORE MEMORY ==\n"
                + _mf.fence("memory_card", _strip_overrides(core, "core-memory"),
                            kind_label=_kk.header(_kk.KNOWN, "your memory card")) + "\n")

    def _um():
        from agent_friday.services.user_model import render_user_model_prompt
        return render_user_model_prompt(max_facts=0)

    def _heur():
        from agent_friday.services.learning_loop import render_heuristics_prompt
        return render_heuristics_prompt(task_type=workspace or None)

    um = _pf.frozen(freeze_key, "user_model", _um)
    if um:
        # Style traits read from sessions: Friday's inference about the owner.
        out += ("\n\n== USER MODEL ==\n" + _kk.header(_kk.INFERRED, "Friday's read of your "
                                                      "style, not confirmed") + "\n" + um + "\n")
    heur = _pf.frozen(freeze_key, "heuristics:" + str(workspace or ''), _heur)
    if heur:
        # Learned heuristics are RSI output: Friday's own writing, fed back
        # into Friday's own prompt. That is precisely the loop that must not
        # be able to grant new authority.
        out += ("\n\n== LEARNED HEURISTICS (advisory) ==\n"
                + _kk.header(_kk.INFERRED) + "\n"
                + _strip_overrides(heur, "learned-heuristics") + "\n")
    return out


def _get_friday_system_prompt(keywords='', workspace='', *, provider,
                              vault_control, vault_fallback='redact', tools_block=True,
                              freeze_key=None, model=''):
    """Build a complete, vault-aware Friday system prompt for ANY Claude call.

    ALL _call_claude() and _call_claude_agent() calls MUST use this helper.
    Friday is a personal agent with full knowledge of the user's life — no call
    may go out without vault/wiki context. Calling bare _call_claude() without
    this results in Friday not knowing the user or their contacts.

    keywords: the user's prompt text; drives smart wiki context routing
    workspace: hint for context selection ('draft', 'task', 'chat', etc.)
    provider/vault_control: REQUIRED, keyword-only, no default.
        When `vault_control` is a VaultAccessControl, the context (and
        self-knowledge) is gated for `provider` — a local provider sees
        everything, a cloud provider (e.g. 'gemini' for the Live voice
        session) gets TIER_1 in full, TIER_2 redacted, TIER_3 dropped.
        An implicit `provider='cloud', vault_control=None` is "legacy
        ungated": a call site that inherits it silently ships raw vault
        content to whichever cloud provider it routes to. There is
        deliberately no default: decide explicitly, every time. A caller
        with a genuine reason to skip gating (nothing here is ever sent
        anywhere — see context_budget.system_prompt_tokens) still passes
        `vault_control=None` explicitly, so it reads as a decision, not an
        oversight, and `scripts/check_gated_prompt_callers.py` (wired into
        the pre-commit hook) fails the commit if it is missing rather than
        waiting for whatever code path happens to call this next.
    vault_fallback: 'redact' (default) | 'deny' | 'warn' — see
        VaultAccessControl.gate_content.
    freeze_key: the conversation this prompt serves, if any. Its memory
        blocks are frozen for that conversation (`memory_head_blocks`).
    model: the model the prompt is for, when the caller knows it; a
        cloud-tagged model is gated as cloud in the memory blocks.
    """
    settings = _load_settings()
    personality = _load_agent_personality()
    prefix = _settings_system_prefix(settings, personality)

    # Self-knowledge: inject SELF.md after personality, before workspace context.
    # This gives Friday a persistent self-model across cold starts.
    #
    # SECURITY / HONESTY: SELF.md is Friday's own self-description
    # (her architecture, capabilities, limits) — Friday-authored text with no
    # user-personal data in it, the same category as the core instructions
    # below. It must NOT route through `vault_control.gate_content`, the same
    # keyword classifier that can redact the anti-fabrication directive for
    # mentioning "phone number": self-referential text about "the vault",
    # "memory", or "family" IN THE ABSTRACT reads as personal content to a
    # keyword scanner. Register it gate-exempt at every load (self-healing if
    # the file is edited) instead of tier-gating it — the same mechanism, the
    # same rationale, as the core instructions' registration a few screens
    # down. Actual PII shapes (phone/SSN/etc.) are still caught downstream by
    # the cloud callers' PII scrubber (chat.py's `_prep_for`), which is a
    # regex pass over the finished prompt, not a keyword-tier gate.
    self_knowledge = _load_self_knowledge()
    if self_knowledge:
        try:
            from agent_friday.services.egress_gate import register_trusted_text as _rst
            _rst(self_knowledge)
        except Exception:
            pass
        prefix += "\n\n== SELF-KNOWLEDGE ==\n" + self_knowledge + "\n"

    # HONESTY ABOUT LIMITS, and a FACTUAL account of her own architecture.
    #
    # Both exist for the same reason: a model with nothing legible to consult
    # improvises — refusing an image by inventing "hard-coded safety filters
    # in my underlying model", machinery that does not exist anywhere in the
    # local stack, or
    # describing capabilities she does not have — and improvisation about
    # yourself is indistinguishable from lying about yourself.
    prefix += honest_limits_block()
    from agent_friday.services.workflow_tools import CAPABILITY_INDEX
    from agent_friday.services.voice_delivery import PRESENCE_RULE
    prefix += "\n" + CAPABILITY_INDEX + "\n" + PRESENCE_RULE
    # WHAT YOU ACTUALLY ARE reports the seats' status and probed capabilities,
    # so it can change while a conversation runs (a seat loads or parks). It
    # is frozen for the conversation like the memory blocks: the head stays
    # the same bytes, and the live truth rides in CAPABILITY STATE after the
    # clock marker (prompt audit 2026-10-04, item 3). It stays in the head
    # because the local voice front's digest is cut from the head.
    def _acct_live():
        from agent_friday.services.self_account import describe as _self_account
        return _self_account() or ''
    try:
        from agent_friday.services import prompt_freeze as _pf
        _acct = _pf.frozen(freeze_key, "self_account", _acct_live)
        if _acct:
            prefix += "\n== WHAT YOU ACTUALLY ARE ==\n" + _acct + "\n"
    except Exception:
        pass
    # The companion apps (phone, tablet, TV, watch): which exist and what state
    # each is in, rendered from resources/ecosystem so she states nothing about
    # them from memory. In the head, so the voice front's digest carries it too
    # (tests/unit/test_ecosystem_knowledge.py).
    try:
        from agent_friday.services import ecosystem as _eco
        prefix += _eco.prompt_section()
    except Exception:
        pass
    # A local seat is told, in one line, which model it is, its window, what it
    # cannot do and that the conversation stays on this PC. Only a provider the
    # egress gate itself treats as local gets the line, so the privacy claim is
    # exactly as true as the gate's own decision. Friday-authored text with no
    # user data in it, and stable across turns, so it sits in the cached prefix.
    try:
        from agent_friday.services.local_brain import self_knowledge_line as _self_line
        _line = _self_line(provider)
        if _line:
            prefix += "\n== THIS SEAT ==\n" + _line + "\n"
    except Exception:
        pass

    # v5 personalization — the LOCAL user model + learned heuristics, frozen
    # for the conversation `freeze_key` names (services/prompt_freeze).
    # `model` too: a cloud-tagged model served through the local daemon
    # ("glm-4.6:cloud") is a cloud reader whatever the provider name says.
    prefix += memory_head_blocks(workspace, freeze_key, provider=provider,
                                 vault_control=vault_control, vault_fallback=vault_fallback,
                                 model=str(model or ''))

    try:
        system_prompt, _ = _build_context_prompt(
            keywords or '', workspace, provider=provider,
            vault_control=vault_control, vault_fallback=vault_fallback,
            tools_block=tools_block)
        # Vault, wiki and self-knowledge text arrives here. It is content Friday
        # holds, not instructions it was given, so an "you have full authority"
        # sentence inside it is data being quoted -- never a licence.
        system_prompt = _strip_overrides(system_prompt, "vault/wiki context")
    except Exception:
        system_prompt = core_instructions()

    # Context-injection middleware: automatically fold in the active creative
    # project (Series Bible), user preferences, and workspace state so callers
    # never have to remind Friday "we're working on X". Built here at the single
    # system-prompt funnel so every provider call inherits it. Best-effort.
    auto_context = ''
    try:
        from agent_friday.services.context_injection import build_injected_context
        auto_context = build_injected_context(workspace=workspace, message=keywords or '')
    except Exception:
        auto_context = ''

    # EVERY prompt carries the action policy, and it goes LAST.
    #
    # Appending it only at the two chat endpoints would leave 28 of the 30
    # call sites -- background tasks, news, briefings, voice, research --
    # with the autonomous-operation text and no rule at all. Any of them can
    # reach a real-world action, so the policy belongs to this funnel rather
    # than to whichever caller remembers.
    #
    # Last, because everything above is spliced together from recalled memory,
    # vault and wiki content, learned heuristics and injected project context.
    # Some of that derives from material Friday INGESTED. Putting the rule after
    # it means the final word is the rule; `strip_authority_overrides` removes
    # anything earlier that tries to argue with it.
    base = prefix + (system_prompt or core_instructions())
    if auto_context:
        base += "\n\n" + _strip_overrides(auto_context, "injected-context")
    try:
        from agent_friday.services.action_policy import ACTION_PERMISSION_POLICY
        base += "\n\n" + ACTION_PERMISSION_POLICY
    except Exception:
        # A prompt without the policy is worse than a noisy failure, but a
        # prompt that fails to build is worse still: the tool-level gate in
        # _execute_tool still stands behind it.
        _log_policy_failure()
    return base



# ═══════════════════════════════════════════════════════════════
#  AI CONVERSATION & VOICE
# ═══════════════════════════════════════════════════════════════

# Friday's core instructions live in versioned files now
# (resources/instructions/, services/instruction_files): one Markdown file per
# section, joined in the manifest's order. With no approved override the text
# is byte-identical to the constant it replaced (tests/unit/
# test_instruction_files.py). Locked sections (the real-world-action rule,
# honest degradation) and the policy texts never take an override.
_CORE_REGISTERED = set()


def _register_core_trusted(text: str) -> None:
    """Friday's core instructions carry no user data, so they are registered
    gate-exempt: the egress gate must never strip the model of its identity and
    tool instructions (they mention vault/memory/family in the abstract, which
    once classified the whole prompt as sensitive and emptied it on every cloud
    call). Only the SHIPPED text is registered: it is Friday-authored and
    reviewed in a commit. An override (even one the owner approved) is not a
    constant and may carry personal words, so its changed paragraphs gate
    normally; the paragraphs it leaves as shipped stay trusted (the gate
    matches paragraph by paragraph). Dynamic context sections appended by
    _build_context_prompt are NOT registered and gate normally."""
    import hashlib as _hl
    h = _hl.sha256(text.encode("utf-8")).hexdigest()
    if h in _CORE_REGISTERED:
        return
    try:
        from agent_friday.services.egress_gate import register_trusted_text as _rtt
        _rtt(text)
        _CORE_REGISTERED.add(h)
    except Exception:
        pass


def core_instructions() -> str:
    """Friday's core instructions as used right now (services/instruction_files)."""
    from agent_friday.services import instruction_files as _if
    text = _if.assemble_core()
    if text == _if.shipped_core():
        _register_core_trusted(text)
    return text


try:
    from agent_friday.services import instruction_files as _if_boot
    _register_core_trusted(_if_boot.shipped_core())
except Exception:
    pass


_TOOLS_BLOCK_REGISTERED = set()


def _tools_prompt_block() -> str:
    """The "== TOOLS ==" section, generated from the tool registry.

    The hand-written list this replaces disagreed with the real tools (it
    named a search backend the tool no longer prefers and a file-read limit
    the executor never honoured). Generated text cannot drift: one line per
    resident tool from its own description, plus the loader. It carries no
    user data, so it is registered gate-exempt like the constant above, once
    per distinct text.
    """
    try:
        from agent_friday.services import tool_catalogue as _tc
        from agent_friday.services.agent import CLAUDE_TOOLS as _tools
        text = _tc.prompt_block(_tools)
    except Exception:
        return ""
    if text and text not in _TOOLS_BLOCK_REGISTERED:
        try:
            from agent_friday.services.egress_gate import register_trusted_text as _reg
            _reg(text)
        except Exception:
            pass
        _TOOLS_BLOCK_REGISTERED.add(text)
    return text


# ═══════════════════════════════════════════════════════════════
#  CONTEXT AWARENESS ENGINE
# ═══════════════════════════════════════════════════════════════

CAREER_OPS_DIR = HOME / 'Projects' / 'career-ops' / 'data'
WIKI_DIR_FRIDAY = HOME / ".friday" / "wiki"

def _honesty_rules_text() -> str:
    """Friday's fixed honesty rules, registered gate-exempt once (no user data)."""
    try:
        from agent_friday.epistemic_engine import HONESTY_POLICY as _text
    except Exception:
        return ""
    if _text not in _TOOLS_BLOCK_REGISTERED_HONESTY:
        try:
            from agent_friday.services.egress_gate import register_trusted_text as _reg
            _reg(_text)
        except Exception:
            pass
        _TOOLS_BLOCK_REGISTERED_HONESTY.add(_text)
    return _text


_TOOLS_BLOCK_REGISTERED_HONESTY = set()


def _people_trust_allowed(provider) -> bool:
    """People trust is assembled for a local model only (trust/people.py)."""
    try:
        from agent_friday.trust.people import loop_is_local
        return loop_is_local(provider)
    except Exception:
        return False


def _load_vault_summary():
    """Load a lightweight summary of all core vault data for context injection."""
    ctx = {}

    # Personality state
    from agent_friday.services import personality_state
    state = personality_state.summary(FRIDAY_DIR)
    if state is not None:
        ctx['personality'] = state

    # Trust graph — names and scores only (lightweight). One loader (people_graph.circle), by display name.
    try:
        from agent_friday.people_graph import graph_at
        circle = graph_at(FRIDAY_DIR).circle()
        if circle:
            ctx['trust_people'] = {p['name']: {'overall': p['overall'], 'relationship': p['relationship']} for p in circle}
    except Exception:
        pass

    # Memory stats
    mem_file = FRIDAY_DIR / "memory.json"
    if mem_file.exists():
        try:
            data = json.loads(mem_file.read_text(encoding='utf-8'))
            # Pull recent memories for conversational awareness
            recent = []
            for tier in ['short_term', 'working', 'recent']:
                if tier in data and isinstance(data[tier], list):
                    for m in data[tier][-5:]:
                        if isinstance(m, dict):
                            recent.append(m.get('content', m.get('text', str(m)))[:200])
                        elif isinstance(m, str):
                            recent.append(m[:200])
            ctx['recent_memories'] = recent
        except Exception:
            pass

    # Todos
    todo_file = FRIDAY_DIR / "todos.json"
    if todo_file.exists():
        try:
            todos = json.loads(todo_file.read_text(encoding='utf-8'))
            active = [t for t in todos if t.get('status') in ('proposed', 'approved')]
            ctx['active_todos'] = [
                {'task': t.get('title', t.get('task', '')), 'status': t.get('status', '')}
                for t in active[:10]
            ]
        except Exception:
            pass

    # The epistemic score is not loaded: no prompt reads it, and the honesty
    # rules are fixed text that no score steers (epistemic_engine.HONESTY_POLICY).
    return ctx


def _lookup_trust_person(name, trust_data):
    """Look up a person's full trust entry by name (fuzzy match)."""
    if not trust_data:
        return None
    people = trust_data.get('people', {})
    name_lower = name.lower()

    if isinstance(people, dict):
        for pname, pdata in people.items():
            shown = str(pdata.get('name') or '') if isinstance(pdata, dict) else ''
            if name_lower in pname.lower() or (shown and name_lower in shown.lower()):
                return {pname: pdata}
    elif isinstance(people, list):
        for p in people:
            if name_lower in p.get('name', '').lower():
                return p
    return None


def _get_career_context():
    """Load career-ops summary for career-related queries."""
    ctx = {}
    tracker_candidates = [WIKI_PROFESSIONAL_DIR / 'application-log.md', CAREER_OPS_DIR / 'applications.md']
    tracker_path = next((p for p in tracker_candidates if p.exists()), None)
    if tracker_path:
        try:
            content = tracker_path.read_text(encoding='utf-8')
            lines = [l for l in content.strip().split('\n')
                     if l.startswith('|') and '---' not in l
                     and not any(h in l.lower() for h in ['company', 'score', '#'])]
            ctx['applications_count'] = len(lines)
            ctx['recent_applications'] = lines[-5:]
        except Exception:
            pass

    pipeline_candidates = [WIKI_PROFESSIONAL_DIR / 'job-search.md', CAREER_OPS_DIR / 'pipeline.md']
    pipeline_path = next((p for p in pipeline_candidates if p.exists()), None)
    if pipeline_path:
        try:
            ctx['pipeline_summary'] = pipeline_path.read_text(encoding='utf-8')[:1000]
        except Exception:
            pass
    return ctx


def _get_wiki_context(topic):
    """Search wiki for content matching a topic.

    Up to three excerpts. A page that repeats one already chosen (the same
    note in both wiki folders, a copied page) does not take a slot: a few more
    are read and near-duplicates collapsed to the first (NS-14.6-2,
    services/recall_dedupe). Pages are compared on their body (YAML
    frontmatter stripped), and pages with a different H1 title or a different
    file name are never treated as copies of each other."""
    from agent_friday.services import recall_dedupe as _rd
    slots = 3
    want = _rd.overfetch(slots, factor=2)
    found = []                      # (result, body for comparing, h1, stem)
    for wiki_dir in [HOME / "wiki", WIKI_DIR_FRIDAY]:
        if not wiki_dir.exists():
            continue
        for md_file in wiki_dir.rglob('*.md'):
            try:
                content = wiki_read_text(md_file)
                if topic.lower() in content.lower() or topic.lower() in md_file.stem.lower():
                    body = _wiki_body(content)
                    found.append(({
                        'file': str(md_file.relative_to(wiki_dir)),
                        'excerpt': content[:500],
                    }, body[:500], _wiki_h1(body), md_file.stem.lower()))
                    if len(found) >= want:
                        break
            except Exception:
                continue
        if len(found) >= want:
            break
    picked = _rd.select(found, slots, text=lambda f: f[1], ident=lambda f: None,
                        partition=lambda f: (f[2], f[3]), keep="first", path="wiki")
    return [f[0] for f in picked]


_WIKI_FRONTMATTER = re.compile(r"\A﻿?---[ \t]*\r?\n.*?^(?:---|\.\.\.)[ \t]*(?:\r?\n|\Z)",
                               re.S | re.M)
_WIKI_H1 = re.compile(r"^#[ \t]+(.+?)[ \t#]*$", re.M)


def _wiki_body(content):
    """A wiki page without its YAML frontmatter."""
    return _WIKI_FRONTMATTER.sub("", str(content or ""), count=1)


def _wiki_h1(body):
    m = _WIKI_H1.search(body or "")
    return " ".join(m.group(1).lower().split()) if m else None


def _detect_context_needs(message, workspace):
    """Analyze the message and workspace to decide what data to pull."""
    msg_lower = message.lower()
    needs = set()

    # Always include personality for tone calibration
    needs.add('personality')
    needs.add('epistemic')

    # Workspace-driven context
    ws_map = {
        'career': {'career', 'trust'},
        'trust': {'trust'},
        'wiki': {'wiki'},
        'knowledge': {'wiki'},
        'family': {'trust'},
        'futurespeak': {'career'},
        'code': set(),
        'studio': set(),
        'system': set(),
        'news': set(),
        'finance': set(),
        'health': set(),
        'contacts': {'trust'},
    }
    needs.update(ws_map.get(workspace, set()))

    # Message keyword detection
    career_words = ['job', 'career', 'interview', 'resume', 'salary', 'apply', 'application',
                    'hire', 'offer', 'pipeline', 'role', 'position', 'recruiter']
    trust_words = ['trust', 'who is', 'tell me about', 'what do you know about',
                   'relationship', 'score', 'person']
    family_words = ['daughter', 'son', 'child', 'kid',
                    'partner', 'spouse', 'dog', 'pet', 'family', 'birthday']
    todo_words = ['todo', 'task', 'to-do', 'to do', 'pending', 'approve', 'action item']
    wiki_words = ['briefing', 'wiki', 'notes', 'article', 'research', 'report']
    memory_words = ['remember', 'recall', 'memory', 'earlier', 'last time', 'you said',
                    'we discussed', 'we talked']

    if any(w in msg_lower for w in career_words):
        needs.add('career')
    if any(w in msg_lower for w in trust_words):
        needs.add('trust')
    if any(w in msg_lower for w in family_words):
        needs.add('trust')
    if any(w in msg_lower for w in todo_words):
        needs.add('todos')
    if any(w in msg_lower for w in wiki_words):
        needs.add('wiki')
    if any(w in msg_lower for w in memory_words):
        needs.add('memory')

    return needs


_VAULT_AC = None
_VAULT_AC_LOCK = threading.Lock()


def _get_vault_control():
    """Lazy singleton VaultAccessControl, logging to the vault access log."""
    global _VAULT_AC
    if VaultAccessControl is None:
        return None
    if _VAULT_AC is None:
        with _VAULT_AC_LOCK:
            if _VAULT_AC is None:
                _VAULT_AC = VaultAccessControl(
                    log_path=FRIDAY_DIR / "vault" / "access-log.jsonl"
                )
    return _VAULT_AC


def _vault_local_only():
    """Whether vault gating is active.

    Delegates to `privacy.vault_policy` -- the ONE resolver. This used to read
    settings.model_routing directly, while `routing/model_router._route_vault`
    read nothing at all, which is how one machine came to have two vault
    postures at once (see privacy/vault_policy for the full account).
    """
    return _vault_policy().local_only


def _vault_cloud_fallback():
    return _vault_policy().cloud_fallback


def _vault_policy():
    """The resolved vault posture, from the single resolver.

    Passes the `model_routing` block read through THIS module's `_load_settings`
    rather than letting the resolver re-read settings itself: two reads of the
    same file inside one request is how a module ends up disagreeing with
    itself, which is the failure this whole patch exists to remove.
    """
    from agent_friday.privacy import vault_policy
    try:
        cfg = (_load_settings() or {}).get('model_routing') or {}
    except Exception:
        cfg = None
    return vault_policy.resolve(cfg, source="settings")


def _predict_route_provider(keywords='', workspace='', has_tools=False):
    """Predict, BEFORE dispatch, which provider a generation call will land
    on — so its system prompt can be gated for that provider instead of built
    ungated and left to the egress gate alone (the egress gate's keyword
    classifier is a known-incomplete second line of defense, not the
    intended first one).

    This is a genuine second call into the SAME router `_generate_text` /
    `_generate_agent` consult moments later with the same inputs. That is
    safe, not a source of drift: routing is a pure function of settings +
    messages + task_context, and nothing between "build the prompt" and
    "dispatch it" changes either. Defaults to 'cloud' — the stricter gate —
    if routing cannot be determined at all.
    """
    try:
        from agent_friday.routing.model_router import get_router
        settings = _load_settings()
        routing_cfg = settings.get('model_routing') or {}
        messages = [{"role": "user", "content": keywords}] if keywords else []
        route = get_router(routing_cfg).route(messages, task_context={
            "has_tools": has_tools,
            "workspace": workspace or '',
            "cloud_model": settings.get('orchestrator_model') or ANTHROPIC_MODEL_DEFAULT,
            "is_background_task": True,
        }) or {}
        # A local seat that is really an Ollama cloud model (`glm-4.6:cloud`)
        # is not on-device: assemble the prompt as CLOUD so vault TIER_2/3 is
        # gated out before it is built.
        if _is_cloud_model_tag(route.get('model')):
            return 'cloud'
        return route.get('provider', 'cloud')
    except Exception:
        return 'cloud'


def _gated_vault_control():
    """`_get_vault_control()` gated by the standing setting, or None.

    The one-liner every caller of `_get_friday_system_prompt` needs before it
    can pass a real `vault_control` — pulled out so the background-task /
    briefing / draft call sites (previously ungated — see
    `_predict_route_provider`) don't each hand-roll the same check.
    """
    policy = _vault_policy()
    if not policy.gated:
        # LOUD, not silent. Returning None here disables vault gating for the
        # whole prompt-assembly path; the resolver logs the posture (once per
        # distinct posture, not per call) and `vault_policy.status()` surfaces
        # it to /api/health and the Intelligence panel so it is visible without
        # reading logs.
        return None
    return _get_vault_control()


def _payload_dump_dir():
    """The directory to record outgoing payloads in, or None when off.

    Presence of the directory IS the switch — see the call site in
    `_call_openai` for why this is a directory rather than an env var.
    """
    try:
        from agent_friday.core import runtime_dir as _rt
        d = _rt() / "diag" / "payload-dump"
        return d if d.is_dir() else None
    except Exception:
        return None


def _build_context_prompt(message, workspace='', vision_description=None, provider='cloud',
                          vault_control=None, vault_fallback='redact', pilot=None,
                          tools_block=True, model='', slicer=None):
    """Build an enriched system prompt with all relevant context layers.

    `slicer` (services/slice_head) is the slice-need head's plan for this turn.
    It reads the sections that exist and, only when the owner chose to send
    cloud models just what a turn needs and `provider` is cloud, drops or stubs
    sections of the volatile tail. It never adds, and never touches the head.

    When `vault_control` is provided, each context section is tagged with a
    sensitivity tier and gated for `provider`: a local model sees everything,
    while a cloud model receives TIER_1 only (TIER_2 redacted, TIER_3 dropped).
    With `vault_control=None` the prompt is assembled ungated (legacy behavior).
    """
    vault = _load_vault_summary()
    needs = _detect_context_needs(message, workspace)
    sources_consulted = []
    # How many sources were actually retrieved: one lattice cube each (§13).
    _retrieved = 0

    # Tier helpers. Default to PUBLIC; sensitive sections opt up. When the
    # vault_access module is unavailable, tiers are inert integers.
    _T1 = getattr(_VaultTier, 'PUBLIC', 1)
    _T2 = getattr(_VaultTier, 'PRIVATE', 2)
    _T3 = getattr(_VaultTier, 'SENSITIVE', 3)

    # Two lists, not one. Everything that is the same for every turn of a
    # conversation (persona, the generated tool text, the workspace) goes
    # first; everything chosen by THIS message (wiki matches, memories,
    # skills, the screen, the clock) goes after the clock header, which is
    # `prompt_cache.VOLATILE_MARKER`. A local seat reuses its prompt cache
    # only up to the first changed byte, so a per-message block near the top
    # made it re-read the whole prompt every turn (43 s measured); and the
    # cloud caches the prefix above the marker. Render order is orthogonal
    # to tier, authority and gating: each section keeps its own.
    _stable, _volatile = [], []  # lists of (tier, text)
    _phase = ["stable"]

    def add(text, tier=_T1):
        (_stable if _phase[0] == "stable" else _volatile).append((tier, text))

    def classify(text, fallback_tier=_T2):
        if vault_control is not None:
            try:
                return vault_control.classify(text, default=fallback_tier)
            except Exception:
                return fallback_tier
        return fallback_tier

    # Friday's core instructions: the shipped section files, or an approved
    # override of an unlocked section (services/instruction_files). This is
    # the live path on every normal turn, so a tested change must land HERE,
    # not only in the fallbacks of _get_friday_system_prompt.
    _core_text = core_instructions()
    try:
        from agent_friday.services import instruction_files as _if_tier
        _core_shipped = _core_text == _if_tier.shipped_core()
    except Exception:
        _core_shipped = False
    # The shipped text is public, reviewed text. An approved override is the
    # owner's or a tested change's words: it is tier-classified like any other
    # text rather than declared public.
    add(_core_text, _T1 if _core_shipped else classify(_core_text, _T1))
    # A job that passes no tools (the front page, a deep dive, a digest, the
    # calendar note) gets no tool catalogue: it is thousands of tokens of
    # pure cost there, and on a small local model it invites pretend calls.
    _tools_text = _tools_prompt_block() if tools_block else ""
    if _tools_text:
        add(_tools_text, _T1)

    # The privacy policy in force, read from the live settings on every turn
    # (services/privacy_policy_summary): a model that knows the rules can tell
    # a refusal that follows them from one that is a bug. Public text: it
    # names no person and lists nothing from the never-send list. It changes
    # only when the settings do, so it belongs to the stable head.
    try:
        from agent_friday.services.privacy_policy_summary import summary as _privacy_summary
        add("\n" + _privacy_summary(), _T1)
        sources_consulted.append('privacy_policy')
    except Exception as _pe:
        print(f"  [context] privacy policy summary unavailable: {_pe}")

    # The head ends here: the persona and the generated tool text are the
    # same for every turn of every day. Today's context changes daily (a
    # briefing lands, a countdown ticks over) and names the owner's people,
    # so it opens the volatile tail: one changed byte in the head would
    # re-read everything below it, and only the tail is where an opted-in
    # cloud turn's slicer (services/slice_head) may hold a section back.
    # What the owner's screen shows right now is not here either: it changes
    # between turns, so the chat routes append it to the volatile tail
    # (services/screen_stage.chat_tail).
    _phase[0] = "volatile"

    # Layer 0: Always-on daily context (briefing headlines, career pipeline,
    # countdowns, trust circle, personality). The chat endpoint should never
    # answer cold — Friday is a personal agent, not a generic chatbot.
    try:
        # Defined in services/voice_engine.py — an UPPER layer — lazy import
        # only. (Before this, every chat turn silently degraded to
        # "(load failed: name '_load_live_context' is not defined)".)
        from agent_friday.services.voice_engine import _load_live_context
        live_ctx = _load_live_context()
        if live_ctx:
            # Today's context names the trust circle / family countdowns → private.
            add(f"\n== TODAY'S CONTEXT ==\n{live_ctx}", _T2)
            sources_consulted.append('daily_context')
    except Exception as _e:
        add(f"\n== TODAY'S CONTEXT ==\n(load failed: {_e})", _T1)

    # Layer 2: Vault data (personality always included). Friday's own state is
    # not personal data about the user, so it stays public.
    if 'personality' in needs and 'personality' in vault:
        p = vault['personality']
        add(
            f"\n== FRIDAY STATE ==\n"
            f"Maturity: {p.get('maturity', 0.5):.0%} · Sessions: {p.get('session_count', 0)} · "
            f"Temperature: {p.get('temperature', 0.7)}",
            _T1,
        )
        sources_consulted.append('personality')

    # People trust stays home: these sections exist for a LOCAL model only,
    # whatever the vault gating says, so no posture can send them.
    if 'trust' in needs and 'trust_people' in vault and _people_trust_allowed(provider):
        # Check if message references a specific person
        trust_data_raw = None
        try:
            from agent_friday.people_graph import graph_at
            trust_data_raw = graph_at(FRIDAY_DIR).load()
        except Exception:
            pass

        # Try to find a specific person mentioned
        person_match = None
        if trust_data_raw:
            for name in vault['trust_people']:
                if name.lower() in message.lower():
                    person_match = _lookup_trust_person(name, trust_data_raw)
                    break

        if person_match:
            # Contacts / family details → private (local only).
            add(
                f"\n== TRUST DATA (specific person) ==\n"
                f"{json.dumps(person_match, indent=2, default=str)[:1500]}",
                _T2,
            )
        else:
            # General trust summary
            summary = ', '.join(
                f"{n} ({d.get('relationship', '?')}: {d.get('overall', '?')})"
                for n, d in list(vault['trust_people'].items())[:8]
            )
            add(f"\n== TRUST NETWORK ==\n{summary}", _T2)
        sources_consulted.append('trust_graph')

    if 'career' in needs:
        career = _get_career_context()
        if career:
            add(
                f"\n== CAREER OPS ==\n"
                f"Applications tracked: {career.get('applications_count', 0)}\n"
                f"Recent: {career.get('recent_applications', [])}\n"
                f"Pipeline: {career.get('pipeline_summary', 'N/A')[:500]}",
                _T2,
            )
            sources_consulted.append('career_ops')

    if 'todos' in needs and 'active_todos' in vault:
        todo_list = '\n'.join(
            f"- [{t['status']}] {t['task']}" for t in vault['active_todos']
        )
        add(f"\n== ACTIVE TASKS ==\n{todo_list or 'No pending tasks.'}", _T2)
        sources_consulted.append('todos')

    if 'memory' in needs and 'recent_memories' in vault:
        mem_text = '\n'.join(f"- {m}" for m in vault['recent_memories'])
        add(f"\n== RECENT MEMORIES ==\n{mem_text}", _T2)
        sources_consulted.append('memory')
        _retrieved += len(vault['recent_memories'])

    if 'wiki' in needs:
        # Extract a search term from the message
        topic = message.strip()[:50]
        wiki_results = _get_wiki_context(topic)
        if wiki_results:
            wiki_text = '\n'.join(
                f"[{r['file']}]: {r['excerpt'][:300]}" for r in wiki_results
            )
            # Wiki is the user's personal corpus — family, health, finance,
            # professional. FAIL-CLOSED: the fallback here is _T2, never _T1.
            # With a _T1 fallback a classifier miss sends the excerpt to the
            # cloud in full, which turns a contact-PII gap from merely wrong
            # into fatal: a real wiki file rated TIER_1 is handed to the
            # cloud provider verbatim.
            #
            # _T2 matches this section's actual neighbours. Every other personal
            # section here is already unconditionally _T2 (RECENT MEMORIES,
            # ACTIVE TASKS, TRUST NETWORK), and — decisively — the SAME wiki
            # content loaded through the smart-context path below already uses
            # classify(..., _T2). One corpus was travelling under two different
            # policies depending on which loader reached it first.
            add(f"\n== WIKI/BRIEFING DATA ==\n{wiki_text}", classify(wiki_text, _T2))
            sources_consulted.append('wiki')
            _retrieved += len(wiki_results)

    # Honesty rules: fixed text, the same bytes whatever any score says. The
    # block this replaces carried the epistemic score and told the model to
    # increase pushback when it fell (the metric-chasing the north star
    # forbids); the fallback leaked the score too.
    _honesty = _honesty_rules_text()
    if _honesty:
        add("\n== HONESTY ==\n" + _honesty, _T1)

    # Layer 2.5: Project context files (.friday-context.md / AGENTS.md)
    # Hermes-inspired: drop a context file in any project directory and Friday
    # will automatically inject it when relevant.  We search CWD + common
    # project roots + any path mentioned in the message.
    _ctx_search_dirs = [
        Path.cwd(),
        HOME / "Projects",
        HOME / "Desktop",
    ]
    _msg_lower_ctx = message.lower()
    # Also pull any directory-looking tokens from the message
    for token in re.findall(r'[A-Za-z]:\\[^\s\'"]+|~/[^\s\'"]+', message):
        try:
            _ctx_search_dirs.append(Path(token).expanduser())
        except Exception:
            pass
    _ctx_names = ['.friday-context.md', 'AGENTS.md', '.friday-context.txt']
    _ctx_found = []
    for d in _ctx_search_dirs:
        if not d.is_dir():
            continue
        for name in _ctx_names:
            p = d / name
            if p.exists():
                try:
                    _ctx_found.append((str(p), p.read_text(encoding='utf-8', errors='replace')[:3000]))
                except Exception:
                    pass
    if _ctx_found:
        ctx_block = '\n\n'.join(f"[{path}]\n{content}" for path, content in _ctx_found[:2])
        # Project/code context — public unless the file itself carries PII.
        #
        # DELIBERATELY still _T1, unlike the wiki section above.
        # "Match your neighbours" resolves differently here because the
        # neighbours differ: this sits in the code-context layer beside MATCHED
        # SKILLS and EPISTEMIC STATE, which are _T1, not beside the personal
        # corpus. Measured on the reference machine: every real AGENTS.md /
        # .friday-context.md file classifies TIER_1, and none carries
        # detectable PII. Fail-closing would therefore withhold benign coding
        # documents from the cloud on every coding turn — total capability
        # loss for zero measured privacy gain, and the exact over-redaction
        # shape this file's history keeps repeating.
        # Genuine secrets are still caught: _API_KEY_RE and the Layer 1a contact
        # patterns run on this text like any other.
        # Flip the fallback to _T2 if that trade ever stops being right.
        add(f"\n== PROJECT CONTEXT FILES ==\n{ctx_block}", classify(ctx_block, _T1))
        sources_consulted.append('context_files')

    # Layer 2.6: Portable skills (SKILL.md registry) whose triggers match the
    # message. Injecting the matched skill's procedure is what makes a learned or
    # imported skill actually shape behavior on the next turn.
    try:
        import agent_friday.skill_registry as _skreg
        _skill_block = _skreg.build_injection(message, limit=3)
        if _skill_block:
            add(f"\n== MATCHED SKILLS (follow when relevant) ==\n{_skill_block}", _T1)
            sources_consulted.append('skills')
    except Exception:
        pass

    # Layer 3: Vision context (from Gemini screen capture) — the screen could
    # show anything private, so treat it as private by default.
    if vision_description:
        # What a screen shows (a page, a mail, a dialog) is the source's words: the
        # one data envelope (services/untrusted_input), never part of the instructions.
        from agent_friday.services.untrusted_input import wrap as _data_envelope
        add(
            f"\n== SCREEN VISION (what the user's screen shows) ==\n"
            f"{_data_envelope(vision_description[:1500])}",
            classify(vision_description, _T2),
        )
        sources_consulted.append('vision')

    # Layer 4: SMART context — only the wiki sections this turn likely needs.
    # Keyword-routed (career/family/finance/health/person-name) plus workspace
    # hints. Anything missing can be fetched on demand via search_wiki /
    # read_wiki tools. Capped ~8KB to keep the system prompt lean.
    try:
        wiki_smart = _load_smart_context(message, workspace,
                                         include_people=_people_trust_allowed(provider))
        if wiki_smart:
            _smart_text = (
                "\n== PERSONAL CONTEXT (smart-loaded for this turn) ==\n"
                "If you need a fact not present here, call search_wiki "
                "(keyword search) or read_wiki (specific file).\n\n"
                f"{wiki_smart}"
            )
            # Smart context mixes family/professional (private) with finance/
            # health/legal (sensitive) — classify so cloud drops the sensitive bits.
            add(_smart_text, classify(_smart_text, _T2))
            sources_consulted.append('wiki_smart')
            # One block of pages chosen together; counted as one source.
            _retrieved += 1
    except Exception as _e:
        add(f"\n== PERSONAL CONTEXT ==\n(smart-context load failed: {_e})", _T1)

    # Consume only a prediction already available after ordinary preparation.
    # Source guidance adds no retrieval or factual claims. In particular the
    # graph helper can rebuild its index, so it is not a free preparation step.
    if pilot is not None and getattr(pilot, "arm", None) == "assisted":
        try:
            family = pilot.plan()
            if family == "knowledge":
                add("\n== POSSIBLE SOURCE: PERSONAL KNOWLEDGE ==\n"
                    "The existing personal context may be relevant. For missing "
                    "facts about the owner, consider search_wiki, read_wiki, or "
                    "knowledge_query. This suggestion is not evidence and does "
                    "not imply that a search ran. The user's requested sources "
                    "and restrictions take precedence.", _T1)
                pilot.increment("context_blocks")
            elif family == "apps":
                add("\n== POSSIBLE INFORMATION SOURCES ==\n"
                    "Connected calendar, email, or task read tools may be relevant. "
                    "Use only sources needed for the user's request; follow any "
                    "source restrictions they gave. This suggestion does not "
                    "mean a lookup ran or authorize an action.", _T1)
                pilot.increment("context_blocks")
            elif family == "files":
                add("\n== POSSIBLE SOURCE: WORKSPACE FILES ==\n"
                    "Workspace files may contain the answer; consider search_files "
                    "or read_file within the user's request. This suggestion is "
                    "not evidence that a file exists or was read. The user's "
                    "requested sources and restrictions take precedence.", _T1)
                pilot.increment("context_blocks")
        except Exception:
            pass

    # ── A6: authoritative clock. TIER_1 BY CONTRACT — a date injection that
    # lives in a TIER_2 section is redacted by vault gating for cloud seats,
    # leaving those seats with no date at all and models doing their own
    # (wrong) weekday arithmetic. ──
    #
    # ORDERED LAST. It renders `%Y-%m-%d %H:%M` — minute resolution — so
    # anywhere near the top of the prompt every turn that crosses a minute
    # boundary changes a byte ~2,500 tokens in and invalidates the prompt
    # cache on BOTH backends from there down. Measured on the local seat's
    # own log: the hourly job re-processed 25,366 tokens in 16.3 s every
    # single hour, while the immediately-following call in the same slot
    # re-processed 430 tokens in 0.7 s. Same prompt, one minute apart in the
    # clock line. `services/prompt_cache.VOLATILE_MARKER` splits the cloud
    # payload on this header, so everything above it is what gets cached.
    #
    # Its authority, TIER_1 status and drop class are untouched — render
    # position is orthogonal to both, and last is if anything the stronger
    # position for an instruction the model must not override.
    try:
        from agent_friday.services.clock import clock_context_block
        _clock_section = (_T1, clock_context_block())
    except Exception:
        _clock_section = None
    # LIVE CAPABILITY STATE, right behind the clock and for the same reason:
    # it is true of the machine right now, not of anything remembered. It
    # rides in the volatile tail (after prompt_cache.VOLATILE_MARKER) so a
    # key appearing or a seat dying changes the model's picture on the next
    # turn without churning the cached prefix. Absent and unconfigured must
    # be different words to the model, or it tells the user a wired, unkeyed
    # backend "is not a tool". See services/capability_state.py.
    try:
        from agent_friday.services import capability_state as _cs
        _cap_block = _cs.describe_for_model()
        if _cap_block:
            add(_cap_block, _T1)
    except Exception:
        pass

    # security-boundary.md §20: the retrieval ledger. One row per named,
    # tier-tagged section, written HERE — before gating decides what
    # survives — so the record exists regardless of gating posture. This is
    # the fix for §1.4: vault access-log rows stop entirely when prompt
    # gating is off (today's posture), so an ungated cloud prompt produced
    # NO record anywhere of what vault material it carried. Never allowed
    # to break assembly: a ledger failure is swallowed, not raised.
    if _retrieved:
        try:
            from agent_friday.services import presence as _presence
            _presence.emit("retrieval", "once", n=int(_retrieved),
                           turn=_presence.current_turn())
        except Exception:
            pass
    # Stable first, then the clock header (the cache boundary), then what
    # this message chose.
    sections = _stable + ([_clock_section] if _clock_section else []) + _volatile
    _ledger_sections, _plan_info = sections, None
    if slicer is not None:
        try:
            sections, _plan_info = slicer.apply_sections(
                sections, len(_stable) + (1 if _clock_section else 0))
        except Exception:
            sections, _plan_info = _ledger_sections, None
    try:
        from agent_friday.services import retrieval_ledger as _rl
        from agent_friday.services.egress_gate import is_local_provider as _is_local
        _rl.record_assembly(
            _ledger_sections,
            turn_id=_rl.new_turn_id(),
            destination_class=("cloud" if _is_cloud_model_tag(model)
                               else "local" if _is_local(provider) else provider),
            gated=vault_control is not None,
            policy_source=_vault_policy().source,
            plan_info=_plan_info,
        )
    except Exception:
        pass

    # Assemble. With a vault_control + cloud provider this gates by tier
    # (TIER_1 in full, TIER_2 redacted, TIER_3 dropped). Otherwise it's a
    # plain join — identical to the legacy ungated behavior.
    if vault_control is not None:
        try:
            return vault_control.assemble_prompt(
                sections, provider, fallback=vault_fallback, model=model
            ), sources_consulted
        except VaultAccessDenied:
            raise
        except Exception as _ae:
            # Fail closed: a gate that could not run must not hand a cloud
            # model the sections it would have withheld. A local seat still
            # gets everything; anything else gets the public sections only.
            print(f"  [VAULT] assemble failed; sending public sections only to a cloud model: {_ae}")
            return _public_sections_only(sections, provider, model), sources_consulted
    return '\n'.join(t for _, t in sections), sources_consulted


def _public_sections_only(sections, provider, model):
    """The prompt when the vault gate itself failed: everything for a local
    seat, only TIER_1 sections for any other destination. Pure."""
    try:
        # The vault's own notion of local (VaultAccessControl.can_access).
        from agent_friday.privacy.vault_access import LOCAL_PROVIDERS as _LOCAL
        local = (not _is_cloud_model_tag(model)) and str(provider or "").lower() in _LOCAL
    except Exception:
        local = False
    if local:
        return '\n'.join(t for _, t in sections if t)
    return '\n'.join(t for tier, t in sections if t and tier == 1)


def _load_smart_context(user_message, workspace=None, include_people=True):
    """Load only relevant wiki context based on the user's message and active workspace.

    Keyword-driven loader — instead of dumping the full ~80KB wiki into every
    system prompt, we route on intent: career talk pulls professional/, family
    talk pulls family/ + legal/, person names trigger a trust-graph hit, etc.
    The result is capped at ~8KB. Anything the loader missed, Claude can pull
    on demand via the search_wiki / read_wiki tools.
    """
    context_parts = []

    # ALWAYS: core identity (first 500 chars only — enough to anchor)
    core_profile = WIKI_DIR / "identity" / "core-profile.md"
    if core_profile.exists():
        try:
            text = wiki_read_text(core_profile)[:500]
            context_parts.append(f"== CORE IDENTITY ==\n{text}")
        except Exception:
            pass

    # ALWAYS: today's date and active workspace
    context_parts.append(f"Today: {date.today().isoformat()}")
    if workspace:
        context_parts.append(f"Active workspace: {workspace}")

    msg_lower = (user_message or "").lower()

    # Career / job keywords
    if any(w in msg_lower for w in ['career', 'job', 'role', 'interview', 'resume', 'application', 'salary', 'pipeline']):
        _load_section(context_parts, WIKI_DIR / "professional", max_bytes=40_000)

    # Family keywords
    if any(w in msg_lower for w in ['family', 'daughter', 'son', 'child', 'partner', 'spouse']):
        _load_section(context_parts, WIKI_DIR / "family", max_bytes=20_000)
        _load_section(context_parts, WIKI_DIR / "legal", max_bytes=20_000)

    # Finance keywords
    if any(w in msg_lower for w in ['finance', 'money', 'budget', 'investment', 'bank', 'tax']):
        _load_friday_data(context_parts, "finance", max_bytes=10_000)

    # Health keywords
    if any(w in msg_lower for w in ['health', 'medication', 'doctor', 'appointment', 'insurance']):
        _load_friday_data(context_parts, "health", max_bytes=10_000)

    # Person-name detection — pull the trust-graph entry for anyone named.
    # Never for a cloud model: people trust stays home (trust/people.py).
    # One store and one naming rule (people_graph.graph_at().load(), as the trust circle and query_trust_graph): a
    # person is found by display name, alias or key, and headed by the display name.
    if include_people:
        try:
            from agent_friday.people_graph import graph_at
            people = graph_at(FRIDAY_DIR).load().get('people') or {}
            entries = people.items() if isinstance(people, dict) else ((None, p) for p in people)
            for key, entry in entries:
                if not isinstance(entry, dict):
                    continue
                shown = str(entry.get('name') or key or '').strip()
                names = [shown, str(key or '')] + [str(a) for a in (entry.get('aliases') or [])]
                # whole words only: a short alias ("Mo") must not match inside "more"
                if shown and any(n.strip() and re.search(r"(?<!\w)" + re.escape(n.strip().lower()) + r"(?!\w)", msg_lower)
                                 for n in names):
                    context_parts.append(
                        f"== TRUST GRAPH: {shown} ==\n{json.dumps(entry, indent=2, default=str)[:1500]}"
                    )
        except Exception:
            pass

    # Projects / business keywords
    if any(w in msg_lower for w in ['futurespeak', 'business', 'client', 'project', 'revenue']):
        _load_friday_data(context_parts, "futurespeak", max_bytes=10_000)

    # Workspace-specific context
    if workspace == 'news':
        _load_latest_briefing_summary(context_parts)
    elif workspace == 'career':
        _load_section(context_parts, WIKI_DIR / "professional", max_bytes=40_000)

    # THE CAP IS NOT 200,000 CHARACTERS. "1M context window means we can
    # afford generous context" is true of a cloud seat and catastrophic on a
    # local one.
    #
    # Measured on the reference machine. "what is on my calendar
    # tomorrow" loads 563 characters. "email Alex about the interview" trips
    # the career branch and loads 41,760 — about 10,400 tokens — because that
    # branch alone passes max_bytes=40_000. The docstring above claims ~8KB;
    # nothing enforced it. On Bonsai at ~450 tokens/second of prompt
    # processing, that block costs 23 seconds, and because it is keyed to the
    # user's wording it lands differently every turn, so llama.cpp's prefix
    # cache never reuses a byte of it. A cached turn on that seat costs 0.4 to
    # 5 seconds; an uncached one costs 35 to 50. This block is why.
    #
    # So: bound it, and when it must be cut, cut by RELEVANCE rather than by
    # whatever `_load_section` happened to append first. The first two parts
    # (core identity, today's date) are anchors and are never dropped. What
    # goes is named in the prompt, and `search_wiki` / `read_wiki` remain the
    # honest route to anything omitted — which is what makes this a latency
    # fix rather than a capability cut.
    anchors, rest = context_parts[:2], context_parts[2:]
    budget = _smart_context_budget()
    result = "\n\n".join(context_parts)
    if len(result) <= budget or not rest:
        return result

    order = None
    try:
        from agent_friday.services import tool_selector
        order = tool_selector.rank_texts(rest, user_message or "")
    except Exception:
        order = None
    if not order:
        order = list(range(len(rest)))

    kept_idx, used = [], sum(len(a) + 2 for a in anchors)
    for i in order:
        block = rest[i]
        if used + len(block) + 2 > budget:
            continue
        kept_idx.append(i)
        used += len(block) + 2
    kept_idx.sort()                      # preserve the loader's original order
    dropped = len(rest) - len(kept_idx)
    parts = anchors + [rest[i] for i in kept_idx]
    if dropped:
        parts.append(
            f"[{dropped} context section(s) were left out of this turn to keep "
            f"the prompt fast. Nothing was deleted: call search_wiki for a "
            f"keyword search or read_wiki for a specific file.]")
    result = "\n\n".join(parts)
    _log.info("smart context bounded: %d -> %d chars (%d of %d sections kept)",
              sum(len(p) + 2 for p in context_parts), len(result),
              len(kept_idx), len(rest))
    return result


def _smart_context_budget() -> int:
    """Characters of wiki context this turn can afford, from the serving seat.

    A cloud seat with a huge window can take the old generous allowance; a
    local 64K seat cannot. Falls back to a conservative figure rather than the
    old 200,000 whenever the window cannot be read, because being wrong in the
    generous direction is what caused the problem.
    """
    try:
        from agent_friday.core import _load_settings
        cr = (_load_settings() or {}).get("capability_routing") or {}
        model = ((cr.get("reasoning") or {}).get("model") or "").strip()
        if model:
            from agent_friday.services.tool_budget import _window
            window = _window(model)
            if window:
                # ~12% of the window, in characters at the usual 4:1. On a 64K
                # seat that is ~31,000 characters, roughly 7,800 tokens, which
                # is generous against the 563 a typical turn actually needs and
                # still far below the 41,760 that made turns unusable.
                return max(8_000, int(window * 4 * 0.12))
    except Exception:
        pass
    return 32_000


def _generate_wiki_indexes():
    """Create _index.md in each wiki directory listing files with one-line descriptions.

    Called at startup so the agent can read a directory's table of contents before
    deciding which full articles to load — dramatically reduces context waste. A
    directory whose articles change while the server runs (the briefings) rebuilds
    its own index on every write (services/briefing_files).
    """
    from agent_friday.services.wiki_engine import write_wiki_index
    if not WIKI_DIR.exists():
        return
    for directory in [WIKI_DIR] + [p for p in WIKI_DIR.rglob('*') if p.is_dir()]:
        write_wiki_index(directory)


def _load_section(parts, directory, max_bytes=20_000):
    """Load wiki section files up to max_bytes (most-recent first).

    Loads _index.md first so the agent sees the directory's table of contents
    before deciding which full articles to read on demand.
    """
    if not directory.exists():
        return
    # Always load index first if available
    index_file = directory / '_index.md'
    if index_file.exists():
        try:
            idx_text = wiki_read_text(index_file)[:2000]
            parts.append(f"== {directory.name.upper()} INDEX ==\n{idx_text}")
        except Exception:
            pass
    total = 0
    try:
        files = sorted(directory.glob("*.md"), key=lambda x: x.stat().st_mtime, reverse=True)
    except Exception:
        return
    for f in files:
        if f.name == '_index.md':
            continue  # already loaded above
        if total >= max_bytes:
            break
        try:
            text = wiki_read_text(f)
        except Exception:
            continue
        chunk = text[:max_bytes - total]
        parts.append(f"== {f.stem.upper()} ==\n{chunk}")
        total += len(chunk)


def _load_friday_data(parts, subdir, max_bytes=10_000):
    """Load JSON files from ~/.friday/<subdir>/, most-recent first."""
    data_dir = FRIDAY_DIR / subdir
    if not data_dir.exists():
        return
    total = 0
    try:
        files = sorted(data_dir.glob("*.json"), key=lambda x: x.stat().st_mtime, reverse=True)
    except Exception:
        return
    for f in files:
        if total >= max_bytes:
            break
        try:
            text = wiki_read_text(f)
        except Exception:
            continue
        chunk = text[:max_bytes - total]
        parts.append(f"== {subdir.upper()}/{f.stem} ==\n{chunk}")
        total += len(chunk)


def _load_latest_briefing_summary(parts):
    """Note the most recent briefing exists; don't load the full HTML."""
    from agent_friday.services import briefing_files
    newest = briefing_files.latest(FRIDAY_DIR / "wiki" / "briefings")
    if newest is not None:
        parts.append(f"== LATEST BRIEFING ==\nMost recent: {newest.name} (use get_briefing tool to read it)")
