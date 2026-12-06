"""What Friday made enters the knowledge graph, labelled as made by Friday, and is never evidence of a real person or
event (NS-42.6-3, NS-42.6-2; Stephen 2026-12-02 20:00).

A Library card made by Friday (media_index.made_by_friday) is a graph source keyed media:<card id>. Its text says it
was made by Friday. It is TIER_1 unless what it says is sensitive (then TIER_2), and when sensitivity cannot be
checked it is TIER_2. The owner's own items are not read in this slice (personal photos come with local indexing).
From such a source the graph takes no person and no event, and no link to one: a picture Friday drew of someone is
not a record of them. What it does take (a project, a place, a concept) carries made_by_friday. All LLM traffic is a
stub; nothing leaves the process.
"""
from pathlib import Path

import pytest

from agent_friday.services.knowledge_graph import indexer
from agent_friday.services.knowledge_graph.store import KnowledgeGraphStore

REPO = Path(__file__).resolve().parents[2]

FRIDAY_IMAGE = {"id": "creation-ferry", "kind": "image", "title": "Ferry at dawn", "maker": "local-sdxl · this PC",
                "source_kind": "creation", "path": "C:/fake/friday-image-ferry.png",
                "sources": ["prompt: Dana waving from the ferry at the harbour, for the Ferry Project poster"]}
OWNERS_PHOTO = {"id": "media-own", "kind": "image", "title": "My photo", "maker": "You · this PC",
                "source_kind": "media", "path": "C:/fake/own.jpg", "sources": []}

EXTRACTION = (
    '("entity"<|>DANA<|>person<|>Dana waves from the ferry)\n##\n'
    '("entity"<|>LAUNCH DAY<|>event<|>The day the ferry launched)\n##\n'
    '("entity"<|>HARBOUR<|>place<|>The harbour the ferry leaves from)\n##\n'
    '("entity"<|>FERRY PROJECT<|>project<|>A poster project about the ferry)\n##\n'
    '("relationship"<|>DANA<|>HARBOUR<|>Dana is at the harbour<|>7)\n##\n'
    '("relationship"<|>LAUNCH DAY<|>HARBOUR<|>The launch happened at the harbour<|>6)\n##\n'
    '("relationship"<|>FERRY PROJECT<|>HARBOUR<|>The poster shows the harbour<|>5)\n'
    '<|COMPLETE|>')
WIKI_EXTRACTION = (
    '("entity"<|>DANA<|>person<|>Dana is the harbour master)\n##\n'
    '("entity"<|>HARBOUR<|>place<|>The harbour)\n<|COMPLETE|>')


class LLM:
    def __init__(self):
        self.calls = []

    def __call__(self, messages, system, sensitivity, mode, orb_label=None):
        text = messages[0]["content"]
        self.calls.append({"text": text, "sensitivity": sensitivity})
        if "-Goal-" in text:
            return EXTRACTION if "Made by Friday" in text else WIKI_EXTRACTION
        return "merged description"


@pytest.fixture
def media(monkeypatch):
    from agent_friday.services import media_index as mi
    cards = [dict(FRIDAY_IMAGE), dict(OWNERS_PHOTO)]
    monkeypatch.setattr(mi, "query", lambda **k: {"cards": [dict(c) for c in cards], "total": len(cards)})
    monkeypatch.setattr(indexer, "_classify_made", lambda text: 1)
    import agent_friday.services.knowledge_graph as kg
    monkeypatch.setattr(kg, "_load_settings", lambda: {"knowledge_graph": {"index_sources": {
        "wiki": False, "soul": False, "cognitive": False, "conversations": False, "library": False,
        "media": True}}})
    return cards


def test_a_friday_made_card_is_a_source_labelled_made_by_friday(media):
    chunks = [c for c in indexer.gather_chunks() if c["id"].startswith("media:")]
    assert [c["id"] for c in chunks] == ["media:creation-ferry#0"]
    c = chunks[0]
    assert c["text"].startswith("Made by Friday")
    assert "Ferry at dawn" in c["text"] and "Dana waving" in c["text"]
    assert c["provenance"] == {"media": ["creation-ferry"], "sensitivity": 1}


def test_the_owners_own_items_are_not_read(media):
    assert not any("media-own" in c["id"] for c in indexer.gather_chunks())


def test_a_friday_made_item_is_tier_1_and_a_sensitive_one_tier_2(media, monkeypatch):
    monkeypatch.setattr(indexer, "_classify_made", lambda text: 2)
    assert [c["sensitivity"] for c in indexer.gather_chunks() if c["id"].startswith("media:")] == [2]


def test_sensitivity_that_cannot_be_checked_is_tier_2(monkeypatch):
    from agent_friday.services import sensitivity_classifier as sc

    def broken(*a, **k):
        raise RuntimeError("no classifier")
    monkeypatch.setattr(sc, "classify", broken)
    assert indexer._classify_made("a harbour at dawn") == 2


def _index(tmp_path, llm=None):
    store = KnowledgeGraphStore(base_dir=tmp_path / "kg")
    indexer.reindex_tier_b(store=store, mode="full", llm=llm or LLM())
    ents = {e["title"]: e for e in store.load("entities") if e.get("tier") == "B"}
    rels = [r for r in store.load("relationships") if r.get("tier") == "B"]
    return ents, rels


def test_a_friday_made_image_of_a_named_person_creates_no_person_or_link(media, tmp_path):
    ents, rels = _index(tmp_path)
    dana = indexer._ent_id("DANA")
    assert "Dana" not in ents
    assert not any(dana in (r["source"], r["target"]) for r in rels)
    assert any(r["source"] == indexer._ent_id("FERRY PROJECT") for r in rels), "the guard is not a blanket drop"


def test_a_friday_made_image_creates_no_event_or_link(media, tmp_path):
    ents, rels = _index(tmp_path)
    assert "Launch Day" not in ents
    assert not any(indexer._ent_id("LAUNCH DAY") in (r["source"], r["target"]) for r in rels)


def test_what_it_does_take_is_labelled_made_by_friday(media, tmp_path):
    ents, rels = _index(tmp_path)
    assert ents["Ferry Project"]["made_by_friday"] is True and ents["Harbour"]["made_by_friday"] is True
    assert ents["Ferry Project"]["provenance"]["media"] == ["creation-ferry"]
    proj = [r for r in rels if r["source"] == indexer._ent_id("FERRY PROJECT")
            and r["target"] == indexer._ent_id("HARBOUR")]
    assert proj and proj[0]["made_by_friday"] is True


def test_a_person_known_from_the_wiki_gets_no_edge_and_no_label_from_a_generated_image(media, tmp_path,
                                                                                         monkeypatch):
    import shutil
    from agent_friday.core import WIKI_DIR
    if WIKI_DIR.exists():
        shutil.rmtree(WIKI_DIR)
    (WIKI_DIR / "people").mkdir(parents=True, exist_ok=True)
    (WIKI_DIR / "people" / "dana.md").write_text("# Dana\n\nDana is the harbour master.\n", encoding="utf-8")
    import agent_friday.services.knowledge_graph as kg
    monkeypatch.setattr(kg, "_load_settings", lambda: {"knowledge_graph": {"index_sources": {
        "wiki": True, "soul": False, "cognitive": False, "conversations": False, "library": False,
        "media": True}}})
    ents, rels = _index(tmp_path)
    assert "Dana" in ents and not ents["Dana"].get("made_by_friday")
    assert "media" not in ents["Dana"]["provenance"] or not ents["Dana"]["provenance"]["media"]
    dana = indexer._ent_id("DANA")
    assert not any(dana in (r["source"], r["target"]) and (r.get("provenance") or {}).get("media") for r in rels)
    assert ents["Harbour"].get("made_by_friday") is False, "the wiki also names it: not only Friday's"


def test_the_source_is_on_by_default_and_has_a_switch_in_both_ui_files():
    import agent_friday.services.knowledge_graph as kg
    assert kg.KG_DEFAULT_SETTINGS["index_sources"]["media"] is True
    for f in ("ui_parts/app.html", "index.html"):
        assert "['media', 'What ' + fridayName() + ' made']" in (REPO / f).read_text(encoding="utf-8"), f


# -- Dispatch 2026-12-02 21:55 (#1214 critic): a derived work takes the most private tier of what it was made from ----
# Only a piece made from words alone (its prompt) whose words are not sensitive is TIER_1. Anything made from other
# material (a seed image, another file, a day's activity, a pipeline's inputs) or with no record of its sources is
# local-only (TIER_2), whatever the classifier says about its own text.

def _one(media, card):
    media[:] = [card]
    return [c for c in indexer.gather_chunks() if c["id"].startswith("media:")]


@pytest.mark.parametrize("card", [
    {"id": "daily-1", "kind": "doc", "title": "Your day", "maker": "Friday · this PC", "source_kind": "daily_file",
     "path": "C:/fake/day.md", "sources": []},
    {"id": "step-1", "kind": "doc", "title": "Brief · Harbour", "maker": "Production pipeline · this PC",
     "source_kind": "pipeline_step", "path": "C:/fake/run.json", "sources": ["Research → Brief → Draft → Review"]},
    {"id": "img-2", "kind": "image", "title": "From your photo", "maker": "local-sdxl · this PC",
     "source_kind": "creation", "path": "C:/fake/b.png", "sources": ["prompt: make it brighter", "own-photo.jpg"]},
    {"id": "img-3", "kind": "image", "title": "No record", "maker": "local-sdxl · this PC", "source_kind": "creation",
     "path": "C:/fake/c.png", "sources": []},
])
def test_a_derived_work_or_one_with_unknown_sources_is_local_only(media, card):
    chunks = _one(media, card)
    assert chunks and all(c["sensitivity"] == 2 for c in chunks), card["id"]
    assert all(c["provenance"]["sensitivity"] == 2 for c in chunks)


def test_a_piece_made_from_its_prompt_alone_may_be_tier_1(media):
    chunks = _one(media, dict(FRIDAY_IMAGE))
    assert [c["sensitivity"] for c in chunks] == [1]


def test_a_sensitive_prompt_makes_it_local_only(media, monkeypatch):
    monkeypatch.setattr(indexer, "_classify_made", lambda text: 2)
    assert [c["sensitivity"] for c in _one(media, dict(FRIDAY_IMAGE))] == [2]
