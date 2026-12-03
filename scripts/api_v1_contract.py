"""Write or check docs/api/v1.json, the checked-in copy of the /api/v1 contract (routes/api_v1.contract).

  python scripts/api_v1_contract.py          # check: exit 1 if the file differs from the code
  python scripts/api_v1_contract.py --write  # write it

It imports agent_friday, so run it with FRIDAY_HOME set to an empty folder when Friday's own home must not be read.
tests/api/test_api_v1.py::test_the_checked_in_contract_matches holds the same rule in the suite.
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / "src"))
OUT = REPO / "docs" / "api" / "v1.json"


def render() -> str:
    from agent_friday.routes import api_v1
    return json.dumps(api_v1.contract(), indent=2, ensure_ascii=False, sort_keys=False) + "\n"


def main(argv) -> int:
    text = render()
    if "--write" in argv:
        OUT.parent.mkdir(parents=True, exist_ok=True)
        OUT.write_text(text, encoding="utf-8", newline="\n")
        print("wrote", OUT.relative_to(REPO))
        return 0
    have = OUT.read_text(encoding="utf-8") if OUT.exists() else ""
    if have != text:
        print("docs/api/v1.json differs from routes/api_v1.py: run with --write")
        return 1
    print("docs/api/v1.json matches")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
