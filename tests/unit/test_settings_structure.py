"""The Settings pane's shape: seven task-shaped sections plus Spending and About.

Settings grew one tab per feature until it had thirteen, with the same control
reachable from several of them and developer diagnostics mixed in with what
every user needs. The structure is now fixed by what a user is trying to do,
in the order Claude and ChatGPT lay theirs out:

    General · Voice · Models · Spending · Privacy & Data · Connections ·
    Appearance · Advanced   (+ About)

Spending sits straight after Models: it is the money the models spend, and
surface-reorg gives money a door of its own (decision D6).

These tests hold that shape in BOTH UI files (index.html is served;
ui_parts/app.html is its hand-maintained mirror), and hold the specific
cleanups that came with it:

  * Federation and Economy are held features. Their panels stay in the
    source behind one runtime switch, settings.held_features.federation
    (read by settingsShowHeldFeatures), which is off by default; the rail
    above is the rail while it is off.
  * Computer Control is switched on only from Privacy & Data, where the
    warning and the grant status sit beside it -- never from the one-click
    Quick Settings menu.
  * Controls whose keys nothing reads (compact_mode, startup_workspace,
    auto_open_chat) are gone rather than saving into the void.
  * DEFAULT_SETTINGS has no key written twice; a dict literal keeps the last
    one silently, so the first reads as the default while the second is.
"""
from __future__ import annotations

import ast
import pathlib
import re

import pytest

ROOT = pathlib.Path(__file__).resolve().parents[2]
INDEX = ROOT / "index.html"
APP = ROOT / "ui_parts" / "app.html"
CORE = ROOT / "src" / "agent_friday" / "core" / "__init__.py"

EXPECTED_TABS = [
    ("general", "General"),
    ("voice", "Voice"),
    ("intelligence", "Models"),
    ("costs", "Spending"),
    ("privacy", "Privacy & Data"),
    ("laya", "Laya"),
    ("connections", "Connections"),
    ("appearance", "Appearance"),
    ("advanced", "Advanced"),
    ("about", "About"),
]
UI_FILES = pytest.mark.parametrize("path", [INDEX, APP], ids=["index.html", "app.html"])


def _settings_ws(src: str) -> str:
    start = src.index("function SettingsWS(")
    end = src.index("\nfunction ", start + 10)
    return src[start:end]


def _rail(src: str) -> str:
    """The rail's own list, SETTINGS_TABS: SettingsWS draws it, and the
    desktop's navigation manifest declares the same tabs from it."""
    assert re.search(
        r"const TABS\s*=\s*settingsShowHeldFeatures\(\)\s*\?\s*SETTINGS_TABS_WITH_HELD\s*:\s*SETTINGS_TABS\s*;",
        _settings_ws(src)), "SettingsWS no longer draws SETTINGS_TABS"
    start = src.index("const SETTINGS_TABS")
    return src[start:src.index("fridayDeclareNav('settings'", start)]


def _tabs(body: str):
    # Both spellings: index.html's precompiled `id: 'x',\n label: 'Y'` and
    # app.html's `{id:'x',label:'Y'}`.
    return re.findall(r"id:\s*'([a-z_]+)',\s*label:\s*'([^']+)'", body)


@UI_FILES
def test_settings_rail_is_the_task_sections_in_order(path):
    tabs = _tabs(_rail(path.read_text(encoding="utf-8")))
    assert tabs == EXPECTED_TABS, "%s rail is %s" % (path.name, tabs)


@UI_FILES
def test_every_rail_tab_has_a_render_branch(path):
    body = _settings_ws(path.read_text(encoding="utf-8"))
    for tab_id, _ in EXPECTED_TABS:
        assert re.search(r"tab\s*===\s*'%s'\s*&&" % tab_id, body), (
            "%s: tab %r selects a blank pane" % (path.name, tab_id))


@UI_FILES
def test_held_features_do_not_surface(path):
    src = path.read_text(encoding="utf-8")
    body = _settings_ws(src)
    assert re.search(
        r"function settingsShowHeldFeatures\(\)\s*\{\s*return fridayHeldOn\('federation'\);", src), (
        "%s: the switch for Federation/Economy is missing" % path.name)
    for held in ("federation", "economy"):
        assert not re.search(r"id:\s*'%s'" % held, body + _rail(src)), (
            "%s: %s is on hold and must not be a Settings tab" % (path.name, held))
        # The panel may stay in the source, but only behind the switch.
        for m in re.finditer(r"SettingsTab%s\b" % held.capitalize(), body):
            before = body[max(0, m.start() - 200):m.start()]
            assert "settingsShowHeldFeatures()" in before, (
                "%s: %s renders without the held-features switch" % (path.name, held))


@UI_FILES
def test_no_leftover_false_stub_branches(path):
    body = _settings_ws(path.read_text(encoding="utf-8"))
    assert not re.search(r"\),\s*false,\s*tab", body), (
        "%s: a literal `false,` stub is still in the render chain" % path.name)


@UI_FILES
def test_legacy_deep_links_still_land(path):
    """Old ids ('providers', 'connectors', 'dock', 'knowledge', 'work') came
    from buttons and events all over the app; they must open the tab that now
    holds that content instead of a blank pane."""
    src = path.read_text(encoding="utf-8")
    m = re.search(r"const SETTINGS_TAB_ALIASES\s*=\s*\{(.*?)\};", src, flags=re.S)
    assert m, "%s: SETTINGS_TAB_ALIASES is missing" % path.name
    aliases = dict(re.findall(r"(\w+)\s*:\s*'([a-z]+)'", m.group(1)))
    real = {tab_id for tab_id, _ in EXPECTED_TABS}
    for old in ("accounts", "providers", "connectors", "phone", "dock", "tracking", "notifications",
                "knowledge", "work", "models", "spending"):
        assert aliases.get(old) in real, (
            "%s: legacy tab id %r has no alias to a real tab" % (path.name, old))
    assert "settingsTabId(" in _settings_ws(src), (
        "%s: SettingsWS does not resolve aliases" % path.name)


@UI_FILES
def test_quick_settings_cannot_switch_on_computer_control(path):
    # Quick Settings retired with the UI redesign; the surfaces that replaced it (the top
    # bar, its status flyout and sidebar in static/friday_shell.js, and Ctrl K) must not
    # write computer_control_enabled either: only Settings > Privacy, with its warning and
    # grant status, may.
    src = path.read_text(encoding="utf-8")
    assert "settings-panel ${settingsOpen" not in src and "settingsOpen" not in src, (
        "%s: the Quick Settings panel is back" % path.name)
    shell = (ROOT / "static" / "friday_shell.js").read_text(encoding="utf-8")
    assert "computer_control_enabled" not in shell
    start = src.index("const shellOpenSettings")
    bar = src[start:src.index("const shellPalette", start)]
    assert "computer_control_enabled:" not in bar, (
        "%s: the top bar or sidebar writes computer_control_enabled" % path.name)
    palette = src[src.index("const settingsCommands"):]
    palette = palette[:palette.index("];")]
    assert "computer_control_enabled" not in palette


@UI_FILES
def test_dead_controls_are_gone(path):
    src = path.read_text(encoding="utf-8")
    for key in ("compact_mode", "startup_workspace", "auto_open_chat"):
        assert not re.search(r"\b%s\s*:" % key, src), (
            "%s still writes %s, which nothing reads" % (path.name, key))


def test_default_settings_has_no_key_written_twice():
    tree = ast.parse(CORE.read_text(encoding="utf-8"))
    for node in ast.walk(tree):
        if isinstance(node, ast.Assign) and any(
                isinstance(t, ast.Name) and t.id == "DEFAULT_SETTINGS" for t in node.targets):
            assert isinstance(node.value, ast.Dict)
            seen, dupes = set(), []
            for k in node.value.keys:
                if isinstance(k, ast.Constant):
                    if k.value in seen:
                        dupes.append(k.value)
                    seen.add(k.value)
            assert not dupes, "DEFAULT_SETTINGS repeats %s" % dupes
            return
    pytest.fail("DEFAULT_SETTINGS literal not found")


@UI_FILES
def test_settings_shell_sets_its_own_text_colour(path):
    """Panels that do not colour their own labels (the dock list, the dock
    chips) inherit from the shell. Without a colour here they inherit the
    window's near-black and render all but invisible on the dark pane."""
    body = _settings_ws(path.read_text(encoding="utf-8"))
    assert re.search(r'className: "st-root",\s*style: \{[^}]*color: \'var\(--st-text\)\'', body), (
        "%s: the Settings shell does not set a text colour" % path.name)


def _fn(src: str, name: str) -> str:
    start = src.index("function %s(" % name)
    return src[start:src.index("\nfunction ", start + 10)]


def test_models_tab_receives_the_settings_it_uses():
    """The tab rendered the OpenRouter spend dial with `s` and `save` while
    declaring no parameters, so any job set to openrouter/auto threw a
    ReferenceError and blanked the tab."""
    src = INDEX.read_text(encoding="utf-8")
    sig = re.search(r"function SettingsTabIntelligence\(([^)]*)\)", src).group(1)
    assert "s" in re.findall(r"\w+", sig) and "save" in re.findall(r"\w+", sig), sig


def test_models_are_chosen_on_the_models_tab_only():
    src = INDEX.read_text(encoding="utf-8")
    assert "ModelBrowser" in _fn(src, "SettingsTabIntelligence")
    providers = _fn(src, "SettingsTabProviders")
    assert "ModelBrowser" not in providers and "AutoRouterControls" not in providers, (
        "Connections is for keys; the model browser and the router's "
        "spend dial belong with the jobs they choose models for")


def test_machine_and_provider_diagnostics_live_in_advanced():
    src = INDEX.read_text(encoding="utf-8")
    tab = _fn(src, "SettingsTabIntelligence")
    for gone in ("E(Bar,", "E(WeightsRows", "I need my machine", "(d.providers || [])"):
        assert gone not in tab, "%s is still on the Models tab" % gone
    assert "IntelligenceDiagnostics" in _fn(src, "SettingsTabAdvanced")


HEAD = ROOT / "ui_parts" / "head.html"


@pytest.mark.parametrize("path", [INDEX, HEAD], ids=["index.html", "head.html"])
def test_settings_speaks_one_typeface_at_a_readable_size(path):
    """Panels written before the Settings tokens set JetBrains Mono, Orbitron,
    forced capitals and 8-10px text inline. Inside .st-root those are overridden
    in one place rather than edited panel by panel, so a new panel cannot
    reintroduce them."""
    css = path.read_text(encoding="utf-8")
    assert re.search(r'\.st-root \[style\*="JetBrains Mono"\]:not\(\.st-mono\)', css)
    assert re.search(r'\.st-root \[style\*="Orbitron"\]:not\(\.st-brand\)', css)
    assert re.search(r'\.st-root \[style\*="text-transform: uppercase"\]', css)
    assert re.search(r'\.st-root \[style\*="font-size: 9px"\]', css)


def test_vault_warning_waits_for_the_vault_status():
    """`armed` is false while the status is still loading, so an unguarded
    warning told an encrypted vault's owner it was not encrypted."""
    body = _fn(INDEX.read_text(encoding="utf-8"), "SettingsTabPrivacy")
    assert "vaultStatus && !armed &&" in body
    assert "}, x.v))))), !armed &&" not in body


def test_voice_stages_are_named_in_plain_words():
    src = INDEX.read_text(encoding="utf-8")
    m = re.search(r"const VOICE_STAGE_LABEL = \{([^}]*)\}", src)
    assert m and "'EAR'" not in m.group(1) and "Listening" in m.group(1)
