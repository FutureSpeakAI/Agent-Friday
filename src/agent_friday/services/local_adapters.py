"""Friday's own adapters, offered where their pinned files already are on this computer.

FridayWeaver 2.0 (FW2 r1, a LoRA on Gemma 4 E2B) has no public download. It is listed in
resources/local_adapters.json with the exact bytes and sha256 of its base and adapter. When both are on this
computer, the Models screen shows it as "found on this computer" with an Add button, and Add registers it
through the model store (base + `lora`, the serve flags its seat was measured with), so it becomes an
installed local model like any other: the picker, Settings, and "switch to FridayWeaver" by voice.

Nothing is downloaded or copied, and only these pinned files are ever registered. Finding is cheap: the base
is matched by exact size and the 12 MB adapter by full sha256 (cached per path, size and mtime). Add hashes
the base in full before anything is written.
"""
from __future__ import annotations

import hashlib
import json
import threading
from pathlib import Path
from typing import Dict, List, Optional

SPEC_FILE = Path(__file__).resolve().parents[1] / "resources" / "local_adapters.json"
_SEARCH_DEPTH = 4                      # bench/<run>/<sub>/<file>
_hash_cache: Dict[tuple, str] = {}
_lock = threading.Lock()


def specs() -> List[dict]:
    return json.loads(SPEC_FILE.read_text(encoding="utf-8")).get("adapters") or []


def spec(adapter_id: str) -> Optional[dict]:
    return next((s for s in specs() if s.get("id") == adapter_id), None)


def _home() -> Path:
    from agent_friday.paths import friday_home
    return Path(friday_home())


def reset_hash_cache() -> None:
    with _lock:
        _hash_cache.clear()


def _sha256(path: Path) -> str:
    st = path.stat()
    key = (str(path), st.st_size, int(st.st_mtime))
    with _lock:
        hit = _hash_cache.get(key)
    if hit:
        return hit
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for block in iter(lambda: f.read(1 << 20), b""):
            h.update(block)
    out = h.hexdigest()
    with _lock:
        _hash_cache[key] = out
    return out


def _candidates(name: str) -> List[Path]:
    root = _home()
    out = []
    gg = root / "runtime" / "models" / "gguf" / name
    if gg.is_file():
        out.append(gg)
    bench = root / "bench"
    if bench.is_dir():
        for depth in range(1, _SEARCH_DEPTH + 1):
            out.extend(p for p in bench.glob("/".join(["*"] * (depth - 1) + [name])) if p.is_file())
    return out


def _find_file(entry: dict, *, full_hash: bool) -> Optional[Path]:
    for p in _candidates(entry["file"]):
        try:
            if entry.get("bytes") and p.stat().st_size != int(entry["bytes"]):
                continue
            if full_hash and _sha256(p) != entry["sha256"]:
                continue
            return p
        except OSError:
            continue
    return None


def _installed_ids() -> set:
    try:
        from agent_friday.services import model_store
        return set(model_store.all_models().keys())
    except Exception:
        return set()


def _store_register(model_id, path, **kw):
    from agent_friday.services import model_store
    return model_store.register(model_id, path, **kw)


def found() -> List[dict]:
    """Every adapter whose pinned files are on this computer: base by size, adapter by sha256."""
    installed = _installed_ids()
    out = []
    for s in specs():
        base = _find_file(s["base"], full_hash=False)
        adapter = _find_file(s["adapter"], full_hash=True)
        if base is None or adapter is None:
            continue
        mm = _find_file(s["mmproj"], full_hash=False) if s.get("mmproj") else None
        out.append({"id": s["id"], "label": s.get("label") or s["id"], "spec": s,
                    "base_path": str(base), "adapter_path": str(adapter),
                    "mmproj_path": str(mm) if mm else None,
                    "bytes": base.stat().st_size + adapter.stat().st_size,
                    "installed": s["id"] in installed})
    return out


def add(adapter_id: str) -> dict:
    """Register one found adapter in the model store. Hashes the base in full first."""
    hit = next((f for f in found() if f["id"] == adapter_id), None)
    if hit is None:
        return {"ok": False, "error": "%s is not on this computer with its pinned files" % adapter_id}
    if hit["installed"]:
        return {"ok": True, "already": True, "id": adapter_id}
    s = hit["spec"]
    base = Path(hit["base_path"])
    if _sha256(base) != s["base"]["sha256"]:
        return {"ok": False, "error": "the base file on this computer is not the pinned one (sha256 differs)"}
    mm = hit.get("mmproj_path")
    if mm and _sha256(Path(mm)) != s["mmproj"]["sha256"]:
        mm = None
    serve = s.get("serve") or {}
    _store_register(s["id"], base, lora=hit["adapter_path"], mmproj=mm, label=s.get("label"),
                    sha256=s["base"]["sha256"], serve_args=list(serve.get("serve_args") or []),
                    serve_num_ctx=serve.get("serve_num_ctx"),
                    origin={"publisher": s.get("publisher"), "adapter_sha256": s["adapter"]["sha256"],
                            "source": "found_on_this_computer"})
    return {"ok": True, "id": s["id"], "label": s.get("label")}


def catalogue_entries() -> List[dict]:
    """Found-but-not-added adapters as shortlist-shaped entries for the Models screen, with an Add action."""
    out = []
    for f in found():
        if f["installed"]:
            continue
        s = f["spec"]
        out.append({"id": s["id"], "label": s.get("label") or s["id"], "publisher": s.get("publisher"),
                    "roles": s.get("roles") or ["brain"], "runtime": "llama.cpp",
                    "source": "found_on_this_computer", "add_local": True,
                    "generation_note": s.get("about"),
                    "serve": {"serve_num_ctx": (s.get("serve") or {}).get("serve_num_ctx")},
                    "files": [{"file": s["base"]["file"] + " + " + s["adapter"]["file"],
                               "packing": "Q8_0 + LoRA", "bytes": f["bytes"], "default": True}],
                    "companions": ([{"file": s["mmproj"]["file"], "kind": "mmproj", "bytes": s["mmproj"]["bytes"]}]
                                   if f.get("mmproj_path") else [])})
    return out
