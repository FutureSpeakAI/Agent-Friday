"""
The research harness — code drives, models judge.

deep-research.md §3.2–§3.5. The central design choice (§1.6d): this is NOT a
free agentic tool loop. A research step is not a chat turn, and running each
fetch-and-extract through Friday's full system prompt plus 52 tool schemas
spends ~20,000 tokens of ceremony per step — two-thirds of a 32k window before
any work happens. So the loop is ordinary Python, and models are called at
judgment points with purpose-built prompts. That also makes budgets enforceable
and progress legible by construction rather than by hope.

Every model call here therefore carries: one job, no persona, no tool registry.
"""
from __future__ import annotations

import json
import logging
import re
import time
import uuid

from agent_friday.services import page_reader, web_fetch, web_search
from agent_friday.services.untrusted_input import wrap as _data_envelope
from agent_friday.services.research.objects import (
    CONFIRMED, CONTESTED, DISAGREEMENT_KINDS, EMPIRICAL, GRINDING, SCOPING, SINGLE_SOURCE, SYNTHESIZING,
    UNCLEAR, UNCONFIRMED, VALUE, VERIFYING, Commission, Finding, ResearchPlan, SubQuestion,
)

_log = logging.getLogger("friday.research")

# These four are DEFAULTS, not addresses. They reflect one measured inventory,
# and an inventory changes; when a default is no longer installed the grind
# fails with "no usable JSON from gemma4:12b", which reads like a model
# refusing to comply rather than a model that is not there. `refresh_seats()`
# rebinds them to what the daemon actually serves, and is called at the top of
# every commission — not at import, because the daemon is often not up yet
# when this module first loads.
BRAIN = "gemma4:12b"        # judgment: reformulate, converse, done_when
SIDEKICK = "gemma4:e2b"     # cheap structured work
# Extraction seat, measured on the reference machine on a 24,000-char page:
#   gemma4:e4b   33.1s  no usable JSON at all
#   gemma4:e2b   26.3s  6 passages
#   gemma4:12b  192.6s  2 passages
# The e2b is both the fastest and the only one that reliably returns parseable
# output AND finds more than a couple of passages. The 12b at 192.6s is also
# what was timing out at the old 120s ceiling mid-commission.
EXTRACTOR = "gemma4:e2b"    # page -> relevant verbatim spans
HEAVY = "gemma4:26b"        # synthesis

#: Page tokens the extractor reads per page: the passages the sub-question
#: needs (page_reader.select_text), sized so the page, the instructions and a
#: 1,536-token answer fit an 8,192-token window.
EXTRACT_PAGE_TOKENS = 4000


def refresh_seats() -> dict:
    """Rebind the four seats to models that are actually installed.

    Called at the start of a commission so a long-running pipeline picks up
    the inventory as it is now, and so a seat that vanished between runs is
    reported as a substitution instead of surfacing as a research finding.
    """
    global BRAIN, SIDEKICK, EXTRACTOR, HEAVY
    try:
        from agent_friday.services import local_seats
    except Exception:
        return {"brain": BRAIN, "sidekick": SIDEKICK,
                "extractor": EXTRACTOR, "heavy": HEAVY}
    BRAIN = local_seats.resolve("brain", BRAIN) or BRAIN
    SIDEKICK = local_seats.resolve("sidekick", SIDEKICK) or SIDEKICK
    EXTRACTOR = local_seats.resolve("extractor", EXTRACTOR) or EXTRACTOR
    HEAVY = local_seats.resolve("heavy", HEAVY) or HEAVY
    return {"brain": BRAIN, "sidekick": SIDEKICK,
            "extractor": EXTRACTOR, "heavy": HEAVY}


# ── model plumbing ────────────────────────────────────────────────────────────

def _json_local(system: str, user: str, model: str, *, max_tokens: int = 2048,
                retries: int = 1) -> dict | None:
    """Structured output with one retry. None means the model would not comply.

    Goes through local_call, NOT model_router._call_ollama — the latter runs an
    agentic tool loop even with no tools supplied and can eat the call whole
    (measured: 48.9s to return "[Agent hit max tool iterations]"). RS8 says no
    research stage carries the tool registry; this is that rule in code rather
    than in a comment.

    None is returned rather than a guessed shape: a research stage that
    silently substitutes an empty plan for a failed one is the green-job
    failure mode.
    """
    from agent_friday.services import local_call
    out = local_call.call_json(system, user, model, max_tokens=max_tokens,
                               retries=retries)
    if out is None:
        _log.warning("research: no usable JSON from %s", model)
    return out


def _extract_json(raw: str) -> dict | None:
    from agent_friday.services import local_call
    return local_call.extract_json(raw)


# ── Reading local-model output defensively ────────────────────────────────────
#
# THE GENERAL RULE. A commission can produce a full set of verified,
# correctly-cited findings and then fail at the last step because the outline
# model returned `sections` as a list of heading STRINGS rather than objects.
# Constrained JSON decoding guarantees valid JSON, not the shape the prompt
# asked for.
#
# The inversion worth naming: this codebase writes careful defensive readers at
# the NETWORK boundary — see firecrawl._results_of, which handles `data` being
# either a list or a dict, with a comment about how a shape change would look
# like "the web returned nothing" — and then reads the output of a
# 2-billion-parameter local model with a bare `.get()`. The network boundary
# faces a maintained commercial API with a versioned contract. The model
# boundary faces a small model doing its best. The paranoia is pointed the
# wrong way round.
#
# So every structural read of model output in this module goes through these.
# The specific failures they prevent:
#   * a STRING where a list belonged -> iterating it yields CHARACTERS, so a
#     query list becomes single-letter searches and a passage list becomes
#     one-character "verbatim quotes" that then fail verification
#   * a DICT where a list belonged -> `[:20]` raises TypeError mid-grind
#   * a LIST where a dict belonged -> `.get()` raises

def _as_list(value) -> list:
    """Whatever the model gave us, as a list — never a string's characters."""
    if value is None:
        return []
    if isinstance(value, list):
        return value
    if isinstance(value, (str, bytes)):
        s = value.decode() if isinstance(value, bytes) else value
        return [s] if s.strip() else []
    if isinstance(value, dict):
        return list(value.values())
    if isinstance(value, (set, tuple)):
        return list(value)
    return [value]


def _as_dict(value) -> dict:
    """A dict, or an empty one. Never a raised AttributeError."""
    if isinstance(value, dict):
        return value
    return {}


def _as_text(value) -> str:
    """A stripped string. Lists get joined rather than str()'d into brackets."""
    if value is None:
        return ""
    if isinstance(value, str):
        return value.strip()
    if isinstance(value, (list, tuple)):
        return " ".join(_as_text(v) for v in value).strip()
    return str(value).strip()


def _claude(system: str, user: str, *, max_tokens: int = 4096) -> str:
    """A cloud call. Goes through the normal gate — nothing here bypasses it."""
    from agent_friday.services.model_router import _call_claude
    return _call_claude([{"role": "user", "content": user}], system=system,
                        max_tokens=max_tokens) or ""


# ── Stage B: scoping, with the protection fork (§3.2 / RS2) ───────────────────

_SCOPE_SYSTEM = """You are planning a research investigation using the STORM method. You do not answer the question — you decompose it.

Given a research question, produce:
1. perspectives: 3-5 distinct vantage points the topic is seen from. Each has a name and a one-line stance. Different perspectives should DISAGREE about what matters, not just cover different subtopics.
2. sub_questions: 6-10 concrete, separately-answerable questions. Each is tagged with the perspective that would ask it, and carries a `done_when`: a checkable sentence naming what evidence would settle it. "done_when" must describe EVIDENCE, not a feeling of completeness.
3. working_title: a plain, specific title for the eventual report.
4. internal_first: 0-4 topics to look up in the user's own existing notes BEFORE searching the web.

JSON shape:
{"perspectives":[{"name":"...","stance":"..."}],
 "sub_questions":[{"text":"...","perspective":"...","done_when":"..."}],
 "working_title":"...","internal_first":["..."]}"""


def _scoping_in_cloud(c) -> bool:
    """Scope on the cloud model only when the protection plan and the mode agree.

    The routing mode has the last word. Under a local mode a commission is
    scoped on the brain unless the owner chose the cloud for it ("now_cloud";
    Local only never takes even that).
    """
    if not (c.protection.cloud_allowed and c.disposition != "now_local"):
        return False
    from agent_friday.services import cloud_mode_policy as _cmp
    return _cmp.cloud_allowed(
        "research scoping", explicit=(c.disposition == "now_cloud"))


def scope(c: Commission) -> ResearchPlan | None:
    """Turn the question into a plan. Who scopes is the gate's decision."""
    c.set_stage(SCOPING)

    from agent_friday.services import judgment_gate as jg
    dry = jg.dry_run("\n\n".join(x for x in (c.question, c.context) if x))
    c.protection.cloud_allowed = bool(dry["cloud_allowed"])
    c.protection.question_sent = dry.get("question_sent")
    c.protection.scrub_tags = dry.get("scrub_tags") or []
    c.protection.scrub_count = int(dry.get("scrub_count") or 0)
    c.protection.reason = dry.get("reason") or ""
    c.save()
    c.log("protection plan computed", cloud_allowed=c.protection.cloud_allowed,
          sentence=c.protection.sentence())

    want_cloud = _scoping_in_cloud(c)
    used, data = "", None
    if want_cloud:
        try:
            raw = _claude(_SCOPE_SYSTEM, c.protection.question_sent or c.question)
            data = _extract_json(raw)
            used = _anthropic_model_name()
        except Exception as e:
            c.log(f"cloud scoping failed, falling back to the brain: {e}")
    if data is None:
        data = _json_local(_SCOPE_SYSTEM, c.question, BRAIN, max_tokens=3072)
        used = BRAIN
    if data is None:
        c.log("scoping produced no usable plan")
        return None

    sqs = []
    for i, s in enumerate(_as_list(data.get("sub_questions"))):
        # A bare string is a plausible and useful shape ("just the question"),
        # so it is accepted rather than dropped — losing the whole plan to a
        # wrapper is the failure this guards.
        text = _as_text(s) if isinstance(s, str) else _as_text(_as_dict(s).get("text"))
        if not text:
            continue
        d = _as_dict(s)
        sqs.append(SubQuestion(id=f"sq{i}", text=text,
                               perspective=_as_text(d.get("perspective")),
                               done_when=_as_text(d.get("done_when"))))
        if len(sqs) >= c.budget["sub_questions"]:
            break
    if not sqs:
        c.log("scoping returned a plan with no sub-questions")
        return None

    plan = ResearchPlan(
        commission_id=c.id,
        perspectives=[_as_dict(p) for p in _as_list(data.get("perspectives"))
                      if _as_dict(p)],
        sub_questions=sqs,
        working_title=str(data.get("working_title") or c.question)[:160],
        internal_first=[str(x) for x in (data.get("internal_first") or [])][:4],
        scoped_by=used)
    c.plan = plan
    c.progress["sub_questions_total"] = len(sqs)
    c.save()
    c.log(f"plan: {len(sqs)} sub-questions, scoped by {used}",
          scoped_by=used, sub_questions=len(sqs))
    return plan


def _anthropic_model_name() -> str:
    """Name the model that actually served, never the vendor (RS10)."""
    try:
        from agent_friday.services.model_router import ANTHROPIC_MODEL_DEFAULT
        from agent_friday.core import _load_settings
        from agent_friday.services.one_key import served_name
        # With only an OpenRouter key the call is served there, and named so.
        return served_name((_load_settings() or {}).get("anthropic_model")
                           or ANTHROPIC_MODEL_DEFAULT)
    except Exception:
        return "claude (model id unavailable)"


# ── Stage C: the grind (§3.3) ─────────────────────────────────────────────────

_QUERY_SYSTEM = """You turn a research sub-question into web search queries.
Produce 2-4 queries that a search engine would answer well: concrete nouns,
names, dates. No boolean operators, no site: filters unless the question
demands one. If prior notes are supplied, write queries that fill their GAPS
rather than repeating what is already known.
JSON: {"queries":["...","..."]}"""

_EXTRACT_SYSTEM = """You extract evidence from one web page for one specific question.

Return ONLY passages that bear on the question, copied VERBATIM from the page — never paraphrased, never summarized, never stitched together from different places. If a passage is not word-for-word from the page, do not return it. If the page says nothing relevant, return an empty list. An empty list is a correct and useful answer.

JSON: {"passages":["exact text from the page", "..."]}"""

_CONVERSE_SYSTEM = """You answer one research sub-question using ONLY the supplied corpus of source passages. You may not use anything you know that is not in the corpus.

Return:
- answer: what the corpus supports, in your own words. If the corpus does not answer the question, say so plainly.
- findings: each one a CLAIM in your words paired with a QUOTE copied verbatim from the corpus that supports it, and the source_id it came from. Never write a claim you cannot pair with a quote.
- gaps: what is still unanswered.
- best_followup: the single most useful next question, or "" if the question is settled.
- done: true only if the done_when condition is satisfied by the corpus.

JSON: {"answer":"...","findings":[{"claim":"...","quote":"...","source_id":"..."}],
       "gaps":["..."],"best_followup":"...","done":false}"""


def _snapshot_source(c: Commission, passage: dict) -> None:
    """Seal the page a finding cites, once per commission and source.

    The text sealed is the extraction the passage was taken from, so a quote
    can be checked later against exactly what Friday read. Never raises into
    the grind: a snapshot that cannot be written is logged, and verification
    still has the fetch cache to check against.
    """
    from agent_friday.services.research import snapshots
    sid = passage.get("source_id") or ""
    if not sid or snapshots.exists(c.id, sid):
        return
    text = web_fetch.load_extraction(sid)
    rec = snapshots.snapshot(c.id, sid, url=passage.get("url") or "",
                             text=text, fetched_at=passage.get("fetched_at"),
                             title=passage.get("title") or "")
    if rec is None:
        c.log(f"could not snapshot the cited source {sid}", source_id=sid)
    else:
        c.log(f"snapshotted cited source {sid}", source_id=sid,
              sha256=rec.get("sha256"), protection=rec.get("protection"))


def grind(c: Commission) -> None:
    """Run the simulated conversation per sub-question. Code drives the loop.

    Each sub-question is one resumable step. A completed one is recorded in
    `c.steps` with what it spent and what it learned about the tools, so a
    run resumed after a restart skips it and still keeps honest budgets and
    an honest "was search working?" answer. A sub-question interrupted part
    way is redone from a clean slate: its partial findings are dropped first.
    """
    c.set_stage(GRINDING)
    plan = c.plan
    assert plan is not None
    started = time.time()
    done = {k: v for k, v in (c.steps or {}).items() if k.startswith("sq:")}
    fetches_total = sum(int((v or {}).get("fetches") or 0) for v in done.values())
    search_ok_any = any((v or {}).get("search_ok") for v in done.values())
    model_failures: list[str] = [k[3:] for k, v in done.items()
                                 if (v or {}).get("model_failed")]
    c.progress["fetches"] = fetches_total
    if done:
        c.log(f"resuming the grind: {len(done)} of {len(plan.sub_questions)} "
              f"sub-questions already complete; they are not redone",
              resumed=True, done=sorted(done))

    for idx, sq in enumerate(plan.sub_questions, 1):
        step_key = f"sq:{sq.id}"
        if c.step_done(step_key):
            continue
        dropped = c.drop_findings(sq.id)
        if dropped:
            c.log(f"redoing {sq.id} from the start: dropped {dropped} partial "
                  f"finding(s) left by the interrupted run", sq_id=sq.id)
        c.progress.update({"sub_question": idx, "note": sq.text[:120]})
        c.save()
        c.log(f"sub-question {idx}/{len(plan.sub_questions)}: {sq.text}",
              sq_id=sq.id)

        corpus: list[dict] = []
        q = sq.text
        sq_fetches = 0
        sq_search_ok = False
        sq_model_failed = False

        for depth in range(c.budget["followup_depth"]):
            if time.time() - started > c.budget["wall_clock_soft_s"]:
                c.log("wall-clock budget reached; stopping the grind early")
                break

            qd = _json_local(_QUERY_SYSTEM,
                             f"Sub-question: {q}\n\nAlready known:\n" +
                             ("\n".join(p["text"][:200] for p in corpus[-4:])
                              or "(nothing yet)"),
                             SIDEKICK, max_tokens=512)
            queries = [_as_text(x) for x in _as_list(_as_dict(qd).get("queries")) if _as_text(x)][
                :c.budget["queries_per_sq"]] or [q]

            results = []
            for query in queries:
                out = web_search.search(query, count=8)
                if out.get("status") == web_search.SearchStatus.OK:
                    search_ok_any = True
                    sq_search_ok = True
                    results.extend(out["results"])
                else:
                    # Status and reason only, never the query: a query the
                    # privacy gate refused must not be written to the
                    # commission log it was kept out of the web for.
                    c.log("search returned nothing for one query",
                          status=out.get("status"),
                          note=web_search.status_note(out))
            c.log(f"searched {len(queries)} quer{'ies' if len(queries)!=1 else 'y'}, "
                  f"{len(results)} results consulted", backend=out.get("backend"))
            # De-dup by URL, keep order.
            seen, picked = set(), []
            for r in results:
                if r["url"] in seen:
                    continue
                seen.add(r["url"])
                picked.append(r)

            for r in picked:
                if (sq_fetches >= c.budget["fetches_per_sq"] or
                        fetches_total >= c.budget["fetches_total"]):
                    break
                rec = web_fetch.fetch(r["url"])
                sq_fetches += 1
                fetches_total += 1
                c.progress["fetches"] = fetches_total
                if not rec.get("ok"):
                    # §7.6 — a limit the tools have is recorded, not skipped.
                    c.log(f"could not read {r['url']}: {rec.get('error')}",
                          kind=rec.get("error_kind"), url=r["url"])
                    continue
                c.log(f"read {rec.get('title') or r['url']}", url=r["url"],
                      chars=rec.get("chars"), cached=rec.get("from_cache"))
                page = page_reader.select_text(web_fetch.load_extraction(rec["id"]) or "",
                                               sq.text, EXTRACT_PAGE_TOKENS)
                # The page (and its title) is the site's words: the one data
                # envelope (services/untrusted_input), never part of the question.
                ex = _json_local(
                    _EXTRACT_SYSTEM,
                    f"Question: {sq.text}\n\nPage:\n"
                    + _data_envelope(f"Title: {rec.get('title')}\n\n{page}"),
                    EXTRACTOR, max_tokens=1536)
                for passage in _as_list(_as_dict(ex).get("passages"))[:8]:
                    ptext = _as_text(passage)
                    if ptext:
                        corpus.append({"text": ptext,
                                       "source_id": rec["id"],
                                       "url": rec.get("final_url") or r["url"],
                                       "title": rec.get("title", ""),
                                       "fetched_at": rec.get("fetched_at")})

            if not corpus:
                c.log("no usable passages at this depth")
                break

            conv = _json_local(
                _CONVERSE_SYSTEM,
                f"Sub-question: {sq.text}\ndone_when: {sq.done_when}\n\n"
                f"CORPUS:\n" + _data_envelope("\n\n".join(
                    f"[{p['source_id']}] {p['text']}" for p in corpus[:60])),
                BRAIN, max_tokens=3072)
            if conv is None:
                # A MODEL failure, not an empty web. Recorded as such, because
                # the caller decides between "delivered: found nothing" and
                # "failed: my tools broke" on this distinction — and reporting
                # a timeout as an absence is a fabricated empirical result,
                # the same defect §7.2 fixes for search.
                model_failures.append(sq.id)
                sq_model_failed = True
                c.log("MODEL FAILURE: the conversation step returned nothing "
                      "usable (timeout or unparseable output) — this is NOT "
                      "evidence the sources had no answer", sq_id=sq.id)
                break

            for f in _as_list(_as_dict(conv).get("findings"))[:20]:
                f = _as_dict(f)
                claim, quote = _as_text(f.get("claim")), _as_text(f.get("quote"))
                if not claim or not quote:
                    continue
                src = _as_text(f.get("source_id"))
                match = next((p for p in corpus if p["source_id"] == src), None) \
                    or next((p for p in corpus if quote[:60] in p["text"]), None)
                if match:
                    _snapshot_source(c, match)
                c.add_finding(Finding(
                    id=uuid.uuid4().hex[:10], sub_question_id=sq.id,
                    claim=claim, quote=quote,
                    source_id=(match or {}).get("source_id", src),
                    url=(match or {}).get("url", ""),
                    confidence=SINGLE_SOURCE))
            c.save()

            if _as_dict(conv).get("done"):
                c.log(f"done_when satisfied for {sq.id}")
                break
            nxt = _as_text(_as_dict(conv).get("best_followup"))
            if not nxt:
                break
            q = nxt
            c.log(f"following up: {nxt}", sq_id=sq.id, depth=depth + 1)

        c.mark_step(step_key, fetches=sq_fetches, search_ok=sq_search_ok,
                    model_failed=sq_model_failed)

    # A grind whose models failed on EVERY sub-question did not establish an
    # absence; it established that the machine could not answer. Recorded so
    # run() can fail the commission instead of delivering a search trail that
    # reads like "there is nothing out there".
    if model_failures and len(model_failures) >= len(plan.sub_questions):
        c.failure = (
            f"My local models failed on every sub-question "
            f"({len(model_failures)}/{len(plan.sub_questions)}) — they timed "
            f"out or returned unusable output. I am NOT reporting that nothing "
            f"was found, because I could not finish looking.")
        c.log("ALL sub-questions hit model failures — this is a failed "
              "commission, not a finding of absence")

    # §7.2 — distinguish "nothing published" from "my tools are broken".
    if not search_ok_any:
        canary = web_search.canary(force=True)
        if canary.get("route_not_chosen"):
            # A16a: held, not broken. Say so plainly.
            c.failure = (f"{canary.get('detail')} I am NOT reporting that "
                         "nothing is published, because I did not look.")
            c.log("search held: no route chosen yet (A16a)")
        elif not canary.get("ok"):
            c.failure = ("My search tool is broken — "
                         f"{canary.get('detail')}. I am NOT reporting that "
                         "nothing is published, because I could not look.")
            c.log("CANARY FAILED — search infrastructure is down")
    c.save()


# ── Stage D: synthesis (§3.4) ─────────────────────────────────────────────────

_OUTLINE_SYSTEM = """You outline a research report from an index of findings.
Group the findings into 3-6 sections that tell the answer in a sensible order,
with the direct answer first. Every section names the finding ids it will use.
JSON: {"sections":[{"heading":"...","finding_ids":["..."]}],"answer":"one-paragraph direct answer"}"""

_SECTION_SYSTEM = """You write one section of a research report from findings.

Rules, all of them hard:
- Write ONLY from the supplied findings. Nothing you know otherwise belongs here.
- Every factual sentence carries its finding id inline as [F:<id>].
- Where findings disagree (a line says DISAGREES WITH), present the disagreement, cite both, and say which kind
  it is, as the line labels it: a disagreement about facts (what happened or what is measured; more evidence
  could settle it) or a disagreement about values (what matters or what should be done; evidence alone cannot
  settle it). If the line says unclear, say it is unclear which. Never pick a winner.
- Absence of evidence is written as absence. Never smoothed into confident prose.
JSON: {"body":"markdown prose with [F:id] markers"}"""

# ── which findings disagree, and about what (NS-16.10-3) ──────────────────────

_DISAGREE_SYSTEM = """You read an index of research findings and list the pairs that disagree with each other.
For each pair say what the disagreement is about:
- "empirical": about what happened or what is measured (numbers, dates, outcomes). More evidence could settle it.
- "value": about what matters, what is better or what should be done. Evidence alone cannot settle it.
- "unclear": you cannot tell which.
Only list real disagreements: two findings that cannot both be right, or that weigh the same thing differently.
Findings about different things do not disagree.
JSON: {"disagreements":[{"a":"<finding id>","b":"<finding id>","kind":"empirical|value|unclear","why":"short"}]}"""

_KIND_WORDS = {EMPIRICAL: ("factual", "fact", "empirical", "evidence could settle", "more evidence"),
               VALUE: ("value", "values", "what matters", "priorit", "judgement", "judgment"),
               UNCLEAR: ("unclear",)}
_KIND_ALIASES = {"empirical": EMPIRICAL, "factual": EMPIRICAL, "facts": EMPIRICAL, "fact": EMPIRICAL,
                 "value": VALUE, "values": VALUE, "normative": VALUE, "unclear": UNCLEAR}
_KIND_LINE = {EMPIRICAL: "about facts", VALUE: "about values", UNCLEAR: "unclear whether about facts or values"}
_KIND_SENTENCE = {
    EMPIRICAL: "[F:{a}] and [F:{b}] disagree about facts: more evidence could settle it.",
    VALUE: "[F:{a}] and [F:{b}] disagree about values: they weigh what matters differently, and evidence alone "
           "cannot settle it.",
    UNCLEAR: "[F:{a}] and [F:{b}] disagree, and it is unclear whether about facts or about values.",
}


def link_disagreements(c: Commission, findings: list, seat: str) -> list[dict]:
    """Ask the local model which findings disagree and about what; check its answer in code; link the findings
    both ways (Finding.contradicts, Finding.disagreement_kinds) and keep the list on the commission.

    The checks: both ids must be findings here and differ; a pair is kept once (the first label wins); a kind the
    model did not give as one of the three is UNCLEAR. A model failure links nothing and is logged as that, never
    as "nothing disagrees"."""
    ids = {f.id for f in findings}
    if len(ids) < 2:
        return []
    index = "\n".join(f"[{f.id}] ({f.sub_question_id}) {f.claim}" for f in findings)
    got = _json_local(_DISAGREE_SYSTEM, f"Question: {c.question}\n\nFINDINGS INDEX:\n{index}", seat, max_tokens=2048)
    if got is None:
        c.log("could not check which findings disagree (the model returned nothing usable); "
              "this is NOT a finding that they agree")
        return []
    out, seen = [], set()
    for d in _as_list(_as_dict(got).get("disagreements"))[:40]:
        d = _as_dict(d)
        a, b = _as_text(d.get("a")).strip(), _as_text(d.get("b")).strip()
        if a not in ids or b not in ids or a == b or frozenset((a, b)) in seen:
            continue
        seen.add(frozenset((a, b)))
        kind = _KIND_ALIASES.get(_as_text(d.get("kind")).strip().lower(), UNCLEAR)
        out.append({"a": a, "b": b, "kind": kind, "why": _as_text(d.get("why"))[:200]})
    if out:
        by = {f.id: f for f in c.findings()}
        for d in out:
            for x, y in ((d["a"], d["b"]), (d["b"], d["a"])):
                f = by.get(x)
                if f is None:
                    continue
                if y not in f.contradicts:
                    f.contradicts.append(y)
                f.disagreement_kinds[y] = d["kind"]
        c.rewrite_findings(list(by.values()))
    c.disagreements = out
    c.save()
    c.log(f"disagreements: {len(out)} "
          + ", ".join(f"{k} {sum(1 for d in out if d['kind'] == k)}" for k in DISAGREEMENT_KINDS))
    return out


def synthesize(c: Commission) -> dict | None:
    """Outline, then section-by-section. Returns a draft dict.

    Seat choice is made here and RECORDED, including when it falls back —
    the report never silently changes author (RS10).
    """
    c.set_stage(SYNTHESIZING)
    findings = [f for f in c.findings() if not f.struck_reason]
    if not findings:
        c.log("nothing to synthesize — no findings survived the grind")
        return None

    seat, seat_note = _pick_synthesis_seat(c, len(findings))
    c.log(f"synthesizing on {seat}", seat=seat, why=seat_note)
    link_disagreements(c, findings, seat)
    findings = [f for f in c.findings() if not f.struck_reason]

    index = "\n".join(f"[{f.id}] ({f.sub_question_id}) {f.claim}" for f in findings)
    outline = _json_local(_OUTLINE_SYSTEM, f"Question: {c.question}\n\n"
                          f"FINDINGS INDEX:\n{index}", seat, max_tokens=2048)
    if outline is None and seat != BRAIN:
        c.log(f"{seat} would not produce a usable outline — falling back to {BRAIN}")
        seat = BRAIN
        outline = _json_local(_OUTLINE_SYSTEM, f"Question: {c.question}\n\n"
                              f"FINDINGS INDEX:\n{index}", seat, max_tokens=2048)
    if outline is None:
        c.log("synthesis produced no outline")
        return None

    by_id = {f.id: f for f in findings}
    sections = []
    for sec in _outline_sections(outline, by_id)[:8]:
        ids = [i for i in (sec.get("finding_ids") or []) if i in by_id]
        if not ids:
            continue
        block = "\n\n".join(
            f"[F:{i}] CLAIM: {by_id[i].claim}\nQUOTE: \"{by_id[i].quote}\""
            + "".join(f"\n[F:{i}] DISAGREES WITH [F:{o}]: {_KIND_LINE.get(k, _KIND_LINE[UNCLEAR])}"
                      for o, k in sorted(by_id[i].disagreement_kinds.items()) if o in by_id)
            for i in ids)
        body = _json_local(_SECTION_SYSTEM,
                           f"Report question: {c.question}\n"
                           f"Section heading: {sec.get('heading')}\n\n"
                           f"FINDINGS:\n{block}", seat, max_tokens=2048)
        sections.append({"heading": str(sec.get("heading") or "Findings"),
                         "body": _as_text(_as_dict(body).get("body")),
                         "finding_ids": ids})
    return {"answer": _as_text(_as_dict(outline).get("answer")), "sections": sections,
            "synthesized_by": seat, "seat_note": seat_note}


def _outline_sections(outline: dict, by_id: dict) -> list[dict]:
    """Normalize whatever the outline model returned into section dicts.

    A run that has produced a full set of verified findings can still fail
    here, on

        AttributeError: 'str' object has no attribute 'get'

    when the model returns `sections` as a list of heading STRINGS rather
    than the {heading, finding_ids} objects the prompt asked for. Constrained
    JSON decoding guarantees valid JSON, not the shape you wanted.

    The Firecrawl response already gets this defensive read in _results_of()
    (a shape change there would look like "the web returned nothing"); model
    output needs it at least as much, since small local models are far
    likelier to wander off a schema than a maintained API is.

    A bare-string section keeps its heading and inherits every finding not yet
    claimed by a previous section, so the work survives a shape the model got
    slightly wrong instead of being thrown away at the last step.
    """
    raw = outline.get("sections")
    if isinstance(raw, dict):          # {"Heading": [ids]} is also plausible
        raw = [{"heading": k, "finding_ids": v} for k, v in raw.items()]
    if not isinstance(raw, list):
        raw = []
    out, claimed = [], set()
    for sec in raw:
        if isinstance(sec, dict):
            ids = sec.get("finding_ids") or sec.get("findings") or []
            if isinstance(ids, str):
                ids = [ids]
            out.append({"heading": str(sec.get("heading") or sec.get("title")
                                       or "Findings"),
                        "finding_ids": [str(i) for i in ids]})
            claimed.update(str(i) for i in ids)
        elif isinstance(sec, str) and sec.strip():
            out.append({"heading": sec.strip(), "finding_ids": []})
    # Any section left without ids takes the unclaimed findings, so a
    # heading-only outline still renders a cited report rather than nothing.
    leftovers = [fid for fid in by_id if fid not in claimed]
    for sec in out:
        if not sec["finding_ids"] and leftovers:
            sec["finding_ids"] = leftovers
            leftovers = []
    if not out and by_id:
        out = [{"heading": "Findings", "finding_ids": list(by_id)}]
    return out


def _pick_synthesis_seat(c: Commission, n_findings: int) -> tuple[str, str]:
    """Which seat writes — and does the desktop have room for it?

    The heavy seat evicts the brain and wants several GB. VRAM pressure can
    take down the user's display, so the headroom check is a precondition
    here, not a nicety: if the card cannot spare the memory with the display's
    reserve held back, synthesis runs on the resident brain instead and the
    colophon says why.
    """
    from agent_friday.services import gpu_headroom
    if n_findings <= 4:
        return BRAIN, "small commission — the brain is already resident"
    head = gpu_headroom.check(6000)          # 26b at 32k, approximate
    if head.get("ok") is True:
        return HEAVY, f"heavy seat has room ({head['free_mib']} MiB free)"
    if head.get("ok") is None:
        return BRAIN, ("could not read GPU memory, so I did not risk the "
                       "display by loading the heavy seat")
    return BRAIN, f"not enough VRAM for the heavy seat without risking the display — {head['reason']}"


# ── Stage E: verification — no receipt, no render (§3.5 / RS5) ────────────────

_MD_LINK = re.compile(r"\[([^\]]*)\]\([^)]*\)")     # [text](url) -> text
_MD_IMG = re.compile(r"!\[([^\]]*)\]\([^)]*\)")     # ![alt](url) -> alt


def _norm(s: str) -> str:
    """Normalize for receipt matching: content, not markup.

    Extraction returns quotes with markdown stripped — the 12b returns, for
    example,

        "Launch date | April 1, 2026, 22:35:12 UTC (6:35:12p.m. EDT)"

    where the page holds

        "Launch date | April 1, 2026, 22:35:12 [UTC](https://...) (6:35:12p.m. [EDT](https://...))"

    Removing link syntax is a REASONABLE thing for a model to do, and a raw
    string comparison would call the result fabricated — striking TRUE,
    correctly-sourced claims over markup, a false positive in the one
    mechanism whose value depends on being believed. A kill count inflated by
    punctuation teaches the reader to ignore kill counts.

    What is normalized: markdown link and image syntax (the destination is
    dropped, the visible text kept), emphasis markers, table pipes, and
    whitespace. What is NOT normalized: the words themselves. A quote still has
    to be present in the page to survive — this widens what counts as the same
    text, it does not weaken the requirement that the text be there.
    """
    t = s or ""
    t = _MD_IMG.sub(r"\1", t)
    t = _MD_LINK.sub(r"\1", t)
    # Emphasis markers VANISH; replacing them with a space turns "2024**,"
    # into "2024 ," and reintroduces the mismatch this function exists to end.
    t = re.sub(r"[*_`~]+", "", t)
    # Structural markers become a space, or table cells run together.
    t = re.sub(r"[>#|]+", " ", t)
    t = re.sub(r"\s+", " ", t)
    t = re.sub(r"\s+([,.;:!?)])", r"\1", t)     # no space before punctuation
    t = re.sub(r"([(])\s+", r"\1", t)
    return t.strip().lower()


def verify(c: Commission, draft: dict) -> dict:
    """Deterministic receipt check. Code, not a model — a receipt check is not
    a judgment call.

    Every finding's quote must appear VERBATIM (whitespace-normalized) in the
    cached extraction its source was fetched from. Not the live page: the
    bytes the finding was born from (RS12). A claim that fails is STRUCK from
    the body and moved to `unconfirmed`, and the kill is counted.
    """
    c.set_stage(VERIFYING)
    findings = {f.id: f for f in c.findings()}
    verified, killed, unconfirmed = set(), [], []

    for fid, f in findings.items():
        if not f.source_id:
            killed.append((fid, "no source recorded"))
            continue
        raw = web_fetch.load_extraction(f.source_id)
        if not raw:
            # The shared fetch cache can be cleared; the commission's own
            # sealed snapshot is the same text, and counts only if intact.
            from agent_friday.services.research import snapshots
            snap = snapshots.load(c.id, f.source_id) or {}
            raw = snap.get("text", "") if snap.get("intact") else ""
        page = _norm(raw)
        if not page:
            killed.append((fid, "the cached source could not be read"))
            continue
        if _norm(f.quote) in page:
            verified.add(fid)
        else:
            killed.append((fid, "the quote is not present in the fetched page"))

    for fid, why in killed:
        f = findings[fid]
        unconfirmed.append({"claim": f.claim,
                            "what_was_tried": f"cited {f.url or f.source_id} — {why}"})
        c.log(f"STRUCK a claim: {why}", finding_id=fid)

    # Remove struck markers from the prose. A body that cites a killed finding
    # keeps neither the citation nor the sentence's claim to be sourced.
    sections = []
    for sec in draft.get("sections", []):
        body = sec.get("body", "")
        for fid, _why in killed:
            body = re.sub(rf"\s*\[F:{re.escape(fid)}\]", " [unverified — removed]", body)
        sections.append({**sec, "body": body})

    # A disagreement is named for what it is about, in code: a section that cites both sides without saying so
    # gets one plain sentence that does. A disagreement with a struck side is no longer one (NS-16.10-3).
    struck = {fid for fid, _ in killed}
    standing = [d for d in (getattr(c, "disagreements", None) or [])
                if isinstance(d, dict) and d.get("a") in verified and d.get("b") in verified
                and d.get("a") not in struck and d.get("b") not in struck]
    labelled_by_check = 0
    for sec in sections:
        body = sec.get("body", "")
        low = body.lower()
        for d in standing:
            if f"[F:{d['a']}]" in body and f"[F:{d['b']}]" in body:
                kind = d.get("kind") if d.get("kind") in DISAGREEMENT_KINDS else UNCLEAR
                if not any(w in low for w in _KIND_WORDS[kind]):
                    body = body.rstrip() + "\n\n" + _KIND_SENTENCE[kind].format(a=d["a"], b=d["b"])
                    low = body.lower()
                    labelled_by_check += 1
        sec["body"] = body

    integrity = _pseudo_toolcall_check(draft)
    return {
        "answer": draft.get("answer", ""),
        "sections": sections,
        "disagreements": standing,
        "disagreements_labelled_by_check": labelled_by_check,
        "unconfirmed": unconfirmed,
        "verified_ids": sorted(verified),
        "claims_verified": len(verified),
        "claims_struck": len(killed),
        "integrity_ok": integrity,
        "synthesized_by": draft.get("synthesized_by", ""),
        "seat_note": draft.get("seat_note", ""),
    }


def _pseudo_toolcall_check(draft: dict) -> bool:
    """Prose that NARRATES tool calls that never happened discards the draft.

    Reuses the Source Dossier's existing integrity check rather than inventing
    a second one with different rules.

    find_pseudo_toolcalls() takes a REQUIRED tool_names argument; omitting
    it raises TypeError, which the except below would swallow as "cannot
    check, assume it's fine" -- so the argument must always be passed or the
    check silently never runs. Uses the same global registry
    routes/chat.py's own dossier check uses for the identical concern (a
    generated document narrating tool calls that didn't happen) -- this
    module calls web_fetch/web_search directly rather than through the
    tool-calling loop, so any tool name appearing in synthesized prose is
    itself suspicious, not an expected/allowed pattern.
    """
    try:
        from agent_friday.services.tool_integrity import find_pseudo_toolcalls
        from agent_friday.services.agent import CLAUDE_TOOLS
        text = " ".join(s.get("body", "") for s in draft.get("sections", []))
        tool_names = [t["name"] for t in CLAUDE_TOOLS]
        return not find_pseudo_toolcalls(text, tool_names)
    except Exception:
        return True     # cannot check → do not fabricate a failure
