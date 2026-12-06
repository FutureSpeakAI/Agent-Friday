"""The A2UI data broker (D2): the only code that turns a workspace document's declared bindings into data.

Contract draft 3, section 3. A document declares bindings in `createSurface.metadata.friday.bindings` as
`{name: {path, query, params}}`; the profile (V7) already holds that every bound path sits under one of them. The
broker holds the rest:

* the query and every parameter must be in the closed VOCABULARY below, typed; anything else refuses the WHOLE
  document (rule V7) before anything is read. The vocabulary grows one reviewed query at a time (D-C);
* queries read through the same in-process adapters the device content routes use (tv_gateway/ws_content.ADAPTERS),
  or the governance receipt store (services/governance_receipts), never a host path, and return plain rows. `ws.rows`
  is the generic one: any section an adapter serves, as four capped strings (title, detail, when, state) and nothing
  else of the row;
* every query names the workspace and section it reads (`reads`), so a view can be held to its own workspace's
  declared sections;
* a row holding a URL is dropped and counted, so one odd page title can't blank the whole view; the renderer then
  re-checks every bound value anyway (V8/V11);
* the answer is keyed by the binding path (what a2ui_render.render takes as `data`), with `as_of` and `ttl_s`.

Who may ask (the device's read right) is the route's business. tests/unit/test_a2ui_broker.py holds each rule.
"""
from __future__ import annotations

import re
import time
import unicodedata
from datetime import date, datetime, timezone
from typing import Callable

from agent_friday.services import a2ui_profile as prof

TTL_S = 30
SECTIONS_MAX = 40
PROJECTS_MAX = 40
ROWS_MAX = 40
TITLE_MAX = 120
DETAIL_MAX = 160
WHEN_MAX = 40
STATE_MAX = 30


class BrokerRefused(ValueError):
    """The document asks for data outside the closed vocabulary. `rule` is always V7 (data)."""

    def __init__(self, detail: str):
        super().__init__("V7: " + detail)
        self.rule, self.detail = "V7", detail


def _int_param(lo: int, hi: int) -> Callable:
    def check(v):
        return isinstance(v, int) and not isinstance(v, bool) and lo <= v <= hi
    return check


#: The phone's stricter URL rule (friday-phone core A2uiProfile.java PHONE_URL): an sms: or content: address, or a bare
#: name with a common top-level part. The phone refuses a whole view holding one (V8), so nothing it matches is sent.
_DEVICE_SCHEME = re.compile(r"(?<![\w])(?:sms|content)\s*:", re.I)
_BARE_DOMAIN = re.compile(r"(?<![\w])([a-z0-9-]+)\.(?:com|org|net|io|ai|dev|app|co|me|xyz|ru|cn|info|biz|gov|edu|tv|us|uk)(?![\w])",
                          re.I)


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _tz():
    """The zone days are counted in: this PC's own (None); tests fix it."""
    return None


def _phone_form(text: str) -> str:
    """The form the phone checks too: its rule runs on the text and on the NFKC form (A2uiProfile.hasUrl), so a fullwidth,
    one-dot-leader or circled domain counts. The NFKC form is used whenever the phone's rule finds something there."""
    folded = unicodedata.normalize("NFKC", text)
    if folded != text and (_BARE_DOMAIN.search(folded) or _DEVICE_SCHEME.search(folded)):
        return folded
    return text


def device_text(text: str) -> str:
    """text with every bare domain the phone refuses written as its name ("sample.com" -> "sample"), until none is left
    ("a.co.uk" -> "a"), in the form the phone reads it (_phone_form)."""
    text = _phone_form(text)
    for _ in range(4):
        out = _BARE_DOMAIN.sub(r"\1", text)
        if out == text:
            break
        text = out
    return text


def device_refuses(text: str) -> bool:
    """A URL by the PC's rule or the phone's, on the text and its NFKC form as the phone checks: the row is not sent."""
    folded = unicodedata.normalize("NFKC", text)
    return prof.has_url(text) or any(bool(p.search(t)) for p in (_DEVICE_SCHEME, _BARE_DOMAIN) for t in (text, folded))


def _parse_when(value):
    """(datetime in UTC, False) for a timestamp, (date, True) for a bare date, or None."""
    if not isinstance(value, str) or not value.strip():
        return None
    v = value.strip()
    try:
        if len(v) == 10:
            return date.fromisoformat(v), True
        dt = datetime.fromisoformat(v.replace("Z", "+00:00"))
    except ValueError:
        return None
    return (dt if dt.tzinfo else dt.astimezone()).astimezone(timezone.utc), False


def _short_date(d: date, today: date) -> str:
    return "%s %d" % (d.strftime("%b"), d.day) + ("" if d.year == today.year else ", %d" % d.year)


def when_words(value) -> str:
    """A time as a person says it, near now ("5 min ago", "yesterday", "in 3 h") or as a short date further away
    ("Oct 20"); "" for anything that is not a time. Never the raw ISO string (vc88 frames: it wrapped)."""
    got = _parse_when(value)
    if got is None:
        return ""
    now = _now()
    today = now.astimezone(_tz()).date()
    if got[1]:
        days = (got[0] - today).days
        return {0: "today", -1: "yesterday", 1: "tomorrow"}.get(days) or (
            "%d days ago" % -days if -7 < days < 0 else "in %d days" % days if 0 < days < 7 else _short_date(got[0], today))
    secs = (now - got[0]).total_seconds()
    ahead, secs = secs < 0, abs(secs)
    if secs < 60:
        return "just now" if not ahead else "in a minute"
    if secs < 3600:
        return ("in %d min" if ahead else "%d min ago") % (secs // 60)
    if secs < 86400:
        return ("in %d h" if ahead else "%d h ago") % (secs // 3600)
    days = (got[0].astimezone(_tz()).date() - today).days      # a day away by the calendar, not by 24 h
    if days == 1:
        return "tomorrow"
    if days == -1:
        return "yesterday"
    if 0 < abs(days) < 7:
        return ("in %d days" if days > 0 else "%d days ago") % abs(days)
    return _short_date(got[0].astimezone(_tz()).date(), today)


class _Run:
    """One resolve: who reads (the sensitivity the rows are stamped with), what was dropped, and each source read once."""

    def __init__(self, sensitivity: str):
        self.sensitivity, self.dropped, self._read = sensitivity, 0, {}

    def rows(self, adapter) -> list:
        """An adapter's rows (read once per view), with every row that holds a URL anywhere dropped; each query counts
        its drops."""
        if adapter.__name__ not in self._read:
            self._read[adapter.__name__] = list(adapter.pages(self.sensitivity))
        return self.clean(self._read[adapter.__name__])

    def clean(self, rows) -> list:
        """Rows as a device may get them: each bare domain written as its name (device_text), then every row that still
        holds a URL by the PC's rule or the phone's dropped and counted."""
        out = []
        for row in rows:
            # a URL as the PC reads the original (a domain with a path, a scheme) drops the row before any rewrite
            if any(isinstance(v, str) and prof.has_url(v) for v in row.values()):
                self.dropped += 1
                continue
            row = {k: device_text(v) if isinstance(v, str) else v for k, v in row.items()}
            if any(isinstance(v, str) and device_refuses(v) for v in row.values()):
                self.dropped += 1
                continue
            out.append(row)
        return out


def _knowledge(run: _Run) -> list:
    from agent_friday.tv_gateway import ws_knowledge
    return run.rows(ws_knowledge)


def _sections(params: dict, run: _Run) -> list:
    counts: dict = {}
    for r in _knowledge(run):
        name = str(r.get("line") or "")
        counts[name] = counts.get(name, 0) + 1
    return [{"name": k, "count": n} for k, n in sorted(counts.items())][:SECTIONS_MAX]


def _recent(params: dict, run: _Run) -> list:
    limit = params.get("limit", 12)
    return [{"title": str(r.get("title") or ""), "section": str(r.get("line") or ""), "when": when_words(r.get("when"))}
            for r in _knowledge(run)[:limit]]


def _projects(params: dict, run: _Run) -> list:
    """His FutureSpeak projects by name: the name, how its deploy stands in words, when it last changed. Nothing else
    of a project (no path, address, description or commit message) is in the adapter's row to begin with."""
    from agent_friday.tv_gateway import ws_futurespeak
    return [{"name": r["title"], "status": ws_futurespeak.STATE_WORDS.get(r["state"], "unknown"),
             "when": when_words(r["when"])}
            for r in run.rows(ws_futurespeak)][:PROJECTS_MAX]


def _served_adapter(params: dict):
    """The content adapter serving params' workspace section, or None."""
    from agent_friday.tv_gateway import ws_content
    return ws_content.ADAPTERS.get(params["ws"], {}).get(params["section"])


def _text(value, cap: int) -> str:
    """A plain one-line string of at most cap characters; anything that is not a string is empty."""
    if not isinstance(value, str):
        return ""
    return "".join(c for c in value if c.isprintable())[:cap]


def _rows(params: dict, run: _Run) -> list:
    """Any served section's rows as {title, detail, when, state}: only those four, each a capped plain string. The
    adapter's other fields (ref, sensitivity, anything a future adapter adds) never reach the document."""
    return [{"title": _text(r.get("title"), TITLE_MAX), "detail": _text(r.get("line"), DETAIL_MAX),
             "when": _text(when_words(r.get("when")), WHEN_MAX), "state": _text(r.get("state"), STATE_MAX)}
            for r in run.rows(_served_adapter(params))[:params["limit"]]]


def _name(value) -> bool:
    """A workspace or section id: lower-case ASCII letters, digits and underscores."""
    return (isinstance(value, str) and 0 < len(value) <= 40 and value.isascii()
            and all(c.islower() or c.isdigit() or c == "_" for c in value))


def _governance_store():
    from agent_friday.services import governance_receipts
    governance_receipts.refresh()
    return governance_receipts


def _receipts_recent(params: dict, run: _Run) -> list:
    """The owner's newest receipts in plain words: when, what happened, the model, and where it ran (blank when the
    receipt is not a model's)."""
    gr = _governance_store()
    rows = [{"when": datetime.fromtimestamp(r.at, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"), "what": r.line,
             "model": r.model or "", "where": gr.WHERE_WORDS[r.where] if r.family == "model" else ""}
            for r in gr.recent(limit=params.get("limit", 20))]
    return run.clean(rows)


def _receipts_models(params: dict, run: _Run) -> list:
    return run.clean(_governance_store().models()[:SECTIONS_MAX])


def _provider_caps(params: dict, run: _Run) -> list:
    """Each provider with a daily cap of its own, in plain words: the provider, its cap, today's spend and whether
    its paid calls are paused (services/spend_guard.provider_caps_status). Read only: a cap changes by asking."""
    from agent_friday.services import spend_guard
    from agent_friday.services import spending_caps
    rows = [{"provider": r["label"], "cap": spending_caps.provider_cap_words(r["cap"]),
             "spent": "$%.2f" % r["spent_today"],
             "state": "paused until tomorrow" if r["tripped"] else "running"}
            for r in spend_guard.provider_caps_status()]
    return run.clean(rows[:SECTIONS_MAX])


def _priority_factors(params: dict, run: _Run) -> list:
    """What Friday weighs when she orders Home, each with its weight and the recommended one (NS-4.3-3)."""
    from agent_friday.services import priority_weights
    return run.clean(priority_weights.rows())


#: query -> (allowed params with their checks, resolver). Reviewed additions only (contract D-C).
VOCABULARY: dict = {
    "knowledge.sections": ({}, _sections),
    "knowledge.recent": ({"limit": _int_param(1, 20)}, _recent),
    "futurespeak.projects": ({}, _projects),
    "ws.rows": ({"ws": _name, "section": _name, "limit": _int_param(1, ROWS_MAX)}, _rows),
    "governance.recent": ({"limit": _int_param(1, 50)}, _receipts_recent),
    "governance.models": ({}, _receipts_models),
    "governance.provider_caps": ({}, _provider_caps),
    "priorities.factors": ({}, _priority_factors),
}

#: query -> what it reads, as (workspace, device-block section), from its checked params. A view is served only where
#: it reads its own workspace and every section is declared (test_a2ui_broker: test_every_query_names_the_section_it_reads).
READS: dict = {
    "knowledge.sections": lambda params: ("knowledge", "pages"),
    "knowledge.recent": lambda params: ("knowledge", "pages"),
    "futurespeak.projects": lambda params: ("futurespeak", "projects"),
    "ws.rows": lambda params: (params["ws"], params["section"]),
    "governance.recent": lambda params: ("governance", "receipts"),
    "governance.models": lambda params: ("governance", "receipts"),
    "governance.provider_caps": lambda params: ("governance", "spending"),
    "priorities.factors": lambda params: ("priorities", "factors"),
}
#: query -> params it must be sent (the rest have defaults).
REQUIRED: dict = {"ws.rows": {"ws", "section", "limit"}}
#: query -> a check of its params together, after each one passed its own.
TOGETHER: dict = {"ws.rows": lambda params: _served_adapter(params) is not None}


def reads(doc) -> frozenset:
    """The (workspace, section) pairs a document's declared bindings read. Raises BrokerRefused like check_bindings."""
    return frozenset(READS[query](params) for _path, query, params in check_bindings(doc))


def check_bindings(doc) -> list:
    """The declared bindings, each checked against the vocabulary: [(path, query, params)]. Raises BrokerRefused."""
    meta = {}
    for message in doc if isinstance(doc, list) else []:
        body = message.get("createSurface") if isinstance(message, dict) else None
        if isinstance(body, dict):
            meta = body.get("metadata") or {}
    declared = ((meta.get("friday") or {}).get("bindings") or {}) if isinstance(meta, dict) else {}
    if not isinstance(declared, dict):
        raise BrokerRefused("bindings are a map of name to {path, query, params}")
    out = []
    for name, b in declared.items():
        if not isinstance(b, dict) or set(b) - {"path", "query", "params"}:
            raise BrokerRefused("binding %r is not {path, query, params}" % str(name)[:40])
        path, query, params = b.get("path"), b.get("query"), b.get("params", {})
        if not isinstance(path, str) or not path.startswith("/") or ".." in path:
            raise BrokerRefused("binding %r has no plain path" % str(name)[:40])
        if query not in VOCABULARY:
            raise BrokerRefused("query %r is not in the closed vocabulary" % str(query)[:60])
        allowed, _ = VOCABULARY[query]
        if not isinstance(params, dict) or set(params) - set(allowed):
            raise BrokerRefused("query %s takes no such parameter" % query)
        if missing := REQUIRED.get(query, set()) - set(params):
            raise BrokerRefused("query %s needs %s" % (query, ", ".join(sorted(missing))))
        for key, value in params.items():
            if not allowed[key](value):
                raise BrokerRefused("query %s: parameter %s is out of range" % (query, key))
        if not TOGETHER.get(query, lambda p: True)(params):
            raise BrokerRefused("query %s: nothing is served for those parameters" % query)
        out.append((path, query, params))
    return out


def _put(data: dict, path: str, value) -> None:
    parts = [p for p in path.split("/") if p]
    cur = data
    for p in parts[:-1]:
        cur = cur.setdefault(p, {})
    if parts:
        cur[parts[-1]] = value


def resolve(doc, *, sensitivity: str) -> dict:
    """{data, as_of, ttl_s, dropped} for a document's declared bindings. Raises BrokerRefused before reading anything."""
    wanted = check_bindings(doc)
    run = _Run(sensitivity)
    data: dict = {}
    for path, query, params in wanted:
        _, resolver = VOCABULARY[query]
        _put(data, path, resolver(params, run))
    as_of = datetime.fromtimestamp(time.time(), timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    return {"data": data, "as_of": as_of, "ttl_s": TTL_S, "dropped": run.dropped}
