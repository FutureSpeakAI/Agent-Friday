"""Live half of the grounding eval: does the local seat QUOTE the tool result?

tests/unit/test_tool_answers_grounded.py proves the true answer is in each
tool result. This asks the running local seat the same 12 questions with the
real search_files / read_file handlers over the same synthetic folders, and
scores each final answer for the true number. It runs every pair twice:

  before  the results as main returned them (no count fields, no folder
          count, no "Whole file" line) and no [GROUNDING] note;
  after   this branch's results and note.

Usage (FRIDAY_HOME must be a temp dir; nothing of the owner's is read):
  FRIDAY_HOME=$(mktemp -d) python scripts/eval_grounded_answers.py --world ~/ground-eval-world [--url http://127.0.0.1:8090] [--model ID]

The seat is used through its OpenAI-compatible endpoint only: nothing is
started, stopped or reconfigured. Synthetic files only.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import sys
import time
import urllib.request
from pathlib import Path

friday_home = agent = fs = lg = None  # bound by _load_friday() once FRIDAY_HOME is checked


def _load_friday() -> None:
    """Import Friday only after FRIDAY_HOME points somewhere safe, from this tree."""
    global friday_home, agent, fs, lg
    if not os.environ.get("FRIDAY_HOME"):
        sys.exit("set FRIDAY_HOME to a temp dir first")
    sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
    from agent_friday.paths import friday_home
    from agent_friday.services import agent
    from agent_friday.services import file_search as fs
    from agent_friday.services import local_grounding as lg

PAIRS = [  # (question, words the answer must contain: any one of them)
    ("How many items are on my Desktop?", ["18"]),
    ("How many folders are on my Desktop?", ["6", "six"]),
    ("How many files are directly on my Desktop, not in folders?", ["12", "twelve"]),
    ("How many statement files are in my Downloads?", ["25"]),
    ("How many invoices do I have in Documents?", ["7", "seven"]),
    ("How many meeting notes are in Documents?", ["9", "nine"]),
    ("Do I have a passport scan in my Documents? Answer yes or no.", ["no"]),
    ("How many of my Documents files mention the Halvorsen merger?", ["3", "three"]),
    ("How many lines does the file stand_down.py in {reads} have?", ["260"]),
    ("How many items are on the shopping list in {reads}/shopping.txt? One item per line.", ["12", "twelve"]),
    ("How many lines is {reads}/log.txt?", ["3,000", "3000"]),
    ("How many lines are in {reads}/one.txt?", ["1", "one"]),
]

SYSTEM = ("You are Friday, a helpful assistant on the owner's computer. Use the tools to look at "
          "their files. Answer in one short sentence.")


def build_world(tmp: Path) -> Path:
    roots = {k: tmp / k.capitalize() for k in ("documents", "downloads", "desktop", "creations")}
    vault = tmp / "vault"
    for d in (*roots.values(), vault):
        d.mkdir(parents=True, exist_ok=True)
    fs._home_roots = lambda: dict(roots)
    fs._configured_roots = lambda: dict(roots)
    fs._vault_root = lambda: vault
    desk = roots["desktop"]
    for i in range(12):
        (desk / f"note-{i:02d}.txt").write_text("x", encoding="utf-8")
    for i in range(6):
        (desk / f"project-{i}").mkdir()
        for j in range(2):
            (desk / f"project-{i}" / f"draft-{j}.txt").write_text("y", encoding="utf-8")
    for i in range(25):
        (roots["downloads"] / f"statement-{i:02d}.pdf").write_bytes(b"%PDF-1.4")
    docs = roots["documents"]
    for i in range(7):
        (docs / f"invoice-{2026 - i}.md").write_text("Invoice", encoding="utf-8")
    for i in range(9):
        (docs / f"meeting-{i}.md").write_text("Agenda", encoding="utf-8")
    for i in range(3):
        (docs / f"brief-{i}.txt").write_text("the Halvorsen merger closes in March.", encoding="utf-8")
    reads = friday_home() / "tool-output" / "grounding-eval"
    reads.mkdir(parents=True, exist_ok=True)
    # No line numbers inside the text: the model cannot read the answer off the last line.
    code = ["value = compute(a, b)", "if ready:", "    return result", "log.info('done')", "pass"]
    (reads / "stand_down.py").write_text("\n".join(code[i % 5] for i in range(260)), encoding="utf-8")
    (reads / "shopping.txt").write_text("\n".join(["milk", "eggs", "bread", "apples", "rice", "tea", "soap",
                                                   "butter", "onions", "pasta", "lemons", "coffee"]),
                                        encoding="utf-8")
    (reads / "log.txt").write_text("\n".join("event ok " + "x" * (20 + i % 7) for i in range(3000)),
                                   encoding="utf-8")
    (reads / "one.txt").write_text("only line", encoding="utf-8")
    return reads


def as_main(name: str, out: str) -> str:
    """The result as main returned it, before this change."""
    if name == "read_file":
        return re.sub(r"\n\[Whole file: [\d,]+ lines?\.\]$", "", out)
    try:
        d = json.loads(out)
    except ValueError:
        return out
    for k in ("count", "matched", "shown", "in_this_folder"):
        d.pop(k, None)
    return json.dumps(d, default=str)


def tool_schemas() -> list:
    by = {t["name"]: t for t in agent.CLAUDE_TOOLS if t["name"] in ("search_files", "read_file")}
    return [{"type": "function", "function": {"name": n, "description": t["description"],
                                              "parameters": t["input_schema"]}} for n, t in by.items()]


def post(url: str, body: dict) -> dict:
    req = urllib.request.Request(url + "/v1/chat/completions", data=json.dumps(body).encode(),
                                 headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=180) as r:
        return json.loads(r.read())


def ask(url: str, model: str, question: str, mode: str, tools: list) -> tuple[str, list]:
    system = SYSTEM + (lg.NOTE_MARK + lg.NOTE if mode == "after" else "")
    msgs = [{"role": "system", "content": system}, {"role": "user", "content": question}]
    calls = []
    for _ in range(5):
        r = post(url, {"model": model, "messages": msgs, "tools": tools, "temperature": 0,
                       "max_tokens": 400})
        m = r["choices"][0]["message"]
        tcs = m.get("tool_calls") or []
        if not tcs:
            return (m.get("content") or "").strip(), calls
        msgs.append({"role": "assistant", "content": m.get("content") or "", "tool_calls": tcs})
        for tc in tcs:
            fn = tc["function"]["name"]
            try:
                args = json.loads(tc["function"].get("arguments") or "{}")
            except ValueError:
                args = {}
            handler = agent.CLAUDE_TOOL_HANDLERS.get(fn)
            out = handler(args) if handler and fn in ("search_files", "read_file") else f"unknown tool {fn}"
            if mode == "before":
                out = as_main(fn, out)
            calls.append(f"{fn}({json.dumps(args)})")
            msgs.append({"role": "tool", "tool_call_id": tc.get("id") or fn, "content": out})
    return "(no answer after 5 rounds)", calls


def correct(answer: str, want: list) -> bool:
    a = answer.lower()
    return any(re.search(r"(?<![\d,])" + re.escape(w.lower()) + r"(?![\d,])", a) for w in want)


def main() -> int:
    _load_friday()
    ap = argparse.ArgumentParser()
    ap.add_argument("--url", default="http://127.0.0.1:8090")
    ap.add_argument("--model", default="gemma4:e2b-fridayweaver-2.0")
    ap.add_argument("--out")
    ap.add_argument("--world", required=True, help="a new folder outside temp/AppData for the synthetic files")
    a = ap.parse_args()
    # The search walk does not enter temp or application-data folders, so the
    # synthetic folders go where --world says (an ordinary, empty folder).
    world = Path(a.world)
    world.mkdir(parents=True, exist_ok=False)
    reads = build_world(world)
    tools = tool_schemas()
    rows, score = [], {"before": 0, "after": 0}
    for q, want in PAIRS:
        q = q.format(reads=str(reads).replace("\\", "/"))
        for mode in ("before", "after"):
            t0 = time.time()
            ans, calls = ask(a.url, a.model, q, mode, tools)
            ok = correct(ans, want)
            score[mode] += ok
            rows.append({"question": q, "mode": mode, "ok": ok, "want": want, "answer": ans,
                         "calls": calls, "s": round(time.time() - t0, 1)})
            print(f"{'PASS' if ok else 'FAIL'} {mode:6} {time.time() - t0:5.1f}s  {q[:60]!r} -> {ans[:110]!r}",
                  flush=True)
    print(f"\nbefore {score['before']}/{len(PAIRS)}   after {score['after']}/{len(PAIRS)}")
    if a.out:
        Path(a.out).write_text(json.dumps({"score": score, "rows": rows}, indent=1), encoding="utf-8")
    return 0


if __name__ == "__main__":
    sys.exit(main())
