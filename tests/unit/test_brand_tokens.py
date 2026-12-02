"""The brand has one source of truth, and the shipped surfaces read it.

Codify, never invent: every value asserted here is one the product already
shipped before the tokens existed. The reserved status hues do not move.
"""
from __future__ import annotations

import importlib.util
import re
import struct
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
UI_FILES = ("index.html", "ui_parts/head.html")


def _load(path: Path, name: str):
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


@pytest.fixture(scope="module")
def brand():
    return _load(ROOT / "src" / "agent_friday" / "brand.py", "_brand_under_test")


@pytest.fixture(scope="module")
def guard():
    return _load(ROOT / "scripts" / "check_brand_tokens.py", "_guard_under_test")


def _read(rel: str) -> str:
    return (ROOT / rel).read_text(encoding="utf-8")


# -- the reserved hues are the shipped values ----------------------------------
def test_reserved_status_hues_are_the_shipped_values(brand):
    assert brand.OK == "#00ff80"
    assert brand.WARN == "#f59e0b"
    assert brand.DENY == "#ff0080"
    assert brand.ERROR == "#ef4444"
    assert brand.CYAN == "#00d4ff"
    assert brand.TRIAD == ("#00d4ff", "#7b61ff", "#ff00ff")
    assert brand.WORDMARK_AMBER == brand.WARN


def test_no_category_colour_is_invented(brand):
    """Scoped colours already in the UI are the only non-status hues tokenised."""
    shipped = {"#a78bfa", "#2dd4bf", "#f472b6", "#7a8699", "#60a5fa", "#d6c7a1"}
    hexes = {v.lower() for v in brand.TOKENS.values() if re.fullmatch(r"#[0-9a-fA-F]{6}", v)}
    known = {brand.CYAN, brand.VIOLET, brand.MAGENTA, brand.OK, brand.WARN, brand.DENY,
             brand.ERROR, brand.SURFACE}
    assert hexes - {h.lower() for h in known} == shipped


# -- the HTML block is generated, so it is byte-identical ----------------------
@pytest.mark.parametrize("rel", UI_FILES)
def test_html_token_block_is_byte_identical_to_the_generated_block(brand, rel):
    text = _read(rel)
    start = text.index(f"/* {brand.BEGIN_MARKER}")
    end = text.index(f"/* {brand.END_MARKER} */") + len(f"/* {brand.END_MARKER} */")
    assert text[start:end] == brand.css_root_block()


def test_the_two_ui_files_carry_the_same_block():
    blocks = []
    for rel in UI_FILES:
        text = _read(rel)
        blocks.append(text[text.index("brand-tokens:begin"):text.index("brand-tokens:end")])
    assert blocks[0] == blocks[1]


# -- the guard ------------------------------------------------------------------
def test_guard_passes_on_the_repository(guard):
    assert guard.find_problems(ROOT) == []


def test_guard_flags_a_drifted_block(guard, tmp_path):
    _stage_tree(tmp_path)
    p = tmp_path / "index.html"
    p.write_text(p.read_text(encoding="utf-8").replace("--fr-ok: #00ff80;", "--fr-ok: #00ff66;"),
                 encoding="utf-8")
    problems = guard.find_problems(tmp_path)
    assert any("index.html" in x and "differs" in x for x in problems), problems


def test_guard_flags_a_private_colour_table(guard, tmp_path):
    _stage_tree(tmp_path)
    p = tmp_path / "src" / "agent_friday" / "services" / "connectors.py"
    p.write_text(p.read_text(encoding="utf-8") + '\n_X = {"connected": "#22c55e"}\n', encoding="utf-8")
    problems = guard.find_problems(tmp_path)
    assert any("connectors.py" in x and "#22c55e" in x for x in problems), problems


def test_guard_flags_an_orbitron_that_falls_back_to_monospace(guard, tmp_path):
    _stage_tree(tmp_path)
    p = tmp_path / "index.html"
    p.write_text(p.read_text(encoding="utf-8") + "\n<style>.x{font-family:'Orbitron',monospace}</style>\n",
                 encoding="utf-8")
    problems = guard.find_problems(tmp_path)
    assert any("Orbitron" in x for x in problems), problems


def test_guard_flags_a_second_status_dot_definition(guard, tmp_path):
    _stage_tree(tmp_path)
    p = tmp_path / "index.html"
    p.write_text(p.read_text(encoding="utf-8") + "\n.status-dot { width:6px; }\n",
                 encoding="utf-8")
    problems = guard.find_problems(tmp_path)
    assert any("status-dot" in x for x in problems), problems


def _stage_tree(dst: Path) -> None:
    """A minimal copy of the files the guard reads."""
    import shutil
    for rel in ("index.html", "ui_parts/head.html", "ui_parts/app.html",
                "ui_parts/styles_and_scene.html", "src/agent_friday/brand.py",
                "src/agent_friday/core/__init__.py",
                "src/agent_friday/notifications_engine.py",
                "src/agent_friday/services/connectors.py",
                "src/agent_friday/services/ptt_indicator.py",
                "src/agent_friday/services/google_accounts.py",
                "src/agent_friday/services/showcase_engine.py"):
        src = ROOT / rel
        if src.is_file():
            (dst / rel).parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(src, dst / rel)


# -- Python dicts read brand with meaning-correct roles ----------------------------
def test_connector_status_colours_follow_the_meaning(brand):
    from agent_friday.services import connectors as c
    m = c._STATUS_COLORS
    assert m["connected"] == brand.OK
    assert m["error"] == brand.ERROR            # a failure is error red
    assert m["blocked_by_policy"] == brand.DENY  # a refusal is deny magenta
    assert m["connecting"] == brand.VIOLET       # work in progress is violet
    assert m["connecting"] != brand.WARN         # amber only means "needs you"
    assert m["degraded"] == brand.WARN
    assert m["disconnected"] == brand.NEUTRAL == m["unknown"]
    assert m["needs_setup"] == brand.WARN


def test_notification_priority_colours_follow_the_meaning(brand):
    from agent_friday import notifications_engine as n
    p = n.PRIORITY_COLORS
    assert p["critical"] == brand.WARN
    assert p["high"] == brand.CYAN
    assert p["medium"] == brand.VIOLET_SOFT
    assert p["low"] == brand.NEUTRAL


def test_push_to_talk_colours_follow_the_meaning(brand):
    from agent_friday.services import ptt_indicator as p
    c = p._COLOR
    assert c["error"] == brand.ERROR
    assert c["recording"] == brand.CYAN
    assert c["done"] == brand.OK
    assert c["thinking"] == brand.VIOLET
    assert c["clipboard"] == brand.WARN
    assert c["idle"] == brand.NEUTRAL == c["arming"]


def test_account_palette_and_showcase_read_brand(brand):
    from agent_friday.services import google_accounts as g, showcase_engine as s
    assert tuple(g._PALETTE) == brand.ACCOUNT_PALETTE
    assert s._ACCENT == brand.CYAN and s._ACCENT2 == brand.VIOLET_SOFT
    assert (s._BG, s._PANEL, s._TEXT, s._MUTED) == (
        brand.PAGE_BG, brand.PAGE_PANEL, brand.PAGE_TEXT, brand.PAGE_MUTED)


# -- the UI ------------------------------------------------------------------------
def _resolve(value: str, tokens: dict) -> str:
    m = re.fullmatch(r"var\((--fr-[\w-]+)\)", value.strip())
    return tokens[m.group(1)] if m else value.strip()


def _decls(text: str, selector_regex: str) -> dict:
    m = re.search(selector_regex + r"\s*\{([^}]*)\}", text)
    assert m, selector_regex
    return {k: v.strip() for k, v in re.findall(r"(--[\w-]+)\s*:\s*([^;]+);", m.group(1))}


@pytest.mark.parametrize("rel", UI_FILES)
def test_scoped_sets_point_at_tokens_with_their_shipped_values(brand, rel):
    text = _read(rel)
    t = brand.TOKENS
    news = _decls(text, r"\.news-ws")
    shipped = {"--c-tech": "#00d4ff", "--c-politics": "#60a5fa", "--c-local": "#d6c7a1",
               "--c-business": "#a78bfa", "--c-science": "#2dd4bf", "--c-media": "#f472b6"}
    assert {k: _resolve(news[k], t) for k in shipped} == shipped
    assert all(news[k].startswith("var(--fr-") for k in shipped)


def test_settings_scope_reads_tokens_and_danger_is_error_red(brand):
    text = _read("index.html")
    st = _decls(text, r"\.st-root")
    t = brand.TOKENS
    assert _resolve(st["--st-accent"], t) == "#00d4ff"
    assert _resolve(st["--st-warn"], t) == "#f59e0b"
    assert _resolve(st["--st-ok"], t) == "#00ff80"
    assert _resolve(st["--st-danger"], t) == "#ef4444"
    assert st["--st-danger"] == "var(--fr-error)"
    assert "'Inter'" in _resolve(st["--st-font"], t)


@pytest.mark.parametrize("rel", UI_FILES)
def test_status_dot_is_defined_once_and_covers_every_status(rel):
    text = _read(rel)
    bases = re.findall(r"(?m)^\s*\.status-dot\s*\{([^}]*)\}", text)
    assert len(bases) == 1, "one base .status-dot rule"
    assert "width: 8px" in bases[0].replace("width:8px", "width: 8px")
    for name in ("connected", "degraded", "connecting", "error", "disconnected", "needs_setup",
                 "blocked_by_policy", "unknown", "green", "yellow", "red"):
        assert re.search(r"\.status-dot\.%s\b" % name, text), name
    rules = "\n".join(re.findall(r"(?m)^\s*\.status-dot[^\n]*$", text))
    for legacy in ("#00ff66", "#ff0033", "#ffcc00", "#666"):
        assert legacy not in rules, legacy


@pytest.mark.parametrize("rel", UI_FILES)
def test_body_font_is_inter_not_helvetica(rel):
    text = _read(rel)
    m = re.search(r"(?m)^\s*body\s*\{([^}]*)\}", text)
    assert m and "font-family: var(--fr-font-body)" in m.group(1)
    assert "Helvetica" not in m.group(1)


def test_login_page_is_inter_and_orbitron_falls_back_to_sans_serif():
    from agent_friday.core import LOGIN_HTML
    assert "Orbitron',monospace" not in LOGIN_HTML and "Orbitron\",monospace" not in LOGIN_HTML
    body = re.search(r"body\{[^}]*\}", LOGIN_HTML).group(0)
    assert "font-family:var(--fr-font-body)" in body
    assert re.search(r"h1\{[^}]*var\(--fr-font-display\)", LOGIN_HTML)


def test_no_orbitron_stack_falls_back_to_monospace_anywhere_in_the_ui_sources():
    for rel in ("index.html", "ui_parts/head.html", "ui_parts/app.html",
                "ui_parts/styles_and_scene.html", "static/live/friday_live.html",
                "src/agent_friday/routes/creations.py",
                "src/agent_friday/services/misc_engine.py"):
        text = _read(rel)
        bad = re.findall(r"Orbitron\\?['\"]?\s*,\s*(?:\\?'Courier New\\?'\s*,\s*)?monospace", text)
        assert not bad, (rel, bad[:3])


# -- the document ----------------------------------------------------------------------
def test_brand_md_documents_every_token_and_the_rules(brand):
    doc = _read("docs/brand/BRAND.md")
    for name in brand.TOKENS:
        assert f"`{name}`" in doc, f"{name} is not documented"
    assert "positrons" in doc.lower() and "negatrons" in doc.lower()
    for phrase in ("Proof of Integrity", "Asimov's cLaws",
                   "Asimov's Mind", "FutureSpeak.AI", "workspace_registry.js", "## The name",
                   "Agent Friday™", "brand.spoken", "## Consolidations",
                   "## Known debt", "## Audio identity", "not yet made"):
        assert phrase in doc, phrase
    assert re.search(r"failure is error red", doc, re.I)
    assert re.search(r"refusal is deny magenta", doc, re.I)
    assert re.search(r"amber only means .needs you.", doc, re.I)
    assert re.search(r"violet .{0,4}working", doc, re.I)


def test_brand_md_names_no_real_journalist():
    doc = _read("docs/brand/BRAND.md")
    for name in ("Jennings", "Maddow", "Cronkite", "Murrow"):
        assert name not in doc


def test_consolidations_are_recorded_as_decisions():
    doc = _read("docs/brand/BRAND.md")
    ids = re.findall(r"\|\s*(B\d+)\s*\|", doc)
    assert {"B7", "B8", "B9"} <= set(ids)
    for before in ("#00ff66", "#ff0033", "#ff6b8a"):
        assert before in doc


# -- the mark ------------------------------------------------------------------------------
def _png_color_type(path: Path) -> int:
    data = path.read_bytes()
    assert data[:8] == b"\x89PNG\r\n\x1a\n"
    return struct.unpack(">B", data[25:26])[0]


def test_mark_png_has_an_alpha_channel_and_transparent_corners():
    from PIL import Image
    p = ROOT / "assets" / "icons" / "futurespeak.png"
    assert _png_color_type(p) == 6
    im = Image.open(p).convert("RGBA")
    assert im.getpixel((0, 0))[3] == 0 and im.getpixel((im.width - 1, im.height - 1))[3] == 0


def test_installer_icon_exists_with_alpha_and_the_usual_sizes():
    from PIL import Image
    p = ROOT / "assets" / "friday.ico"
    assert p.is_file()
    im = Image.open(p)
    sizes = im.info.get("sizes")
    assert {(16, 16), (32, 32), (48, 48), (256, 256)} <= set(sizes)
    assert im.convert("RGBA").getpixel((0, 0))[3] == 0
    # The setup program, the shortcuts and the Apps entry all use the rocket at
    # assets/icons/futurespeak.ico; the scripts it drives point at it too.
    for script in ("install.ps1", "autostart.ps1"):
        assert "assets\\icons\\futurespeak.ico" in _read(f"packaging/windows/{script}")


# -- one token source, four outputs (NS-45.1-1) ---------------------------------
# brand.py also writes the interchange JSON (a version and a hash), Compose (FridayTokens.kt) and Android XML
# (values/friday_tokens.xml). Each carries the JSON's hash, so a copy in the phone or tablet repo that has drifted is
# caught. Violet #7B61FF and grey #7A8699 are fills and lines only, never text (contrast under 4.5:1).

import json as _json  # noqa: E402

GENERATED = ("docs/brand/generated/friday_tokens.json", "docs/brand/generated/FridayTokens.kt",
             "docs/brand/generated/friday_tokens.xml")


def test_json_tokens_carry_version_and_hash(brand):
    d = _json.loads(brand.tokens_json())
    assert d["version"] == brand.TOKENS_VERSION >= 1
    assert d["tokens"]["cyan"] == brand.CYAN and d["tokens"]["neutral"] == brand.NEUTRAL
    assert len(d["tokens"]) == len(brand.TOKENS)
    assert re.fullmatch(r"[0-9a-f]{64}", d["sha256"])
    assert d["sha256"] == brand.token_hash()
    # the hash covers the values: change one and it changes
    import hashlib
    body = {k: d[k] for k in ("version", "tokens", "not_text")}
    assert hashlib.sha256(_json.dumps(body, sort_keys=True, separators=(",", ":")).encode()).hexdigest() == d["sha256"]


def test_kotlin_and_xml_outputs_match_the_json_hash(brand):
    h = brand.token_hash()
    kt, xml = brand.compose_kotlin(), brand.android_values_xml()
    assert f'const val HASH = "{h}"' in kt and "object FridayTokens" in kt
    assert "val Cyan = Color(0xFF00D4FF)" in kt
    assert "val CyanSoft = Color(0x1F00D4FF)" in kt          # rgba(0,212,255,0.12): alpha 0.12 -> 0x1F
    assert "val TextSm = 11.sp" in kt and "const val RevealTimeMs = 350" in kt
    assert f"<!-- sha256 {h} -->" in xml
    assert '<color name="fr_cyan">#FF00D4FF</color>' in xml
    assert '<dimen name="fr_text_sm">11sp</dimen>' in xml and '<integer name="fr_reveal_time_ms">350</integer>' in xml
    # every colour token is in both outputs
    for name, value in brand.TOKENS.items():
        if brand._argb(value) is not None:
            assert f'name="{brand._xml_name(name)}"' in xml, name
            assert f"val {brand._kt_name(name)} = Color(" in kt, name


def test_the_committed_generated_files_are_current(brand):
    want = dict(zip(GENERATED, (brand.tokens_json(), brand.compose_kotlin(), brand.android_values_xml())))
    for rel, text in want.items():
        got = (ROOT / rel).read_bytes().decode("utf-8").replace(chr(13) + chr(10), chr(10))
        assert got == text, rel + " is stale: run scripts/check_brand_tokens.py --write"


def test_check_script_fails_on_a_stale_generated_file(guard, brand, tmp_path):
    guard.write_generated(tmp_path, brand)
    assert guard._generated_problems(tmp_path, brand) == []
    p = tmp_path / GENERATED[1]
    p.write_text(p.read_text(encoding="utf-8").replace("0xFF00D4FF", "0xFF00D4FE"), encoding="utf-8")
    probs = guard._generated_problems(tmp_path, brand)
    assert len(probs) == 1 and "FridayTokens.kt" in probs[0] and "--write" in probs[0]
    (tmp_path / GENERATED[2]).unlink()
    assert any("friday_tokens.xml" in x and "missing" in x for x in guard._generated_problems(tmp_path, brand))


def test_violet_and_neutral_are_not_text_colours(brand, guard):
    assert {c.lower() for c in brand.NOT_TEXT} == {"#7b61ff", "#7a8699"}
    assert not brand.text_colour_ok(brand.VIOLET) and not brand.text_colour_ok("#7A8699")
    assert brand.text_colour_ok(brand.CYAN) and brand.text_colour_ok(brand.TEXT)
    assert _json.loads(brand.tokens_json())["not_text"] == sorted(c.lower() for c in brand.NOT_TEXT)
    assert "fills and lines only" in brand.compose_kotlin()
    # no text token points at either, and the guard says so if one ever does
    assert guard._text_colour_problems(brand) == []

    class Fake:
        NOT_TEXT, TOKENS = brand.NOT_TEXT, dict(brand.TOKENS, **{"--fr-text-dim": brand.VIOLET})
        text_colour_ok = staticmethod(brand.text_colour_ok)
    assert any("--fr-text-dim" in x for x in guard._text_colour_problems(Fake))


def test_the_copy_script_puts_each_file_in_place_with_its_hash(brand, tmp_path):
    cp = _load(ROOT / "scripts" / "copy_brand_tokens.py", "_copy_under_test")
    target = tmp_path / "friday-phone"
    (target / ".git").mkdir(parents=True)
    written = cp.copy_into(target, write=False)
    assert written and not any((target / rel).exists() for rel in written), "a dry run writes nothing"
    written = cp.copy_into(target, write=True)
    h = brand.token_hash()
    for rel in written:
        assert h in (target / rel).read_text(encoding="utf-8"), rel
    with pytest.raises(ValueError):
        cp.copy_into(tmp_path / "not-a-repo", write=True)
