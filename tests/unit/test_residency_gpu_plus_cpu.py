"""A seat placed partly on the processor ("gpu:0+cpu") must not stop Friday's boot.

Live 12-04 .. 12-05: every Friday start printed
"Residency: planning/binding failed (invalid literal for int() with base 10: '0+cpu')"
and returned before setting the Arbiter, so no local seat (FridayWeaver 2.0) was ever
launched and every local turn fell through to an Ollama that is not running.

The planner writes a partial placement as "gpu:N+cpu" (residency_policy heavy_hitter,
model_fit), and three readers took the card index with int(device.split(":")[1]).
Synthetic entries and seats only.
"""
from __future__ import annotations

import inspect

from agent_friday.services import residency_policy as rp


def test_the_card_index_reads_both_device_forms():
    assert rp._gpu_index("gpu:0") == 0
    assert rp._gpu_index("gpu:1+cpu") == 1
    assert rp._gpu_index("cpu") is None
    assert rp._gpu_index(None) is None
    assert rp._gpu_index("gpu:") is None


def test_an_override_replacing_a_partly_offloaded_seat_gives_its_card_space_back():
    seats = {"interactive_brain": {"role": "interactive_brain", "model_id": "fixture-old",
                                   "device": "gpu:0+cpu", "vram_mib": 3000, "status": "pinned"}}
    entry = {"model_id": "fixture-new", "backend": "llama-server", "can_generate": True,
             "is_embedding": False, "modalities": ["completion", "tools"], "context_window": 32768,
             "measured": [], "artifact_bytes": 4_000_000_000, "params_total_b": 4.0}
    seen = {}

    free = {0: 2000}

    def sized(e, role, status, **kw):
        seen["idx"] = kw.get("idx")
        seen["free_while_sizing"] = free[0]
        return None, None

    rp._apply_overrides(seats, [], {"interactive_brain": "fixture-new"}, [entry], free, {0: 2000}, 0,
                        sized=sized, small=lambda e: True)
    assert seen["idx"] == 0, "the card the old seat sat on is the one offered back"
    assert seen["free_while_sizing"] == 5000, "its 3000 MiB was on that card while the new seat was sized"
    assert free[0] == 2000, "nothing placed, so the give-back is taken again"


def test_no_reader_parses_the_card_index_by_hand():
    src = inspect.getsource(rp)
    assert 'split(":")[1]' not in src, "use _gpu_index: a 'gpu:N+cpu' device has no plain integer after the colon"


def _function_source(path, name):
    """A module-level function's source, read from the file without importing it.

    Importing agent_friday.server registers its blueprints on the shared Flask
    app; once an earlier test has served a request, Flask refuses that
    ("register_blueprint can no longer be called"), so the import made this
    test pass or fail by suite order (b178, 12-06).
    """
    import ast
    text = path.read_text(encoding="utf-8")
    for node in ast.parse(text).body:
        if isinstance(node, ast.FunctionDef) and node.name == name:
            return ast.get_source_segment(text, node)
    raise AssertionError("%s not found in %s" % (name, path))


def test_a_planning_failure_reaches_friday_log_not_only_stdout():
    import pathlib
    server_py = pathlib.Path(rp.__file__).resolve().parent.parent / "server.py"
    src = _function_source(server_py, "_residency_boot")
    i = src.index("planning/binding failed")
    assert "logging.getLogger(\"friday.residency\")" in src[i:i + 600]
