"""Tier B — GraphRAG semantic indexing (spec §6.2, §5.4).

Chunks the corpus (wiki bodies, conversation turns, cognitive-memory facts,
SOUL.md), extracts entities + relationships with the Microsoft-GraphRAG
prompt pipeline (vendored verbatim from graphrag-workbench under prompts/),
merges duplicate entities, detects communities (reusing Tier A's detector),
writes LLM community reports, and embeds entity text locally.

Routing rules (superseding the original spec §5.4 tier-based sovereignty
rule, which pinned TIER_2/3 chunks local no matter what the user chose for
this — a per-tier override of a per-user choice; the maintainer's ruling is
that the system does what the person picked rather than deciding for them):
  * The indexer NEVER opens a socket. Every LLM call goes through
    model_router._generate_text, which seals cloud payloads via
    egress_gate.seal_outbound (or, when the user has separately chosen
    model_routing.unrestricted_cloud, passes them through with a ledger
    row and no other change — the same rule as everywhere else in the app).
  * indexing_mode is a strict PER-USER CHOICE, not a per-chunk decision:
    "local" (the default) always uses an installed local model — nothing
    for this pass ever reaches the network, at any sensitivity. "cloud"
    always routes through the egress-gated cloud default — what content
    actually reaches the wire is the gate's decision, uniformly, the same
    way it decides for every other cloud call in the app.
  * classify-before-extract still holds: each chunk's sensitivity is
    resolved before any LLM call, and travels with it as an INPUT to the
    egress gate's own decision — it no longer overrides the user's mode
    choice here.
  * egress_gate.gate_operational() == False disables cloud indexing
    outright; a missing/uninstalled local model disables local indexing
    outright — both checked ONCE at the top of reindex_tier_b, not
    discovered one failed chunk at a time.
  * Derived records inherit their source's sensitivity, so the store
    encrypts anything derived from TIER_2/3 sources at rest, regardless of
    which mode produced them.
"""

from __future__ import annotations

import hashlib
import json
import re
import time
from pathlib import Path
from typing import Any, Callable, Iterable, Optional

from agent_friday.core import WIKI_DIR, SOUL_FILE, _load_settings

from . import kg_settings
from . import graph_analysis
from .store import (KnowledgeGraphStore, KnowledgeGraphManifest, canonical)
from .wiki_graph import list_wiki_pages, _read, _page_sensitivity, _page_key
from agent_friday.services.visible_jobs import visible_job

PROMPT_DIR = Path(__file__).parent / "prompts"

TUPLE_DELIM = "<|>"
RECORD_DELIM = "##"
COMPLETION_DELIM = "<|COMPLETE|>"
ENTITY_TYPES = "person,organization,project,tool,concept,event,place"

CHUNK_SIZE = 1200
CHUNK_OVERLAP = 100
MAX_REPORT_COMMUNITIES = 24        # cap LLM cost per index pass
# Extraction had no equivalent cap: one LLM call per stale chunk, no ceiling.
# When the routed cheap/free provider goes unhealthy, model_router's own
# cross-provider circuit breaker (correct for chat: never leave the user
# without an answer) reroutes every remaining chunk straight to the paid
# frontier default -- without a ceiling a single unattended Tier B pass can
# run for hours at frontier prices, because nothing here would ever stop
# asking. A corpus bigger than this cap is retried on the next delta pass
# instead of billed to the end in one pass.
MAX_CLOUD_EXTRACT_CALLS = 200       # cap real-money LLM calls per index pass


def _prompt(name: str) -> str:
    return (PROMPT_DIR / f"{name}.txt").read_text(encoding="utf-8")


def _register_trusted_prompts() -> None:
    """Register the prompt templates (Friday-authored constants) with the
    egress gate so scaffolding paragraphs don't trip the classifier. User
    data is interpolated at call time and is still gated span-wise."""
    try:
        from agent_friday.services.egress_gate import register_trusted_text
        for f in PROMPT_DIR.glob("*.txt"):
            register_trusted_text(f.read_text(encoding="utf-8"))
    except Exception:
        pass


_register_trusted_prompts()


# ═══════════════════════════════════════════════════════════════
#  Corpus assembly
# ═══════════════════════════════════════════════════════════════

def _chunk_text(text: str, size: int = CHUNK_SIZE,
                overlap: int = CHUNK_OVERLAP) -> list[str]:
    if len(text) <= size:
        return [text] if text.strip() else []
    out, start = [], 0
    while start < len(text):
        out.append(text[start:start + size])
        start += size - overlap
    return out


def gather_chunks(sources: Optional[dict] = None) -> list[dict]:
    """Corpus → chunk dicts: {id, text, sensitivity, provenance, source_path}.

    Sensitivity resolution happens HERE — before any LLM ever sees the text.
    """
    settings = kg_settings()
    src_cfg = sources or settings["index_sources"]
    chunks: list[dict] = []

    if src_cfg.get("wiki", True):
        for page in list_wiki_pages():
            rel = str(page.relative_to(WIKI_DIR)).replace("\\", "/")
            text = _read(page)
            if not text or text.startswith("[vault-encrypted file"):
                continue
            sens = _page_sensitivity(rel)
            for i, part in enumerate(_chunk_text(text)):
                chunks.append({
                    "id": f"wiki:{_page_key(rel)}#{i}",
                    "text": part,
                    "sensitivity": sens,
                    "source_path": str(page),
                    "provenance": {"wiki_pages": [rel], "sensitivity": sens},
                })

    if src_cfg.get("soul", True) and SOUL_FILE.exists():
        try:
            soul = SOUL_FILE.read_text(encoding="utf-8", errors="replace")
        except OSError:
            soul = ""
        for i, part in enumerate(_chunk_text(soul)):
            chunks.append({
                "id": f"soul:#{i}", "text": part, "sensitivity": 1,
                "source_path": str(SOUL_FILE),
                "provenance": {"wiki_pages": ["SOUL.md"], "sensitivity": 1},
            })

    if src_cfg.get("cognitive", True):
        for c in _cognitive_chunks():
            chunks.append(c)

    if src_cfg.get("conversations", True):
        for c in _conversation_chunks():
            chunks.append(c)

    if src_cfg.get("library", True):
        for c in _library_chunks():
            chunks.append(c)

    if src_cfg.get("media", True):
        for c in _media_chunks():
            chunks.append(c)

    return chunks


#: What a picture or a piece Friday made can never be evidence of (NS-42.6-3): a person or an event. A source keyed
#: by MEDIA_KEY gives the graph neither, nor a link to one.
NOT_EVIDENCE_TYPES = frozenset({"person", "event"})
MEDIA_KEY = "media"
#: The Library cards a graph source may come from: Friday's own creations and production runs.
_MEDIA_SOURCE_KINDS = frozenset({"creation", "pipeline_run", "pipeline_step", "daily_file", "comfy", "timeline"})


def _classify_made(text: str) -> int:
    """Sensitivity of something Friday made: TIER_1 unless what it says is sensitive (TIER_2). When it cannot be
    checked it is TIER_2: unknown is private (NS-42.6-2)."""
    try:
        from agent_friday.services.sensitivity_classifier import classify
        return 2 if int(classify(text, default=1)) >= 2 else 1
    except Exception:
        return 2


def _media_tier(card: dict, text: str) -> int:
    """A Friday-made or derived work takes the most private tier of anything it was made from (Dispatch 2026-12-02
    21:55). Only a piece made from words alone (its prompt) whose words are not sensitive is TIER_1. Made from other
    material (a seed image, another file, a day's activity, a pipeline's inputs), or with no record of what it was made
    from, it is local-only (TIER_2), whatever its own text says."""
    srcs = [str(s) for s in (card.get("sources") or []) if s]
    prompts = [s for s in srcs if s.startswith("prompt: ")]
    if card.get("source_kind") != "creation" or not prompts or len(prompts) != len(srcs):
        return 2
    return _classify_made(text)


def _media_chunks() -> Iterable[dict]:
    """What Friday made, as graph sources keyed media:<card id> (NS-42.6-2/-3; Stephen 2026-12-02 20:00).

    Only Library cards made by Friday (media_index.made_by_friday) of the kinds she makes; the owner's own items
    are not read here (personal photos come with local indexing, UML M3). The text opens "Made by Friday", then the
    title, what it was made from (the prompt) and, for text, its words. Its tier is _media_tier's: the most private of
    what it was made from, local-only when that is unknown. Never raises: a failure reads nothing."""
    try:
        from agent_friday.services import media_index as mi
        cards = mi.query(view="all", limit=100000).get("cards") or []
    except Exception as e:
        print(f"  [KG] media source failed, nothing Friday made this pass: {type(e).__name__}")
        return
    for c in cards:
        try:
            if c.get("source_kind") not in _MEDIA_SOURCE_KINDS or not mi.made_by_friday(c.get("maker") or ""):
                continue
            cid = str(c.get("id") or "")
            if not cid:
                continue
            parts = ["Made by Friday (%s): %s" % (c.get("kind") or "work", c.get("title") or "")]
            parts += [str(s) for s in (c.get("sources") or []) if s]
            body = c.get("_text") or c.get("text") or ""
            if isinstance(body, str) and body.strip():
                parts.append(body[:6000])
            text = "\n".join(parts)
            sens = _media_tier(c, text)
            for i, part in enumerate(_chunk_text(text)):
                yield {"id": f"media:{cid}#{i}", "text": part, "sensitivity": sens,
                       "source_path": str(c.get("path") or ("media:" + cid)),
                       "provenance": {MEDIA_KEY: [cid], "sensitivity": sens}}
        except Exception:
            continue


def library_learning_on() -> bool:
    """The owner's choice (settings.library_kg_learn == "on"). Unset or off: the
    graph reads nothing from the Library."""
    try:
        return str((_load_settings() or {}).get("library_kg_learn") or "") == "on"
    except Exception:
        return False


def _library_chunks() -> Iterable[dict]:
    """Passages of the owner's open-shelf Library documents, when the owner chose
    to let the graph learn from them. Always private (TIER_2), so extraction runs
    on this PC and the records are encrypted at rest; a document that also
    carries its own cloud permission is the only one treated as public. A vault-
    shelf document is never offered: the graph's search index is not encrypted."""
    if not library_learning_on():
        return
    try:
        from agent_friday.services import file_grants as fg
        from agent_friday.services.library import tree
        from agent_friday.services.library.store import OWNER, store_for
        st = store_for(OWNER)
        from agent_friday.services import meeting_archive
        vis = tree.TreeBuilder(st, OWNER).visible_docs()
        def is_meeting(doc) -> bool:
            try:
                return bool(meeting_archive.is_archive_doc(doc) or doc["scope"] == meeting_archive.SCOPE)
            except Exception:
                return True                    # an unreadable row is not read
        # the archive's yes is to search; the graph learns from a meeting only through reviewed proposals,
        # and whatever an earlier pass took from one goes
        meeting_ids = [d["id"] for d in vis.values() if is_meeting(d)]
        if meeting_ids:
            purge_library_documents(meeting_ids)
        for doc in vis.values():
            if doc["shelf"] != "open" or is_meeting(doc):
                continue
            cloud_ok = bool((_load_settings() or {}).get("library_cloud_answers", False))
            try:
                granted = cloud_ok and fg.check_grant(Path(doc["path"])).state == "active"
            except fg.RawCheckError:
                granted = False            # a check that breaks keeps this document on this PC
            sens = 1 if granted else 2
            for p in st.q("SELECT id, text FROM passages WHERE doc_id=? ORDER BY id", (doc["id"],)):
                yield {"id": f"lib:{doc['id']}#{p['id']}", "text": p["text"], "sensitivity": sens,
                       "source_path": doc["path"],
                       "provenance": {"docs": [str(doc["id"])], "sensitivity": sens}}
    except Exception as e:
        print(f"  [KG] library source failed, no Library facts this pass: {type(e).__name__}")


def purge_library_documents(doc_ids) -> dict:
    """Take Library documents out of the graph at once. Entities and relationships
    known only from them go. An entity or relationship that is also known from elsewhere
    keeps its place but loses its description (that text may carry the document's words
    and cannot be separated out), and every community report that mentions a touched
    entity, or either end of a touched relationship, is dropped; their search-index
    entries go too. The next full index pass re-derives what the remaining sources support."""
    keys = {str(int(d)) for d in doc_ids}
    store = KnowledgeGraphStore()
    manifest = KnowledgeGraphManifest()
    gone: list[str] = []
    touched: set[str] = set()
    out = {"entities": 0, "relationships": 0, "described_again": 0, "reports": 0}

    def _strip(records, kind):
        keep = []
        for r in records:
            prov = r.get("provenance") or {}
            docs = list(prov.get("docs") or [])
            hit = [d for d in docs if d in keys]
            if not hit:
                keep.append(r)
                continue
            docs = [d for d in docs if d not in keys]
            other = [k for k, v in prov.items() if k not in ("sensitivity", "docs") and v]
            if docs or other:
                prov["docs"] = docs
                r["description"] = ""
                r.pop("descriptions", None)
                out["described_again"] += 1
                if kind == "entities":
                    touched.add(r["id"])
                else:
                    touched.update(x for x in (r.get("source"), r.get("target")) if x)
                keep.append(r)
            else:
                out[kind] += 1
                if kind == "entities":
                    gone.append(r["id"])
                else:
                    touched.update(x for x in (r.get("source"), r.get("target")) if x)
        return keep

    ents = _strip(store.load("entities"), "entities")
    dead = set(gone)
    rels = [r for r in _strip(store.load("relationships"), "relationships")
            if r.get("source") not in dead and r.get("target") not in dead]
    comms = store.load("communities")
    hit_comms = {c.get("community") for c in comms if (set(c.get("entity_ids") or []) & (touched | dead))}
    reports = store.load("community_reports")
    kept_reports = [r for r in reports if r.get("community") not in hit_comms]
    out["reports"] = len(reports) - len(kept_reports)
    refused_before = store.refusals
    if any(out.values()) or dead:
        store.save("entities", ents)
        store.save("relationships", rels)
        store.save("community_reports", kept_reports)
    # The manifest moves only when every save landed: a refused save
    # (KnowledgeGraphStore.refusals) left the old records on disk, so the
    # documents must stay tracked for the next run to remove them.
    try:
        if store.refusals == refused_before:
            from agent_friday.services.library.store import OWNER, store_for
            st = store_for(OWNER)
            for d in keys:
                row = st.get_document(int(d))
                if row:
                    manifest.forget(row["path"])
            manifest.save()
    except Exception:
        pass
    ids = sorted(dead | touched)
    if ids:
        try:
            from pathlib import Path as _P
            from agent_friday import conversation_memory as _cmm
            with _cmm.SWAP_LOCK:                # a rebuild's switch is waited out; one running notes it
                cm = _cmm.get_conversation_memory()
                _cmm._journal(cm, "kg_delete", ids=list(ids))
                # An index that was never made has nothing to delete, and opening it just to say so
                # would load the embedding model.
                if _P(cm.persist_dir).exists() and cm._ensure():
                    cm._client.get_or_create_collection("knowledge-graph").delete(ids=ids)
        except Exception:
            pass
    try:
        # BD-16: a kept damaged graph file may hold the purged documents' words and cannot be
        # scrubbed record by record, so it goes too.
        from agent_friday.services import memory_store_repair as _msr
        _msr.drop_kept_copies(store.base, why="library purge", damaged_live=True)
    except Exception:
        pass
    return out


def purge_conversation_turns(turn_ids, store=None) -> dict:
    """Take corrected conversation turns out of the graph (north star
    §34.9-4; services/memory_derived), with the Library purge's rules: what
    only they supported goes; what other sources support loses its
    description; community reports that mention a touched entity go; their
    search entries go. Approved facts (fact_*) are the owner's and stay.
    Returns the counts and "refused" when a sealed file refused the save (the
    caller keeps the ids queued)."""
    keys = {str(t) for t in turn_ids if str(t).strip()}
    store = store if store is not None else KnowledgeGraphStore()
    gone: list[str] = []
    touched: set[str] = set()
    out = {"entities": 0, "relationships": 0, "described_again": 0, "reports": 0}

    def _strip(records, kind):
        keep = []
        for r in records:
            prov = r.get("provenance") or {}
            convs = [str(c) for c in (prov.get("conversations") or [])]
            if str(r.get("id", "")).startswith("fact_") or not (set(convs) & keys):
                keep.append(r)
                continue
            convs = [c for c in convs if c not in keys]
            other = [k for k, v in prov.items() if k not in ("sensitivity", "conversations") and isinstance(v, list) and v]
            if convs or other:
                prov["conversations"] = convs
                r["description"] = ""
                r.pop("descriptions", None)
                out["described_again"] += 1
                if kind == "entities":
                    touched.add(r["id"])
                else:
                    touched.update(x for x in (r.get("source"), r.get("target")) if x)
                keep.append(r)
            else:
                out[kind] += 1
                if kind == "entities":
                    gone.append(r["id"])
                else:
                    touched.update(x for x in (r.get("source"), r.get("target")) if x)
        return keep

    ents = _strip(store.load("entities"), "entities")
    dead = set(gone)
    rels = [r for r in _strip(store.load("relationships"), "relationships")
            if r.get("source") not in dead and r.get("target") not in dead]
    comms = store.load("communities")
    hit_comms = {c.get("community") for c in comms if (set(c.get("entity_ids") or []) & (touched | dead))}
    reports = store.load("community_reports")
    kept_reports = [r for r in reports if r.get("community") not in hit_comms]
    out["reports"] = len(reports) - len(kept_reports)
    refused_before = store.refusals
    if any(out.values()) or dead:
        store.save("entities", ents)
        store.save("relationships", rels)
        store.save("community_reports", kept_reports)
    out["refused"] = store.refusals != refused_before
    if not out["refused"]:
        try:
            manifest = KnowledgeGraphManifest(base_dir=store.base)
            changed = False
            for k in keys:
                if canonical(f"conversation:{k}") in manifest.sources:
                    manifest.forget(f"conversation:{k}")
                    changed = True
            if changed:
                manifest.save()
        except Exception:
            pass
    ids = sorted(dead | touched)
    if ids:
        try:
            from pathlib import Path as _P
            from agent_friday.conversation_memory import get_conversation_memory
            cm = get_conversation_memory()
            if _P(cm.persist_dir).exists() and cm._ensure():
                cm._client.get_or_create_collection("knowledge-graph").delete(ids=ids)
        except Exception:
            pass
    return out


def purge_library_document(doc_id: int) -> dict:
    return purge_library_documents([doc_id])


def purge_all_library() -> dict:
    """Everything the graph learned from the Library (the owner turned learning off)."""
    store = KnowledgeGraphStore()
    keys: set[str] = set()
    for name in ("entities", "relationships"):
        for r in store.load(name):
            keys.update((r.get("provenance") or {}).get("docs") or [])
    if keys:
        return purge_library_documents(keys)
    try:
        # A damaged graph file read as empty, so no keys were found: what it (or a kept copy)
        # holds may still carry Library words, so those go too (BD-16).
        from agent_friday.services import memory_store_repair as _msr
        _msr.drop_kept_copies(store.base, why="library purge", damaged_live=True)
    except Exception:
        pass
    return {"entities": 0, "relationships": 0, "described_again": 0, "reports": 0}


def _link_to_library(entities: dict[str, dict]) -> tuple[list[dict], list[dict]]:
    """A node per Library document an entity was found in, and a 'mentioned in'
    edge to it. Regenerated every pass, so a forgotten document leaves no node."""
    try:
        from agent_friday.services.library.store import OWNER, store_for
        st = store_for(OWNER)
    except Exception:
        return [], []
    docs: dict[str, dict] = {}
    rels: list[dict] = []
    for e in entities.values():
        for d in (e.get("provenance") or {}).get("docs", []):
            nid = f"lib_{d}"
            if nid not in docs:
                row = st.get_document(int(d)) if str(d).isdigit() else None
                if not row:
                    continue
                docs[nid] = {"id": nid, "title": row["title"], "type": "document", "description": "A document in your Library",
                             "degree": 0, "frequency": 1, "level": 0, "tier": "B", "community": "B_library",
                             "provenance": {"docs": [str(d)], "sensitivity": int((e.get("provenance") or {}).get("sensitivity", 2))}}
            if nid in docs:
                rels.append({"id": f"rel_{e['id'][4:]}_{nid}", "source": e["id"], "target": nid,
                             "description": "mentioned in", "weight": 0.3, "tier": "B",
                             "provenance": dict(e.get("provenance") or {})})
    return list(docs.values()), rels


def _classify_free_text(text: str) -> int:
    """Sensitivity for non-wiki text. Falls back to TIER_2 (private) when the
    classifier is unavailable — memories default to not-for-cloud."""
    try:
        from agent_friday.services.sensitivity_classifier import classify, Tier
        return int(classify(text, default=Tier.PRIVATE))
    except Exception:
        return 2


def _cognitive_chunks() -> Iterable[dict]:
    try:
        from agent_friday.cognitive_memory import CognitiveMemory
        mem = CognitiveMemory()
        mem_dir = Path(getattr(mem, "memory_dir"))
    except Exception as e:
        # Total failure here is indistinguishable from "no memories yet"
        # unless it is said out loud — see _conversation_chunks below, where
        # the same shape of swallow hid a broken source for good.
        print(f"  [KG] cognitive memory source failed, no cognitive facts "
              f"indexed: {e}")
        return []
    out = []
    if not mem_dir.exists():
        return []
    for f in sorted(mem_dir.glob("*.json")):
        try:
            data = json.loads(f.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if data.get("quarantined"):
            continue
        content = str(data.get("content") or "")
        if not content.strip():
            continue
        sens = _classify_free_text(content)
        out.append({
            "id": f"cog:{f.stem}", "text": content, "sensitivity": sens,
            "source_path": str(f),
            "provenance": {"cognitive_keys": [f.stem], "sensitivity": sens},
        })
    return out


def _quotes_library(text: str) -> bool:
    """A turn that drew on the Library (a footnote, or a forgotten-source mark)."""
    return "[lib:" in text or "[unverified-lib:" in text or "[forgotten source]" in text


def _refs_from_path(key) -> set:
    """The provenance references a source at `key` gave its nodes, from its
    path alone (manifests written before refs were recorded): a wiki page's
    path relative to the wiki, a cognitive memory file's stem."""
    out = set()
    try:
        p = Path(str(key))
        try:
            out.add(("wiki_pages", p.resolve().relative_to(Path(WIKI_DIR).resolve()).as_posix()))
        except Exception:
            pass
        if p.suffix.lower() == ".json":
            try:
                from agent_friday.paths import friday_home
                p.resolve().relative_to((Path(friday_home()) / "memory").resolve())
                out.add(("cognitive_keys", p.stem))       # a cognitive memory file
            except Exception:
                pass
    except Exception:
        pass
    return out


def _conversation_chunks(limit: int = 400) -> Iterable[dict]:
    """Chat turns from `ConversationMemory.recent()`.

    `recent()` returns dicts shaped {text, role, timestamp, date, session_id,
    topic_keywords} — no `turn_id` (it never surfaces Chroma's internal doc
    id). That is fine: the id below falls back to a hash of the content,
    which is stable across re-indexes and gives the same chunk id for the
    same turn every time, keeping "delta" mode's dedup working.

    Bug history: this used to call a `recent_turns(limit=...)` method that
    `ConversationMemory` has never had, and read a `content` field that
    `recent()` has never returned either. The bare `except Exception: return
    []` below turned that AttributeError into an empty list indistinguishable
    from "no conversations yet" — so the conversation source has never
    actually indexed a single turn. Fixed by calling the real method with its
    real field name, and by no longer swallowing the failure silently.
    """
    try:
        from agent_friday.conversation_memory import ConversationMemory
        cm = ConversationMemory()
        if not cm.available():
            return []
        turns = cm.recent(n=limit)
    except Exception as e:
        print(f"  [KG] conversation source failed, no conversation turns "
              f"indexed: {e}")
        return []
    out = []
    for t in turns or []:
        if t.get("superseded"):             # history, not evidence (§34.9-4)
            continue
        content = str(t.get("text") or "")
        if len(content.strip()) < 40:      # skip trivia
            continue
        if _quotes_library(content):       # an answer drawn from the Library enters the graph only through the Library source
            continue
        # A reply that read web pages carries their sites (registered domains,
        # services/web_provenance); its facts carry them too, so stopping the
        # site removes them, and a reply from a stopped site is not learned.
        web = []
        if t.get("web_sources"):
            from agent_friday.services import web_provenance as _wp
            web = _wp.clean(t.get("web_sources"))
            if _wp.stopped(web, fail_closed=True):       # an unreadable record holds it back
                continue
        sens = _classify_free_text(content)
        tid = t.get("turn_id") or hashlib.sha1(content.encode()).hexdigest()[:10]
        prov = {"conversations": [str(tid)], "sensitivity": sens}
        if web:
            prov["web_sources"] = web
        out.append({
            "id": f"conv:{tid}", "text": content[:CHUNK_SIZE],
            "sensitivity": sens, "source_path": f"conversation:{tid}",
            "provenance": prov,
        })
    return out


# ═══════════════════════════════════════════════════════════════
#  LLM routing (mode + sensitivity → model choice)
# ═══════════════════════════════════════════════════════════════

class CloudIndexingDisabled(RuntimeError):
    pass


class LocalIndexingUnavailable(RuntimeError):
    """Raised when mode="local" is chosen but nothing installed can run
    extraction. Distinct from CloudIndexingDisabled so a caller (or a log)
    can tell which side of the choice failed."""
    pass


def _local_model() -> str:
    """The user's PREFERRED local model name — a name, not a promise it is
    installed. `_available_local_model()` below is what actually checks.

    The fallback was `gemma3:4b` in both branches — defect H3 again. Indexing
    does not itself call tools, so this one was harmless in practice, which is
    exactly why it survived: a wrong default that never visibly breaks is the
    kind that is still there years later, waiting to be copied somewhere it
    matters. Derived from the ladder now, like every other default.
    """
    from agent_friday.services.model_plan import FLOOR_MODEL
    try:
        mr = (_load_settings() or {}).get("model_routing") or {}
        return mr.get("local_model") or FLOOR_MODEL
    except Exception:
        return FLOOR_MODEL


def _available_local_model() -> Optional[str]:
    """The local model Tier B will actually use, or None if nothing
    installed can do the job.

    `_local_model()` names a model with no check that it is INSTALLED. On a
    fresh install where the user picked Claude-only (no local model ever
    downloaded) or a different rung of the ladder, every extraction call
    would otherwise fail against a model that was never on the machine —
    one call at a time, once per chunk. This asks Ollama what is actually
    there.

    Preference order: the configured/floor preference (`_local_model()`), if
    it is installed and tool-capable; otherwise the smallest installed
    tool-capable model, by the same ladder `model_plan.BRAIN_MODELS` already
    orders by footprint; otherwise None — meaningfully different from a
    fallback string, because "no model" must be a distinguishable state a
    caller can act on, not silently become gemma3:4b (which cannot call
    tools and was never a real answer either).
    """
    try:
        from agent_friday.services.model_plan import TOOL_CAPABLE_IDS, BRAIN_MODELS
        from agent_friday.routing.ollama_manager import get_manager
        installed = {m.get("name") or m.get("model")
                    for m in (get_manager().list_models() or [])}
    except Exception:
        return None
    capable_installed = installed & TOOL_CAPABLE_IDS
    if not capable_installed:
        return None
    preferred = _local_model()
    if preferred in capable_installed:
        return preferred
    for m in BRAIN_MODELS:
        if m["id"] in capable_installed:
            return m["id"]
    return None


def _resolve_model(sensitivity: int, mode: str) -> tuple[Optional[str], bool]:
    """Return (model, is_local_pin) for a chunk.

    A strict PER-USER CHOICE, not a per-tier override: this function does
    not pin "sensitive" chunks local when the user has chosen "cloud" for
    this. The maintainer's ruling is that the system does what the person
    picked rather than deciding for them. `sensitivity` stays a
    parameter for call-site compatibility; it no longer changes the
    decision here. What content is actually safe to send is the egress
    gate's job, the same as every other cloud call in the app: tier-based
    redaction normally, or a full pass-through under the separate,
    explicitly-chosen `model_routing.unrestricted_cloud` — this function
    only decides ROUTING (local vs. cloud), never content.

    mode "local" → the model resolved by `_available_local_model()`
                    (raises LocalIndexingUnavailable if nothing qualifies —
                    see the fail-fast check at the top of reindex_tier_b,
                    which is where this is actually meant to be caught;
                    this per-chunk path is the safety net, not the primary
                    check, so a model that disappears mid-run cannot fall
                    through to cloud silently).
    mode "cloud" → the routed default; requires a healthy egress gate.
    """
    if mode == "cloud":
        try:
            from agent_friday.services.egress_gate import gate_operational
            if not gate_operational():
                raise CloudIndexingDisabled(
                    "egress gate self-test failed — cloud indexing refused")
        except CloudIndexingDisabled:
            raise
        except Exception:
            raise CloudIndexingDisabled("egress gate unavailable")
        return None, False                 # routed default (egress-gated)
    model = _available_local_model()
    if model is None:
        raise LocalIndexingUnavailable(
            "local indexing selected, but no installed model can run "
            "extraction (checked against the tool-capable ladder)")
    return model, True


@visible_job('Knowledge graph learning', kind='kg_learn', workspace='library', eager=False, deferrable=True)
def _llm(messages, system: Optional[str], sensitivity: int, mode: str,
         orb_label: Optional[str] = None) -> str:
    """Single LLM entry point for the whole indexer (spec §5.4)."""
    model, pinned = _resolve_model(sensitivity, mode)
    if pinned:
        # _resolve_model's pin (local_only, or a TIER_2/3 chunk under
        # gated_cloud) has to be enforced HERE -- routing/model_router.py's
        # capability-based seat choice (settings.capability_routing.reasoning)
        # can select a cloud model regardless of what `model=` is passed to
        # _generate_text, which only ever uses it as a cloud-fallback label,
        # never as a routing constraint. Before this, "Local only = nothing
        # ever leaves this machine" (index.html's own KG settings copy, and
        # this module's docstring) was false the moment a user picked a
        # cloud model as their reasoning seat -- an ordinary, UI-encouraged
        # action -- because a "pinned" chunk still rode the general router.
        # Calling the local primitive directly, the same pattern the voice
        # path uses, is the only way the pin is real.
        from agent_friday.services.model_router import _call_ollama
        from agent_friday.services import reasoning_trace as rt
        with rt.scope("background", str(orb_label or "Knowledge indexing")):
            text, _trace = _call_ollama(messages, system=system, model=model,
                                        max_tokens=4096, orb_label=orb_label)
        return text
    from agent_friday.services.model_router import _generate_text
    return _generate_text(messages, system=system, model=model,
                          max_tokens=4096, workspace="research",
                          orb_label=orb_label)


# ═══════════════════════════════════════════════════════════════
#  Extraction parsing
# ═══════════════════════════════════════════════════════════════

_ENT_RE = re.compile(r'\("entity"\s*' + re.escape(TUPLE_DELIM)
                     + r'(.*?)\)', re.DOTALL)
_REL_RE = re.compile(r'\("relationship"\s*' + re.escape(TUPLE_DELIM)
                     + r'(.*?)\)', re.DOTALL)


def parse_extraction(raw: str) -> tuple[list[dict], list[dict]]:
    """Parse the tuple-format output of the extract_graph prompt."""
    ents, rels = [], []
    for m in _ENT_RE.finditer(raw or ""):
        parts = [p.strip() for p in m.group(1).split(TUPLE_DELIM)]
        if len(parts) >= 3 and parts[0]:
            # Local models decorate types ("<tool>", "TYPE: person") — keep
            # letters only so downstream color/filter logic stays clean.
            etype = re.sub(r"[^a-z]", "", parts[1].strip().lower())
            ents.append({"title": parts[0].strip().upper(),
                         "type": etype or "concept",
                         "description": parts[2].strip()})
    for m in _REL_RE.finditer(raw or ""):
        parts = [p.strip() for p in m.group(1).split(TUPLE_DELIM)]
        if len(parts) >= 3 and parts[0] and parts[1]:
            try:
                weight = float(parts[3]) / 10.0 if len(parts) > 3 else 0.5
            except ValueError:
                weight = 0.5
            rels.append({"source": parts[0].strip().upper(),
                         "target": parts[1].strip().upper(),
                         "description": parts[2].strip(),
                         "weight": max(0.1, min(weight, 1.0))})
    return ents, rels


def _ent_id(title: str) -> str:
    return "ent_" + hashlib.sha1(title.strip().upper().encode()).hexdigest()[:12]


# ═══════════════════════════════════════════════════════════════
#  Index pass
# ═══════════════════════════════════════════════════════════════

@visible_job('Knowledge graph learning', kind='kg_learn', workspace='library', eager=False, deferrable=True)
def reindex_tier_b(store: Optional[KnowledgeGraphStore] = None,
                   mode: str = "delta",
                   progress: Optional[Callable[[str], None]] = None,
                   llm=None) -> dict[str, Any]:
    """Run the Tier B semantic index pass.

    mode "delta" re-extracts only chunks whose source changed since the
    manifest entry; "full" re-extracts everything. ``llm`` is injectable for
    tests; defaults to the gated ``_llm``.
    """
    t0 = time.time()
    store = store or KnowledgeGraphStore()
    settings = kg_settings()
    indexing_mode = str(settings.get("indexing_mode", "local"))
    call = llm or _llm
    say = progress or (lambda msg: None)

    chunks = gather_chunks()
    say(f"corpus: {len(chunks)} chunks")

    # Fail FAST, not once per chunk: on a machine with no usable local
    # model, discovering that one doomed extraction call at a time, every
    # single chunk, before ever saying so is a silent failure. Checked once,
    # here, before any chunk is attempted.
    #
    # Gated on `call is _llm`: an injected `llm` (tests, or a caller
    # bringing its own extraction function) owns its own backend and does
    # not need a real Ollama or a real egress gate to exist -- that's the
    # whole point of the injection point. Without this gate, every "local"
    # unit test silently depends on whatever happens to be installed on the
    # machine running pytest, which is exactly the kind of environment-
    # dependent pass this file's own docstring ("nothing leaves the
    # process") promises isn't happening.
    if call is _llm and indexing_mode == "local" and _available_local_model() is None:
        from agent_friday.services.model_plan import FLOOR_MODEL
        say(f"TIER B CANNOT RUN: indexing_mode is 'local' but no installed "
            f"model can run extraction. Pull one (e.g. 'ollama pull "
            f"{FLOOR_MODEL}') or set knowledge indexing to the cloud in Settings -> Privacy & Data.")
        return {
            "tier": "B", "mode": indexing_mode, "chunks": len(chunks),
            "extracted": 0, "extract_failures": 0, "first_failure": None,
            "degraded": True, "skipped_tier3": 0, "entities": 0,
            "relationships": 0, "communities": 0, "reports": 0,
            "embedded": 0, "took_ms": int((time.time() - t0) * 1000),
            "error": "no_local_model",
            "message": f"Local indexing is selected, but no locally-installed "
                       f"model can run extraction. Run 'ollama pull "
                       f"{FLOOR_MODEL}' (or set knowledge indexing to the cloud in "
                       f"Settings -> Privacy & Data) and try again.",
        }
    if call is _llm and indexing_mode == "cloud":
        try:
            from agent_friday.services.egress_gate import gate_operational
            _cloud_ok = gate_operational()
        except Exception:
            _cloud_ok = False
        if not _cloud_ok:
            say("TIER B CANNOT RUN: indexing_mode is 'cloud' but the egress "
                "gate self-test failed — cloud indexing refused rather than "
                "risk an unsealed send.")
            return {
                "tier": "B", "mode": indexing_mode, "chunks": len(chunks),
                "extracted": 0, "extract_failures": 0, "first_failure": None,
                "degraded": True, "skipped_tier3": 0, "entities": 0,
                "relationships": 0, "communities": 0, "reports": 0,
                "embedded": 0, "took_ms": int((time.time() - t0) * 1000),
                "error": "egress_gate_unavailable",
                "message": "Cloud indexing is selected, but the egress "
                           "gate's own self-test failed, so no chunk was "
                           "sent. Fix the gate or switch to Local.",
            }

    manifest = KnowledgeGraphManifest(base_dir=store.base)
    if mode == "delta":
        file_paths = sorted({c["source_path"] for c in chunks
                             if not c["source_path"].startswith("conversation:")})
        d = manifest.delta(file_paths)
        stale = set(d["new"]) | set(d["changed"])
        todo = [c for c in chunks
                if (c["source_path"].startswith("conversation:")
                    and c["source_path"] not in manifest.sources)  # turns are immutable
                or (not c["source_path"].startswith("conversation:")
                    and canonical(c["source_path"]) in stale)]
    else:
        todo = list(chunks)
    say(f"to extract: {len(todo)} chunks (mode={mode})")

    # North star §34.9-3/-4/-9: a source that changed or is gone takes its old
    # contribution with it. Each such source's provenance references (recorded
    # in the manifest, else read from its current chunks or its path) are
    # taken out of the nodes AFTER extraction, and only for a source whose
    # every chunk extracted: a failed or capped chunk leaves the old nodes as
    # they were and the source is tried again next pass. A node that still
    # names the source gets the new description; a node left with no source
    # is dropped. "Gone" means the file no longer exists - a source the owner
    # turned off, or one that could not be read this pass, is not "removed".
    # Conversation turns are never stale here. Approved facts (fact_*) are
    # the owner's and are never touched.
    source_refs: dict = {}
    removed_keys: list = []
    if mode == "delta":
        from .store import fingerprint as _fingerprint
        removed_keys = [k for k in d["removed"]
                        if "conversation:" not in str(k) and _fingerprint(k) is None]
        for key in list(stale) + removed_keys:
            refs = set()
            for k2, vals in ((manifest.sources.get(key) or {}).get("refs") or {}).items():
                refs.update((k2, str(v)) for v in (vals or []))
            refs |= _refs_from_path(key)
            source_refs[key] = refs
        for c in todo:
            if c["source_path"].startswith("conversation:"):
                continue
            refs = source_refs.setdefault(canonical(c["source_path"]), set())
            for k2, vals in (c.get("provenance") or {}).items():
                if isinstance(vals, list):
                    refs.update((k2, str(v)) for v in vals)
    all_stale_refs = set().union(*source_refs.values()) if source_refs else set()

    # ── extract ──────────────────────────────────────────────
    extract_tpl = _prompt("extract_graph")
    entities: dict[str, dict] = {e["id"]: e for e in store.load("entities")
                                 if e.get("tier") == "B"} if mode == "delta" else {}
    relationships: dict[str, dict] = {r["id"]: r for r in
                                      store.load("relationships")
                                      if r.get("tier") == "B"} if mode == "delta" else {}
    if mode != "delta":
        # A full rebuild re-derives everything from the sources, but approved
        # facts (integration.ingest_fact) have no source text to re-derive
        # from: they are kept. (Their links to wiki pages point at Tier A ids
        # and are re-woven from the pages, not kept here.)
        entities = {e["id"]: e for e in store.load("entities")
                    if e.get("tier") == "B" and str(e.get("id", "")).startswith("fact_")}
        relationships = {r["id"]: r for r in store.load("relationships")
                         if r.get("tier") == "B" and (str(r.get("source", "")).startswith("fact_")
                                                      or str(r.get("target", "")).startswith("fact_"))}
    def _carries(obj, refs) -> bool:
        return any(isinstance(vals, list) and any((k2, str(v)) in refs for v in vals)
                   for k2, vals in (obj.get("provenance") or {}).items())

    touched = {oid for oid, o in entities.items()
               if not str(oid).startswith("fact_") and all_stale_refs and _carries(o, all_stale_refs)}
    touched_rels = {oid for oid, o in relationships.items()
                    if not str(oid).startswith("fact_") and all_stale_refs and _carries(o, all_stale_refs)}
    refreshed: set = set()
    refreshed_rels: set = set()
    fresh_refs: dict = {}                   # node id -> refs it got from this pass
    failed_sources: set = set()
    skipped_tier3 = 0
    skipped_cloud_cap = 0
    cloud_extract_calls = 0
    extracted = 0
    extract_failures = 0
    first_failure = None
    # KnowledgeGraphManifest.record() keys by source_path and OVERWRITES the
    # whole entry -- it has no notion of "this file has more chunks coming".
    # A source over CHUNK_SIZE produces several chunks; if one is cap-skipped
    # below but another chunk from the SAME file succeeds later in this same
    # pass, that chunk's record() call stamps the file's CURRENT on-disk
    # fingerprint as fully ingested. The next delta pass then sees that
    # fingerprint, calls the file "unchanged", and never retries the
    # cap-skipped chunk -- it is gone silently, with no failure counted,
    # until the file happens to be edited again. Track which source_paths
    # took a cap-skip this pass and scrub the manifest for them below, so the
    # file's fingerprint stays stale and the whole file is picked up again on
    # the next delta pass.
    capped_sources: set[str] = set()

    for chunk in todo:
        sens = chunk["sensitivity"]
        # `pinned` decides whether THIS chunk counts against the cloud-call
        # cap below -- a locally-pinned chunk never touches the network, so
        # it must not be charged against it. This mirrors _resolve_model's
        # OWN branch (mode == "cloud" -> unpinned; anything else -> pinned
        # local) without calling it: computing it from `indexing_mode` alone
        # keeps `pinned` correct for an injected `llm` (tests, or a caller
        # bringing its own extraction function) that owns its own backend
        # and never touches this machine's real Ollama install or egress
        # gate -- those calls are still governed by the user's indexing_mode
        # choice for cap-accounting purposes, even though nothing here needs
        # a REAL model/gate to answer that question for them.
        pinned = indexing_mode != "cloud"
        # The `_resolve_model` call below is a mid-run safety net behind the
        # top-level fail-fast (a model disappearing or the gate going down
        # partway through a run must not fall through to cloud silently) --
        # it exists purely for its exception; `_llm` re-resolves for real
        # (and derives its OWN `pinned`) inside itself. Only meaningful on
        # the real default path: an injected `llm` doesn't need this
        # machine's Ollama or gate to exist, so the safety net is skipped
        # for it, same reasoning as the top-level checks above.
        if call is _llm:
            try:
                _resolve_model(sens, indexing_mode)
            except (CloudIndexingDisabled, LocalIndexingUnavailable) as e:
                # No per-tier degrade-to-local here anymore: the mode is the
                # user's choice, not something this loop overrides chunk by
                # chunk. The top-level check in reindex_tier_b already
                # verified the chosen path was viable before this loop
                # started; a mid-run failure here is the rare case (gate
                # went down, model got uninstalled) and is counted like any
                # other failure, not silently routed around.
                say(f"resolve failed for {chunk['id']}: {e}")
                failed_sources.add(canonical(chunk["source_path"]))
                extract_failures += 1
                if first_failure is None:
                    first_failure = f"{type(e).__name__}: {e}"
                continue
        if not pinned and cloud_extract_calls >= MAX_CLOUD_EXTRACT_CALLS:
            # This chunk stays "stale" in the manifest -- the next delta pass
            # picks it back up. Silence past the cap, not a failure: nothing
            # was attempted, let alone billed. Remember the file too: see
            # capped_sources above -- a sibling chunk's success below must
            # not stamp this file "up to date" out from under this one.
            skipped_cloud_cap += 1
            capped_sources.add(canonical(chunk["source_path"]))
            continue
        prompt = (extract_tpl
                  .replace("{entity_types}", ENTITY_TYPES)
                  .replace("{tuple_delimiter}", TUPLE_DELIM)
                  .replace("{record_delimiter}", RECORD_DELIM)
                  .replace("{completion_delimiter}", COMPLETION_DELIM)
                  .replace("{input_text}", chunk["text"]))
        if not pinned:
            # Count the attempt, not just successes: a failing call can still
            # have made (and paid for) an HTTP round trip before raising.
            cloud_extract_calls += 1
        try:
            raw = call([{"role": "user", "content": prompt}], None, sens,
                       indexing_mode, orb_label="🧠 indexing knowledge")
        except Exception as e:
            say(f"extract failed for {chunk['id']}: {e}")
            failed_sources.add(canonical(chunk["source_path"]))
            extract_failures += 1
            if first_failure is None:
                first_failure = f"{type(e).__name__}: {e}"
            continue
        ents, rels = parse_extraction(raw)
        extracted += 1
        _chunk_refs = {(k2, str(v)) for k2, vals in (chunk.get("provenance") or {}).items()
                       if isinstance(vals, list) for v in vals}
        if MEDIA_KEY in (chunk.get("provenance") or {}):
            # Something Friday made is never evidence of a real person or event: neither, nor a link to one.
            _not_ev = {_ent_id(e["title"]) for e in ents if str(e.get("type") or "").lower() in NOT_EVIDENCE_TYPES}
            _not_ev |= {eid for eid, cur in entities.items()
                        if str(cur.get("type") or "").lower() in NOT_EVIDENCE_TYPES}
            ents = [e for e in ents if _ent_id(e["title"]) not in _not_ev]
            rels = [r for r in rels if _ent_id(r["source"]) not in _not_ev and _ent_id(r["target"]) not in _not_ev]
        for e in ents:
            eid = _ent_id(e["title"])
            fresh_refs.setdefault(eid, set()).update(_chunk_refs)
            cur = entities.get(eid)
            if cur is None:
                entities[eid] = {
                    "id": eid, "title": e["title"].title(),
                    "type": e["type"], "description": e["description"],
                    "descriptions": [e["description"]],
                    "degree": 0, "frequency": 1, "level": 0, "tier": "B",
                    "provenance": dict(chunk["provenance"]),
                }
            else:
                if eid in touched and eid not in refreshed:
                    # The source that described it changed: what it says now
                    # replaces what it said, rather than being merged with it.
                    cur["descriptions"] = []
                    refreshed.add(eid)
                cur["frequency"] += 1
                cur.setdefault("descriptions", [cur.get("description", "")])
                if e["description"] not in cur["descriptions"]:
                    cur["descriptions"].append(e["description"])
                prov = cur["provenance"]
                for k, v in chunk["provenance"].items():
                    if k == "sensitivity":
                        prov["sensitivity"] = max(prov.get("sensitivity", 1), v)
                    else:
                        prov[k] = sorted(set(prov.get(k, [])) | set(v))
        for r in rels:
            sid, tid = _ent_id(r["source"]), _ent_id(r["target"])
            if sid == tid:
                continue
            rid = f"rel_{sid[4:]}_{tid[4:]}"
            fresh_refs.setdefault(rid, set()).update(_chunk_refs)
            if rid not in relationships:
                relationships[rid] = {
                    "id": rid, "source": sid, "target": tid,
                    "description": r["description"], "weight": r["weight"],
                    "tier": "B", "provenance": dict(chunk["provenance"]),
                }
            else:
                cur_r = relationships[rid]
                if rid in touched_rels and rid not in refreshed_rels:
                    cur_r["description"], cur_r["weight"] = r["description"], r["weight"]
                    refreshed_rels.add(rid)
                prov = cur_r.setdefault("provenance", {})
                for k, v in chunk["provenance"].items():
                    if k == "sensitivity":
                        prov["sensitivity"] = max(prov.get("sensitivity", 1), v)
                    elif isinstance(v, list):
                        prov[k] = sorted(set(prov.get(k, [])) | set(v))
        manifest.record(chunk["source_path"], kind="tierb",
                        produced=[chunk["id"]],
                        refs={k: v for k, v in (chunk.get("provenance") or {}).items()
                              if isinstance(v, list)})

    # A failed chunk's file is tried again next pass, like a capped one.
    capped_sources |= failed_sources
    done_refs = set().union(*[refs for key, refs in source_refs.items()
                              if key not in failed_sources and key not in capped_sources]) \
        if source_refs else set()

    def _strip(obj, oid) -> bool:
        keep_fresh = fresh_refs.get(oid, set())
        hit = False
        for k2, vals in list((obj.get("provenance") or {}).items()):
            if not isinstance(vals, list):
                continue
            keep = [v for v in vals if (k2, str(v)) not in done_refs or (k2, str(v)) in keep_fresh]
            if len(keep) != len(vals):
                obj["provenance"][k2] = keep
                hit = True
        return hit

    def _sourced(obj) -> bool:
        return any(isinstance(v, list) and v for v in (obj.get("provenance") or {}).values())

    dropped = []
    for eid in list(touched):
        e = entities.get(eid)
        if e is None or not _strip(e, eid):
            continue
        if not _sourced(e):
            dropped.append(eid)
            del entities[eid]
        elif eid not in refreshed:
            # What the changed source said is no longer known to be true, and
            # what the other sources say is not separable from it: blank, as a
            # removed Library document does, until a source describes it again.
            e["description"] = ""
            e.pop("descriptions", None)
    for rid in list(touched_rels):
        r = relationships.get(rid)
        if r is None or not _strip(r, rid):
            continue
        if not _sourced(r):
            del relationships[rid]
        elif rid not in refreshed_rels:
            r["description"] = ""             # as for entities: no longer known
    if dropped:
        say(f"dropped {len(dropped)} node(s) whose only source changed or was removed")
    for key in removed_keys:
        # Kept when nothing says which nodes it gave (an old manifest entry
        # for a document): forgetting it would leave those nodes for ever.
        if key not in capped_sources and source_refs.get(key):
            manifest.forget(key)

    if capped_sources:
        # A sibling chunk from one of these files may have already called
        # manifest.record() above and stamped the file "up to date" at its
        # current fingerprint -- undo that so the whole file stays stale and
        # is re-attempted (all its chunks, not just the capped ones) on the
        # next delta pass. forget() is a no-op for a file that was never
        # recorded this pass, so this is safe either way.
        for _src in capped_sources:
            manifest.forget(_src, scrub=False)   # bookkeeping, not a forget: kept copies stay

    # ASCII only: progress strings reach cp1252 Windows consoles via callbacks.
    say(f"extracted {extracted} chunks -> {len(entities)} entities, "
        f"{len(relationships)} relationships ({skipped_tier3} TIER_3 skipped)")
    if skipped_cloud_cap:
        say(f"cloud extraction cap reached: {skipped_cloud_cap} chunk(s) left "
            f"stale for the next delta pass instead of an uncapped cloud bill "
            f"(cap={MAX_CLOUD_EXTRACT_CALLS}, {len(capped_sources)} source "
            f"file(s) held back from the manifest)")

    # ── people the user has asked Friday to forget ───────────
    # BEFORE the dangling-relationship sweep below, so removing them takes
    # their edges with it for free. Without this the nightly reindex reads the
    # same wiki pages and conversation turns and rebuilds every person a user
    # deleted -- a delete button that works until the user goes to bed.
    # services/forget_person.py owns the list.
    try:
        from agent_friday.services import forget_person as _fp
        _gone = _fp.forgotten_names()
        if _gone:
            _before = len(entities)
            entities = {eid: e for eid, e in entities.items()
                        if _fp._norm(e.get("title", "")) not in _gone}
            if len(entities) != _before:
                say(f"excluded {_before - len(entities)} forgotten "
                    f"{'person' if _before - len(entities) == 1 else 'people'}")
            # The title check above only stops a forgotten person's OWN node
            # from resurfacing. It says nothing about her showing up inside a
            # SURVIVING entity's description -- "Bob's colleague Jane
            # recommended the vendor" writes "Jane" straight into Bob's node,
            # and forget()'s one-time community_reports scrub never sees a
            # future write like this one. Redact on every pass, before the
            # description-summarization step below feeds this text to an
            # LLM, so a forgotten name can never ride back in through the
            # summary either.
            for e in entities.values():
                if str(e.get("id", "")).startswith("fact_") and e.get("title"):
                    # A fact's title is its own words: a forgotten name in it
                    # must not survive a forget or a rebuild.
                    e["title"] = _fp.redact_forgotten_names(e["title"])
                if e.get("description"):
                    e["description"] = _fp.redact_forgotten_names(e["description"])
                if e.get("descriptions"):
                    e["descriptions"] = [_fp.redact_forgotten_names(d)
                                         for d in e["descriptions"]]
    except Exception as _fe:
        # Never let this fail an index run -- but say so, because silently
        # re-deriving a deleted person is the failure that matters.
        say(f"forget-list check failed, people may be re-derived: {_fe}")

    # ── entities the owner deleted (services/tombstones, NS-30.20-1) ──
    # Same place and reason as the forgotten people above: a delta or full
    # rebuild re-reads the same sources and would write the entity back. Its
    # edges go in the dangling sweep below. Never fails the run.
    try:
        from agent_friday.services import tombstones as _tomb
        _kept, _dropped = _tomb.filter_entities(entities.values())
        if _dropped:
            _ids = {e["id"] for e in _kept}
            entities = {eid: e for eid, e in entities.items() if eid in _ids}
            say(f"excluded {_dropped} deleted entit{'y' if _dropped == 1 else 'ies'}")
    except Exception as _te:
        say(f"deleted-entity check failed: {type(_te).__name__}")

    # drop dangling relationships
    relationships = {rid: r for rid, r in relationships.items()
                     if r["source"] in entities and r["target"] in entities}

    # ── summarize merged descriptions ────────────────────────
    sum_tpl = _prompt("summarize_descriptions")
    for e in entities.values():
        descs = e.get("descriptions") or []
        if len(descs) > 1 and len(" ".join(descs)) > 300:
            prompt = (sum_tpl.replace("{entity_name}", e["title"])
                      .replace("{description_list}", json.dumps(descs))
                      .replace("{max_length}", "120"))
            try:
                e["description"] = call(
                    [{"role": "user", "content": prompt}], None,
                    e["provenance"].get("sensitivity", 1), indexing_mode,
                    orb_label="🧠 merging knowledge").strip()
            except Exception:
                e["description"] = " ".join(descs)[:400]
        elif descs:
            e["description"] = descs[0]
        e.pop("descriptions", None)

    # degree
    for e in entities.values():
        e["degree"] = 0
    for r in relationships.values():
        entities[r["source"]]["degree"] += 1
        entities[r["target"]]["degree"] += 1

    # ── communities (reuse Tier A detector) ──────────────────
    outgoing = {eid: [] for eid in entities}
    for r in relationships.values():
        outgoing[r["source"]].append(r["target"])
    comms = [c for c in graph_analysis.detect_communities(outgoing) if len(c) > 1]
    communities, reports = [], []
    report_tpl = _prompt("community_report_graph")
    for i, comm in enumerate(comms):
        members = sorted(comm)
        cid = f"bcom_{i}"
        comm_sens = max(entities[m]["provenance"].get("sensitivity", 1)
                        for m in members)
        crels = [r for r in relationships.values()
                 if r["source"] in comm and r["target"] in comm]
        for m in members:
            entities[m]["community"] = f"B{i}"
        communities.append({
            "id": cid, "community": f"B{i}", "level": 0, "parent": None,
            "children": [], "tier": "B",
            "title": f"cluster B{i}",
            "entity_ids": members,
            "relationship_ids": [r["id"] for r in crels],
            "size": len(members),
            "provenance": {"sensitivity": comm_sens},
        })
        if i < MAX_REPORT_COMMUNITIES:
            ctx = "Entities:\n" + "\n".join(
                f"- {entities[m]['title']} ({entities[m]['type']}): "
                f"{entities[m]['description'][:200]}" for m in members[:40])
            ctx += "\nRelationships:\n" + "\n".join(
                f"- {entities[r['source']]['title']} -> "
                f"{entities[r['target']]['title']}: {r['description'][:150]}"
                for r in crels[:60])
            prompt = (report_tpl.replace("{input_text}", ctx)
                      .replace("{max_report_length}", "600"))
            try:
                raw = call([{"role": "user", "content": prompt}], None,
                           comm_sens, indexing_mode,
                           orb_label="🧠 writing community report")
                rep = _parse_report(raw)
            except Exception:
                rep = None
            if rep:
                reports.append({
                    "id": f"brep_{i}", "community": f"B{i}", "level": 0,
                    "tier": "B",
                    "title": rep.get("title", f"cluster B{i}"),
                    "summary": rep.get("summary", ""),
                    "full_content": rep.get("full_content", ""),
                    "rank": float(rep.get("rating", 5.0) or 5.0),
                    "provenance": {"sensitivity": comm_sens},
                })
                communities[-1]["title"] = rep.get("title", communities[-1]["title"])

    # entities not in any multi-member community
    for e in entities.values():
        e.setdefault("community", "B_misc")

    # ── embeddings (local, optional) ─────────────────────────
    embedded = _embed_entities(list(entities.values()), say)

    # ── persist: merge with Tier A records ───────────────────
    tier_a_entities = [e for e in store.load("entities")
                       if e.get("tier") != "B"]
    tier_a_rels = [r for r in store.load("relationships")
                   if r.get("tier") != "B"]
    tier_a_comms = [c for c in store.load("communities")
                    if c.get("tier") != "B"]

    # Made by Friday: a node or link whose only sources are what Friday made says so (NS-42.6-3).
    for obj in list(entities.values()) + list(relationships.values()):
        refs = {k for k, v in (obj.get("provenance") or {}).items() if isinstance(v, list) and v}
        obj["made_by_friday"] = bool(refs) and refs == {MEDIA_KEY}

    linked = _link_to_pages(entities, tier_a_entities)
    lib_nodes, lib_links = _link_to_library(entities)

    all_entities = tier_a_entities + list(entities.values()) + lib_nodes
    all_rels = tier_a_rels + list(relationships.values()) + linked + lib_links
    all_comms = tier_a_comms + communities

    from . import layout as layout_mod
    layout_meta = layout_mod.compute_layout(
        all_entities, all_rels, all_comms,
        seed=int(settings.get("layout_seed", 1337)))

    refused_before = store.refusals
    store.save("entities", all_entities)
    store.save("relationships", all_rels)
    store.save("communities", all_comms)
    store.save("community_reports", reports)
    store.save_layout(layout_meta)
    if store.refusals == refused_before:            # a refused save keeps its sources due again
        manifest.save()

    # Corrections made while this pass ran (services/memory_derived): taken
    # out now, after the save, so this pass cannot put their nodes back.
    try:
        from agent_friday.services import memory_derived as _md
        try:
            from agent_friday.routes import knowledge_graph as _kg_routes
            _lock = _kg_routes._rebuild_lock
        except Exception:
            _lock = None
        if _lock is not None:
            with _lock:                               # a structural rebuild also re-saves Tier B
                _md.apply_pending_graph_retractions(store=store)
    except Exception as _re:
        say(f"corrections not applied to the graph yet: {_re}")

    # Tier B used to fail SILENTLY and completely: `indexing_mode` defaulted
    # to a local model no install actually delivered, every call raised, was
    # caught above, and the chunk was skipped -- Tier A still worked, so the
    # run reported success and produced a structural-only graph. The
    # no-viable-model case is now caught once, up front (see the fail-fast
    # check near the top of this function); this remaining branch is for
    # the rarer case where the chosen path WAS viable but every single call
    # still failed for some other reason (a transient outage, a bad prompt
    # template edit, etc.) -- still worth saying out loud, not the same
    # failure as the one that motivated this whole rewrite.
    degraded = bool(chunks) and extracted == 0 and extract_failures > 0
    if degraded:
        say("TIER B PRODUCED NOTHING: all %d extraction calls failed (%s). "
            "The map has structural links only, not the semantic layer. "
            "indexing_mode=%s." % (extract_failures, first_failure, indexing_mode))
    elif extract_failures:
        say("tier B: %d of %d chunks failed extraction"
            % (extract_failures, extract_failures + extracted))

    info = {
        "tier": "B", "mode": indexing_mode,
        "chunks": len(chunks), "extracted": extracted,
        "extract_failures": extract_failures,
        "first_failure": first_failure,
        "degraded": degraded,
        "skipped_tier3": skipped_tier3,
        "skipped_cloud_cap": skipped_cloud_cap,
        "entities": len(entities), "relationships": len(relationships),
        "communities": len(communities), "reports": len(reports),
        "embedded": embedded,
        "took_ms": int((time.time() - t0) * 1000),
    }
    say(f"tier B done in {info['took_ms']}ms")
    try:
        from agent_friday.routes.knowledge_graph import emit_kg_event
        emit_kg_event("reindexed", info)
    except Exception:
        pass
    return info


def _parse_report(raw: str) -> Optional[dict]:
    """Community-report prompt returns JSON (sometimes fenced)."""
    if not raw:
        return None
    from agent_friday.services.reply_json import last_object
    data = last_object(raw, keys=("title", "summary", "findings", "rating"))
    if data is None:
        return None
    findings = data.get("findings") or []
    full = data.get("summary", "") + "\n\n" + "\n".join(
        f"- {f.get('summary', '')}: {f.get('explanation', '')}"
        if isinstance(f, dict) else f"- {f}" for f in findings)
    return {"title": data.get("title", ""), "summary": data.get("summary", ""),
            "full_content": full.strip(), "rating": data.get("rating", 5.0)}


def _link_to_pages(entities: dict[str, dict],
                   tier_a_entities: list[dict]) -> list[dict]:
    """Weave extracted entities into the page galaxy: if an entity's
    provenance names a wiki page that exists as a Tier A node, add a
    lightweight 'appears in' edge so the two tiers render as one graph."""
    page_by_path = {}
    for e in tier_a_entities:
        for p in (e.get("provenance") or {}).get("wiki_pages", []):
            page_by_path[p] = e["id"]
    out = []
    for e in entities.values():
        for p in (e.get("provenance") or {}).get("wiki_pages", []):
            pid = page_by_path.get(p)
            if pid:
                out.append({
                    "id": f"rel_{e['id'][4:]}_{hashlib.sha1(pid.encode()).hexdigest()[:8]}",
                    "source": e["id"], "target": pid,
                    "description": "appears in", "weight": 0.3, "tier": "B",
                    "provenance": dict(e.get("provenance") or {}),
                })
    return out


def kg_vectors(texts: list[str]) -> list[list[float]]:
    """Unit-length all-MiniLM-L6-v2 vectors for the knowledge-graph collection.

    The collection is always handed its vectors; Chroma is never asked to
    embed. A collection opened without an embedding function gets Chroma's
    default one, which on first use downloads an ONNX model from Chroma's
    S3 bucket with no notice to the user. These come from Friday's own shared
    MiniLM (services/minilm: the pinned on-disk encoder, or the torch model
    fetched through services/embedder_cache with its visible notice), on the
    inference thread like every other embedder. Raises when neither is here;
    the callers then index no vectors and search by keyword.

    The default embedder was the same model with unit-length output, so the
    vectors already in a collection stay comparable with these.
    """
    from agent_friday.services import minilm
    from agent_friday.services.inference_executor import run
    m = minilm.model("knowledge graph")
    rows = run(m.encode, list(texts), normalize_embeddings=True)
    return [[float(x) for x in r] for r in rows]


def _embed_entities(entities: list[dict], say, cm=None) -> int:
    """Embed entity title+description into a dedicated local ChromaDB
    collection (all-MiniLM-L6-v2 — on-device, never leaves the machine).
    `cm`: the store to write into (a rebuild's new store); the live one when omitted. A write
    to the live one waits out a rebuild's switch, goes to the store live at that moment, and
    is noted for a rebuild in progress (services/memory_store_repair)."""
    try:
        from agent_friday import conversation_memory as _cmm
        live = cm is None
        cm = cm or _cmm.ConversationMemory()
        if not cm._ensure():
            return 0
        from agent_friday.services.pasted_secrets import withhold
        ids, docs, metas = [], [], []
        for e in entities:
            ids.append(e["id"])
            # A key an extraction model copied into a description is withheld
            # before it reaches the searchable index (services/pasted_secrets).
            docs.append(withhold(f"{e['title']}: {e.get('description', '')[:500]}")[0])
            metas.append({"type": e.get("type", ""),
                          "community": str(e.get("community", ""))})
        if not ids:
            return 0
        vecs = kg_vectors(docs)
        with _cmm.SWAP_LOCK:
            if live:
                if cm.persist_dir != _cmm.live_dir():
                    cm = _cmm.ConversationMemory()      # the store was rebuilt meanwhile
                    if not cm._ensure():
                        return 0
                _cmm._journal(cm, "kg_upsert", entities=list(entities))
            cm._client.get_or_create_collection("knowledge-graph").upsert(
                ids=ids, documents=docs, metadatas=metas, embeddings=vecs)
        return len(ids)
    except Exception as e:
        say(f"embeddings unavailable: {e}")
        return 0
