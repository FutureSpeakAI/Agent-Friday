"""Local file discovery — search_files (Stage A, partial Stage B).

Grounding: a user asks Friday to find their resume in Downloads. Without a
discovery verb in the registry — only read-by-exact-path — she guesses a
filename, fails, and asks the user to supply the exact name.

Live walk, not an index. The scoped roots are a few thousand files on an
SSD; a bounded os.walk resolves a name query well under a second. An index
would be a standing staleness bug ("the index says the file exists" is the
same lie as any subsystem reporting a stored belief instead of live state).

Privacy: the search itself is deterministic local code, no LLM in the loop.
Results are plain JSON handed back through the SAME single choke point every
tool result already passes through (_execute_tool -> the egress gate's
field-wise JSON descent), so a cloud seat sees fields gated exactly like any
other tool result and a local seat sees them ungated. Snippets gate on their
own content; paths/names pass unless they individually classify — no blanket
redaction, because a path is what the model needs to then call read_file.

Vault roots are excluded from the walk BY CONSTRUCTION, on every surface —
never descended into, regardless of query.
"""
from __future__ import annotations

import difflib
import fnmatch
import os
import time
from pathlib import Path

from agent_friday.services import credential_paths as _cred
from agent_friday.services import secret_patterns as _sp

_MAX_FILES_SCANNED = 4000        # entries examined for a name search
_MAX_CONTENT_CANDIDATES = 500    # files actually opened for a content search
_MAX_CONTENT_BYTES = 2 * 1024 * 1024
_TIME_BUDGET_S = 10.0
_DEFAULT_LIMIT = 20
_MAX_LIMIT = 100


def _home_roots() -> dict:
    from agent_friday.core import HOME, CREATIONS_DIR
    return {
        "documents": HOME / "Documents",
        "downloads": HOME / "Downloads",
        "desktop": HOME / "Desktop",
        "creations": CREATIONS_DIR,
    }


def _configured_roots() -> dict:
    roots = _home_roots()
    try:
        from agent_friday.core import _load_settings
        extra = (_load_settings() or {}).get("file_search_roots") or []
        for i, r in enumerate(extra):
            try:
                p = Path(str(r)).expanduser()
                # A configured root is a place to look, never a way into application
                # data, a sign-in store or Friday's own state (services/path_policy).
                from agent_friday.services import path_policy as _pp
                if _pp.resolve(str(p))[0] is None or _pp.off_limits_reason(p.resolve(strict=False), "read"):
                    continue
                roots[f"extra{i}"] = p
            except Exception:
                continue
    except Exception:
        pass
    try:  # folders the owner granted for reading (services/path_policy)
        from agent_friday.services import path_policy as _pp
        for g in _pp.grants():
            if "read" in (g.get("ops") or []):
                roots[g["id"]] = Path(g["root"])
    except Exception:
        pass
    return roots


def _vault_root() -> Path:
    from agent_friday.core import FRIDAY_DIR
    return Path(FRIDAY_DIR) / "vault"


def _is_within(path: Path, root: Path) -> bool:
    try:
        path.resolve().relative_to(root.resolve())
        return True
    except (ValueError, OSError):
        return False


def home_relative(raw: str) -> str:
    """A relative path, as the owner says it ("Documents/MVP Fixtures/notes.txt"),
    is a path in the owner's home, not in Friday's working folder.

    Live 12-07 (offline acceptance checks 3b and 5): FridayWeaver passed
    exactly that and read_file resolved it against the server's folder, so a
    real file came back as off limits. A searchable root's own name leads the
    way when it starts the path ("documents/x" is that root's x), else the
    home. Absolute, ~, drive, share and device paths are returned unchanged;
    every result is still judged by path_policy where it is used."""
    s = str(raw or "").strip()
    if (not s or s.startswith(("~", "\\\\", "//", "\\")) or os.path.isabs(s)
            or (len(s) > 1 and s[1] == ":")):
        return s
    parts = s.replace("\\", "/").split("/", 1)
    try:
        roots = _configured_roots()
        key = parts[0].strip().lower()
        if key in roots:
            base = roots[key]
            return str(base / parts[1]) if len(parts) > 1 and parts[1] else str(base)
        from agent_friday.core import HOME
        return str(Path(HOME) / s)
    except Exception:
        return s


def unique_by_name(name: str, budget_s: float = 1.5) -> Path | None:
    """The one file in the searchable roots called exactly `name`, or None
    (none, more than one, or the walk ran out of time).

    A model that found invoice_02.txt with search_files often asks read_file
    for the bare name (live 12-07, offline acceptance check 5). A bare name
    with exactly one owner is that file; with two it is a question, and the
    read fails as before. The same walk as search_files: vault, key material
    and off-limits folders are never entered."""
    want = str(name or "").strip()
    if not want or any(c in want for c in "/\\:") or want in (".", ".."):
        return None
    deadline = time.monotonic() + budget_s
    budget = {"scanned": 0, "truncated": False}
    hits = []
    for fp in _walk(list(_configured_roots().values()), deadline, budget):
        if fp.name.lower() == want.lower():
            hits.append(fp)
            if len(hits) > 1:
                return None
    return hits[0] if hits and not budget["truncated"] else None


def _resolve_root(root_arg: str | None) -> tuple[list[Path], str | None]:
    """Returns (roots_to_search, error_message). error_message is set (and
    roots empty) when `root_arg` names something outside the searchable set —
    every refusal this tool emits names its gate and the remedy, never a bare
    deny."""
    configured = _configured_roots()
    if not root_arg:
        return list(configured.values()), None
    key = root_arg.strip().lower()
    if key in configured:
        return [configured[key]], None
    # Accept an explicit path too, as long as it resolves inside one of the
    # configured roots — no arbitrary filesystem traversal via this verb. A
    # relative one ("Documents/MVP Fixtures/Invoices") is in the owner's home.
    try:
        p = Path(home_relative(root_arg)).expanduser().resolve()
        if any(_is_within(p, r) for r in configured.values()):
            return [p], None
    except Exception:
        pass
    names = ", ".join(sorted(configured.keys()))
    return [], (f"{root_arg!r} is not in the searchable roots ({names}); "
                f"add it via file_search_roots in Settings.")


def _vault_note() -> dict:
    vroot = _vault_root()
    count = 0
    if vroot.exists():
        try:
            count = sum(1 for _ in vroot.rglob("*") if _.is_file())
        except Exception:
            count = -1
    return {
        "searched": False,
        "document_count": max(count, 0),
        "note": ("vault is not searched by this tool"
                 + (f" — {count} vault document(s) exist; a local seat can "
                    f"search and summarize them" if count > 0 else "")),
    }


def _walk(roots: list[Path], deadline: float, budget: dict):
    vroot = _vault_root()
    for root in roots:
        if not root.exists():
            continue
        for dirpath, dirnames, filenames in os.walk(root):
            dp = Path(dirpath)
            if _is_within(dp, vroot):
                dirnames[:] = []
                continue
            # A junction or link can carry the walk into application data, a sign-in
            # store or Friday's own state: judged on where the folder really is
            # (services/path_policy, BD-26).
            try:
                from agent_friday.services import path_policy as _pp
                _real = dp.resolve(strict=False)
                if (not any(_pp._within(_real, d) for d in _pp.output_dirs())
                        and _pp.off_limits_reason(_real, "read")):
                    dirnames[:] = []
                    continue
            except Exception:
                dirnames[:] = []
                continue
            for name in filenames:
                if budget["scanned"] >= _MAX_FILES_SCANNED or time.monotonic() > deadline:
                    budget["truncated"] = True
                    return
                budget["scanned"] += 1
                fp = dp / name
                # Key material is never a search result by name or place; a
                # file is judged by what it holds only where it is opened, in
                # a content search (credential_paths).
                if _cred.check(fp, sniff=False):
                    continue
                yield fp


def _score_name(query: str, name: str) -> float:
    q, n = query.lower(), name.lower()
    if q == n:
        return 3.0
    if q and q in n:
        return 2.0
    return difflib.SequenceMatcher(None, q, n).ratio()


def _row(p: Path, snippet: str | None = None) -> dict:
    try:
        st = p.stat()
        size, mtime = st.st_size, st.st_mtime
    except Exception:
        size, mtime = None, None
    row = {"path": str(p), "name": p.name, "size": size, "mtime": mtime}
    if snippet is not None:
        row["snippet"] = snippet
    return row


def count_note(matched: int, shown: int, truncated: bool, what: str = "files") -> str:
    """One plain sentence a model can quote instead of counting rows.

    The rows are capped at `limit`, so counting them answers "how many" with
    the cap (live 12-07: FridayWeaver said 20 Desktop items, the cap, when
    there were 18). This says what the rows are a part of."""
    one = what[:-1] if what.endswith("s") else what
    noun = lambda n: one if n == 1 else what
    if truncated:
        return (f"At least {matched} {noun(matched)} matched before the search ran out of time "
                f"(not a total); {shown} shown.")
    if shown < matched:
        return (f"{matched} {noun(matched)} matched; showing the first {shown} "
                f"(the list is capped at {shown}, so {shown} is not the total).")
    return f"{matched} {noun(matched)} matched; all {shown} shown." if matched else f"No {what} matched."


def _hidden(entry) -> bool:
    if entry.name.startswith("."):
        return True
    try:  # Windows hidden/system (desktop.ini, thumbs.db): Explorer does not show them
        return bool(entry.stat(follow_symlinks=False).st_file_attributes & 0x6)
    except AttributeError:
        return False
    except OSError:
        return True


def _off_limits(p: Path) -> bool:
    """The walk's own rule (see _walk): judged on where the path really is."""
    try:
        from agent_friday.services import path_policy as _pp
        real = p.resolve(strict=False)
        return (not any(_pp._within(real, d) for d in _pp.output_dirs())
                and bool(_pp.off_limits_reason(real, "read")))
    except Exception:
        return True


def folder_counts(folder: Path, deadline: float | None = None) -> dict | None:
    """What sits DIRECTLY in `folder`, counted, as a file browser shows it.

    search_files walks into subfolders, so its matches are not "what is on my
    Desktop". When a search names one folder, this answers that question
    exactly. Hidden and system entries are left out, as Explorer does; the
    vault, key material and anything the walk may not enter are never counted,
    and a folder the walk may not enter is not counted at all."""
    files = folders = 0
    if _off_limits(folder):
        return None
    try:
        vroot = _vault_root()
        with os.scandir(folder) as it:
            for e in it:
                if deadline is not None and time.monotonic() > deadline:
                    return None
                if _hidden(e):
                    continue
                p = Path(e.path)
                if _is_within(p, vroot) or _cred.check(p, sniff=False) or _off_limits(p):
                    continue
                try:
                    if e.is_dir(follow_symlinks=False):
                        folders += 1
                    elif e.is_file(follow_symlinks=False):
                        files += 1
                except OSError:
                    continue
    except OSError:
        return None
    n = files + folders
    plural = lambda k, w: f"{k} {w}{'' if k == 1 else 's'}"
    return {"folder": str(folder), "items": n, "files": files, "folders": folders,
            "count": (f"{folder.name or folder} holds {plural(n, 'item')} directly: "
                      f"{plural(files, 'file')} and {plural(folders, 'folder')} "
                      f"(hidden and system files not counted).")}


def search_files(query: str = "", root: str | None = None,
                  content_query: str = "", newest_first: bool = True,
                  limit: int = _DEFAULT_LIMIT) -> dict:
    """Name/metadata search (Stage A) with optional bounded content search
    (Stage B — hollow for PDF/docx unless file_extraction is in use)."""
    limit = max(1, min(int(limit or _DEFAULT_LIMIT), _MAX_LIMIT))
    roots, err = _resolve_root(root)
    if err:
        return {"query": query, "results": [], "scanned": 0, "truncated": False,
                "error": err, "vault": _vault_note()}

    # Its own budget, or the calling seat's when that is sooner (a local seat
    # gives a tool 3 s, services/tool_deadline.py); either way what was found
    # by then comes back marked truncated.
    from agent_friday.services import tool_deadline
    deadline = tool_deadline.deadline(_TIME_BUDGET_S)
    budget = {"scanned": 0, "truncated": False}
    query = (query or "").strip()

    if content_query:
        return _search_content(roots, query, content_query, newest_first,
                                limit, deadline, budget)

    candidates = []
    for path in _walk(roots, deadline, budget):
        score = _score_name(query, path.name) if query else 1.0
        if not query or score >= 0.4:
            candidates.append((score, path))
    candidates.sort(key=lambda t: (-t[0], -t[1].stat().st_mtime if newest_first else 0))
    rows = [_row(p) for _, p in candidates[:limit]]
    # A search of one named folder also says what is directly in it: the
    # matches include files inside its subfolders, which is not the answer to
    # "how many things are on my Desktop".
    here = folder_counts(roots[0], deadline) if root and len(roots) == 1 else None
    return {
        **({"in_this_folder": here} if here else {}),
        "query": query,
        # The count first, so a reader that stops early still has it.
        "count": count_note(len(candidates), len(rows), budget["truncated"]),
        "matched": len(candidates), "shown": len(rows),
        "results": rows, "scanned": budget["scanned"],
        "truncated": budget["truncated"],
        "roots_searched": [str(r) for r in roots],
        "vault": _vault_note(),
        **({"receipt": f"scanned {budget['scanned']} of the searchable roots "
                        f"before the time/entry budget — narrow the query or "
                        f"name a root"} if budget["truncated"] else {}),
    }


def _held_raw_record(path) -> bool:
    try:
        from agent_friday.services import file_grants
        if not file_grants.raw_record_kind(path):
            return False
        sha = file_grants.file_sha256(path)
        if sha is None:
            return True
        c = file_grants.check_grant(path, sha256_hex=sha)
        return not (c.state == "active" and c.grant_kind == "file")
    except Exception:
        return True


def _search_content(roots, query, content_query, newest_first, limit, deadline, budget):
    from agent_friday.services.file_extraction import extract_text
    cq = content_query.lower()
    candidates = []
    examined = 0
    for path in _walk(roots, deadline, budget):
        if query and _score_name(query, path.name) < 0.4:
            continue
        if examined >= _MAX_CONTENT_CANDIDATES or time.monotonic() > deadline:
            budget["truncated"] = True
            break
        try:
            if path.stat().st_size > 20 * _MAX_CONTENT_BYTES:
                continue
        except Exception:
            continue
        examined += 1
        result = extract_text(path)
        if result.text is None:
            continue
        text = result.text[: _MAX_CONTENT_BYTES]
        if _sp.contains_key_material(text):
            continue        # a key, whatever it is called, is never a snippet
        # KNOWN GAP: a content-search snippet does NOT yet feed the grant
        # registry. Calling file_grants.on_file_read here would run before
        # this handler's JSON result is PII-scrubbed by the generic post-tool
        # hook — the same order-of-operations bug read_file avoids via
        # _hook_file_grant_registration (see agent.py). Doing the
        # equivalent fix here needs a JSON-aware post-hook that re-walks
        # results[].snippet against results[].path after scrubbing, which is
        # real additional work, not a one-line move. Until then: a granted
        # file's full read passes; its content-search snippet still gates
        # normally. Safe (fails toward gating, not toward leaking) but
        # incomplete — do not remove this comment when closing the gap.
        if _held_raw_record(path):
            # A mail archive or statement is not searched inside without the
            # owner's yes for that file (owner decision O7): even "it contains
            # this word" says what is in it.
            continue
        idx = text.lower().find(cq)
        if idx == -1:
            continue
        start = max(0, idx - 80)
        snippet = _cred.redact_secrets(text[start:idx + len(content_query) + 80].strip())
        candidates.append((path, snippet))
    candidates.sort(key=lambda t: -t[0].stat().st_mtime if newest_first else 0)
    rows = [_row(p, snippet=s) for p, s in candidates[:limit]]
    out = {
        "query": query, "content_query": content_query,
        "count": count_note(len(candidates), len(rows), budget["truncated"]),
        "matched": len(candidates), "shown": len(rows), "results": rows,
        "scanned": budget["scanned"], "examined": examined,
        "truncated": budget["truncated"],
        "roots_searched": [str(r) for r in roots],
        "vault": _vault_note(),
    }
    if budget["truncated"]:
        out["receipt"] = (f"scanned {budget['scanned']} of the searchable roots, "
                           f"examined {examined} candidates' content before the "
                           f"time budget — narrow the query or name a root")
    return out
