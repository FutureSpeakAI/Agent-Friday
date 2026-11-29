"""How much would a better tool shortlist, or a JSON repair, lift a local model?
Scored from outputs already recorded, with no model run and no GPU.

Reads a bake-off kit (Friday-Models `eval/bakeoff`: its frozen items, its grader
and its raw runs) and reports, on the clean items:

  repair   for every run, the calls a JSON repair would rescue: malformed
           arguments, and a call the model wrote as text instead of making.
           A cut-off value is never completed (it is not the model's value).
  recall   for each shortlister, how often its top k holds the gold tool:
             BM25      this repo's tool_catalogue.search (the load_tools ranker)
             SELECTOR  this repo's tool_selector.select (MiniLM + word overlap
                       + core set), only with --selector
  estimate for each shortlister and model, the strict score it would get: an
           item counts when the list holds its gold tool AND the model got that
           item right when the gold tool was surely listed (the ORACLE-12 run).
           ORACLE-12's other 11 tools are random, a shortlist's are near misses,
           so the estimate runs high; BM25's estimate beside BM25's measured
           score shows by how much.

    python tools/harness_offline_eval.py --kit <Friday-Models>/eval/bakeoff [--selector] [--json out.json]
"""
from __future__ import annotations

import argparse
import json
import os
import re
import sys
import tempfile
from pathlib import Path
from typing import Dict, List, Optional, Tuple

ROOT = Path(__file__).resolve().parents[1]
KS = (8, 12, 16)
_CALL_TAG = re.compile(r"<tool_call>\s*(.*?)\s*</tool_call>", re.S)
_lenient = None


def _lenient_object():
    """Friday's own repair (services/tool_args.lenient_object), loaded by file path so the
    scorer stays free of Friday's package start-up. One repair for the scorer and the
    live loop: what is scored is what Friday would act on."""
    global _lenient
    if _lenient is None:
        import importlib.util
        path = ROOT / "src" / "agent_friday" / "services" / "tool_args.py"
        spec = importlib.util.spec_from_file_location("tool_args_for_scorer", str(path))
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        _lenient = mod.lenient_object
    return _lenient


def repair_arguments(raw) -> Optional[dict]:
    """The arguments the model plainly meant, or None when getting them would mean
    inventing or changing text (see tool_args.lenient_object: spelling outside string
    values only, JSON's types only, a value cut off before its close refused)."""
    if isinstance(raw, dict):
        return raw
    return _lenient_object()(str(raw or ""))


def call_from_text(text: str) -> Optional[Tuple[str, dict]]:
    """A call the model wrote in its reply instead of making it: (name, arguments)."""
    text = str(text or "")
    tagged = _CALL_TAG.search(text)
    candidates = [tagged.group(1)] if tagged else []
    start = text.find("{")
    if start >= 0:
        candidates.append(text[start:text.rfind("}") + 1])
    for cand in candidates:
        obj = repair_arguments(cand)
        if not obj or not isinstance(obj.get("name"), str):
            continue
        args = obj.get("arguments", obj.get("parameters", {}))
        args = repair_arguments(args) if not isinstance(args, dict) else args
        if args is not None:
            return obj["name"], args
    return None


def recall(ranked: Dict[int, List[str]], gold: Dict[int, str], k: int) -> float:
    """Share of items whose gold tool is in the top k; 0.0 for no items."""
    if not gold:
        return 0.0
    return sum(gold[i] in ranked[i][:k] for i in gold) / len(gold)


def estimate(ranked: Dict[int, List[str]], gold: Dict[int, str], outcome: Dict[int, bool], k: int) -> float:
    """Strict score a model would get with this shortlist: right when listed and right when sure.
    Never above recall, and never falls as k grows; 0.0 for no items."""
    if not gold:
        return 0.0
    return sum(bool(outcome[i]) and gold[i] in ranked[i][:k] for i in gold) / len(gold)


# ── the report ──────────────────────────────────────────────────────────────

def _kit(path: Path):
    sys.path.insert(0, str(path))
    import common  # noqa: E402  (the kit's)
    import grade  # noqa: E402
    import shortlists  # noqa: E402
    return common, grade, shortlists


def _rows(raw: Path) -> List[dict]:
    return [json.loads(l) for l in raw.read_text(encoding="utf-8").splitlines() if l.strip()]


def _repaired(response: dict) -> dict:
    """The response with its first call's arguments repaired, or a text call made real."""
    try:
        msg = dict(response["choices"][0]["message"])
    except (KeyError, IndexError, TypeError):
        return response
    calls = msg.get("tool_calls") or []
    if calls:
        fn = dict(calls[0].get("function") or {})
        fixed = repair_arguments(fn.get("arguments"))
        if fixed is None:
            return response
        fn["arguments"] = json.dumps(fixed)
        msg["tool_calls"] = [dict(calls[0], function=fn)] + list(calls[1:])
    else:
        found = call_from_text(msg.get("content"))
        if not found:
            return response
        msg["tool_calls"] = [{"function": {"name": found[0], "arguments": json.dumps(found[1])}}]
    return {"choices": [{"message": msg}]}


def repair_report(common, grade) -> dict:
    items = {i["idx"]: i for i in common.read_jsonl(common.OUT / "items_t2_single_v1.jsonl") if i["clean"]}
    out = {}
    for raw in sorted((common.OUT / "raw").glob("*.jsonl")):
        before = after = lenient_gain = 0
        for r in _rows(raw):
            it = items.get(r["idx"])
            if not it:
                continue
            a = grade.grade_item(it, r["response"])
            b = grade.grade_item(it, _repaired(r["response"]))
            before += a["strict"]
            after += b["strict"]
            lenient_gain += b["lenient"] and not a["lenient"]
        out[raw.stem] = {"strict_before": before, "strict_after": after, "lenient_gained": lenient_gain}
    return out


def shortlist_report(common, grade, shortlists, use_selector: bool) -> dict:
    sys.path.insert(0, str(ROOT / "src"))
    from agent_friday.services import tool_catalogue
    items = [i for i in common.read_jsonl(common.OUT / "items_t2_single_v1.jsonl") if i["clean"]]
    reg = shortlists.registry()
    gold = {i["idx"]: i["gold_name"] for i in items}

    # Each list is exactly what the ranker returns: a short list is not padded.
    rankers = {"BM25": {i["idx"]: [common.tool_name(t) for t in
                                   tool_catalogue.search(reg, common.user_text(i), k=max(KS))]
                        for i in items}}
    if use_selector:
        from agent_friday.services import tool_selector
        flat = [t.get("function") or t for t in reg]     # Friday's own tool shape: name, description
        sel = {}
        for i in items:     # it returns names, None when it has no opinion
            got = tool_selector.select(flat, common.user_text(i), k=max(KS)) or []
            sel[i["idx"]] = [n if isinstance(n, str) else common.tool_name(n) for n in got]
        rankers["SELECTOR"] = sel

    report = {"items": len(items), "recall": {}, "estimate": {}, "measured_bm25_12": {}}
    for name, ranked in rankers.items():
        report["recall"][name] = {"@%d" % k: round(recall(ranked, gold, k), 3) for k in KS}
    for oracle in sorted((common.OUT / "raw").glob("*__ORACLE-12__*.jsonl")):
        model = oracle.stem.split("__")[0]
        by = {r["idx"]: r for r in _rows(oracle)}
        outcome = {i: grade.grade_item(it, by[i]["response"])["strict"]
                   for i, it in ((x["idx"], x) for x in items) if i in by}
        g = {i: gold[i] for i in outcome}
        report["estimate"][model] = {name: {"@%d" % k: round(estimate(ranked, g, outcome, k), 3) for k in KS}
                                     for name, ranked in rankers.items()}
        report["estimate"][model]["ORACLE-12 measured"] = round(sum(outcome.values()) / len(outcome), 3)
        bm = common.OUT / "raw" / oracle.name.replace("ORACLE-12", "BM25-12")
        if bm.exists():
            rows = [r for r in _rows(bm) if r["idx"] in g]
            report["measured_bm25_12"][model] = round(
                sum(grade.grade_item(next(x for x in items if x["idx"] == r["idx"]), r["response"])["strict"]
                    for r in rows) / len(rows), 3)
    return report


def main(argv=None) -> int:
    # Importing Friday's services runs its start-up work against FRIDAY_HOME: never the owner's.
    home = tempfile.mkdtemp(prefix="harness-offline-home-")
    os.environ["FRIDAY_HOME"] = home
    import atexit
    import shutil
    atexit.register(shutil.rmtree, home, True)
    ap = argparse.ArgumentParser()
    ap.add_argument("--kit", required=True, type=Path, help="Friday-Models eval/bakeoff directory")
    ap.add_argument("--selector", action="store_true", help="also rank with tool_selector (loads MiniLM)")
    ap.add_argument("--json", type=Path)
    a = ap.parse_args(argv)
    common, grade, shortlists = _kit(a.kit.resolve())
    report = {"repair": repair_report(common, grade),
              "shortlist": shortlist_report(common, grade, shortlists, a.selector)}
    text = json.dumps(report, indent=1)
    if a.json:
        a.json.write_text(text, encoding="utf-8")
    print(text)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
