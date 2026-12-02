#!/usr/bin/env python3
"""Copy the generated brand tokens into the phone or tablet repo (NS-45.1-1, spec SHARED_LOOK_STORM section 4.1).

    python scripts/copy_brand_tokens.py <path to a friday-phone or friday-tablet worktree> [--write]

Without --write it only says what it would write. Each file it writes is generated from brand.py at that moment, so
it carries the JSON's sha256; the check in each repo then fails when its copy is stale. It refuses a folder that is
not a git checkout. Run it in a worktree, never in someone's live checkout.

Stdlib only; brand.py is loaded by path, so the application package is not imported.
"""
from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent

#: Where each repo keeps them: the Compose object with the app code, the XML with the app resources, the JSON as
#: an asset the checks read.
TARGETS = (
    ("app/src/main/java/ai/futurespeak/friday/tokens/FridayTokens.kt", "compose_kotlin"),
    ("app/src/main/res/values/friday_tokens.xml", "android_values_xml"),
    ("app/src/main/assets/friday_tokens.json", "tokens_json"),
)


def _brand():
    spec = importlib.util.spec_from_file_location("_brand_for_copy", REPO_ROOT / "src" / "agent_friday" / "brand.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def copy_into(target, write: bool = False) -> list:
    """The paths (relative to `target`) written, or that would be written without `write`."""
    target = Path(target)
    if not (target / ".git").exists():
        raise ValueError(f"{target} is not a git checkout")
    brand = _brand()
    out = []
    for rel, fn in TARGETS:
        if write:
            path = target / rel
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(getattr(brand, fn)().encode("utf-8"))
        out.append(rel)
    return out


def main(argv=None) -> int:
    argv = sys.argv[1:] if argv is None else argv
    paths = [a for a in argv if a != "--write"]
    if len(paths) != 1:
        print(__doc__, file=sys.stderr)
        return 2
    try:
        done = copy_into(paths[0], write="--write" in argv)
    except ValueError as e:
        print(f"[brand-copy] {e}", file=sys.stderr)
        return 2
    verb = "wrote" if "--write" in argv else "would write"
    for rel in done:
        print(f"[brand-copy] {verb} {rel}")
    print(f"[brand-copy] sha256 {_brand().token_hash()}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
