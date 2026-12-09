"""The desktop shell after the UI redesign (spec UI_REDESIGN_STORM_2026-12-08,
slices 1.1, 2.1, 2.3, 2.4, 3.1 and 5.2).

- The top bar holds the lockup, who is answering, held work, Laya, "N need
  you", Search and Settings; the model picker, clock, bell, Quick Draft, chat,
  fullscreen and the LIVE text are not in it (they live in the status flyout,
  Settings or Ctrl K). The camera and computer-control lights stay.
- The gear opens Settings itself; the Quick Settings panel is gone.
- A sidebar replaces the dock and the workspace switcher; the dock is drawn
  only when static/friday_shell.js did not load.
- Approvals have one door: with the shell up, a fresh card opens the "Needs
  you" tray and the popup draws nothing of its own.
- Home's Today view is Whose Move; the notes and the board of cards sit under it.
- The pure rules behind the chips and the columns (who is answering, a held
  item's name, Laya's mode word, the heading, who and where on a receipt) are
  checked over every small case.
"""
from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import tempfile
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
INDEX = (ROOT / "index.html").read_text(encoding="utf-8")
SHELL = ROOT / "static" / "friday_shell.js"
WHOSE = ROOT / "static" / "friday_whose_move.js"
EXPERIENCE = (ROOT / "static" / "friday_experience.js").read_text(encoding="utf-8")
node = shutil.which("node")


def _between(src: str, start: str, end: str) -> str:
    i = src.index(start)
    return src[i:src.index(end, i)]


def _top_bar() -> str:
    return _between(INDEX, "  const shellTopBar = /*#__PURE__*/React.createElement(ShellTopBar, {",
                    "  const shellKillSwitch = ")


# ── the bar ──────────────────────────────────────────────────────────────────

def test_the_bar_holds_the_six_controls():
    bar = _top_bar()
    for piece in ("FridayLockup", "window.FridayShell.WhoChip", "window.FridayShell.OfflineChip",
                  "window.FridayShell.LayaChip", "StandaloneApprovals", "window.FridayShell.SearchButton",
                  '"data-testid": "shell-settings"'):
        assert piece in bar, piece


def test_what_left_the_bar_is_gone_from_it():
    bar = _top_bar()
    for gone in ("React.createElement(QuickSwitch", "top-bar-clock", "ref: bellRef", "onClick: toggleQuickDraft",
                 "onClick: toggleChat", "'⤢'", "OFFLINE MODE", "'● LIVE'", "shellWorkspaceSwitcher",
                 "fx-shell-entry", "React.createElement(ArbiterStrip, null), (netState"):
        assert gone not in bar, gone


def test_lights_that_must_never_hide_stay_in_the_bar():
    bar = _top_bar()
    assert "cameraOn && !shellChat && !shellTab && " in bar, "the camera light shows whenever the camera is on"
    assert 'className: "cc-indicator"' in bar, "computer control's light stays"
    assert "const shellKillSwitch = ccGranted &&" in INDEX, "computer control's Stop stays"


def test_the_gear_opens_settings_and_quick_settings_is_gone():
    bar = _top_bar()
    gear = bar[bar.index('className: "fs-gear"'):]
    assert "onClick: () => shellOpenSettings()" in gear[:200]
    assert "openWs('settings')" in _between(INDEX, "  const shellOpenSettings = tab => {", "  };")
    for gone in ("const shellSettings =", "setSettingsOpen", "settings-panel ${settingsOpen"):
        assert gone not in INDEX, gone


# ── the sidebar and the dock ─────────────────────────────────────────────────

def test_the_sidebar_replaces_the_dock_and_the_switcher():
    assert "React.createElement(window.FridayShell.Sidebar, {" in INDEX
    assert "shellQuickDraft, shellSidebar, !window.FridayShell && /*#__PURE__*/React.createElement(\"div\", {\n    className: `dock ${dockHidden" in INDEX, \
        "the dock is drawn only when the shell did not load"
    assert "friday_workspace_switcher.js" not in INDEX


def test_shell_scripts_load_and_whose_move_comes_before_home():
    for tag in ('<script src="/static/friday_shell.js"></script>', '<link rel="stylesheet" href="/static/friday_shell.css"/>'):
        assert tag in INDEX, tag
    assert INDEX.index('<script src="/static/friday_whose_move.js"></script>') < INDEX.index('<script src="/static/friday_experience.js"></script>')


# ── approvals: one door ──────────────────────────────────────────────────────

def test_approval_popups_hand_over_to_the_one_tray():
    pop = _between(INDEX, "function ApprovalPopups() {", "\n}\n")
    assert "if (fresh && window.FridayShell) window.dispatchEvent(new CustomEvent('friday:needs-you'));" in pop
    assert pop.index("if (window.FridayShell) return null;") < pop.index('"data-testid": "approval-popup"')
    tray = _between(INDEX, "function StandaloneApprovals() {", "\n}\n")
    assert "window.addEventListener('friday:needs-you', show);" in tray
    assert "ApprovalCardBody" in tray and "fridayDecideApproval(id, decision)" in tray, "the tray decides as before"
    assert "' need you'" in tray and "' needs you'" in tray


def test_home_never_decides_a_card():
    src = WHOSE.read_text(encoding="utf-8")
    for forbidden in ("fridayDecideApproval", "/decide", "approve", "method: 'POST'"):
        assert forbidden not in src, forbidden
    assert "new CustomEvent('friday:needs-you')" in src


# ── Home ─────────────────────────────────────────────────────────────────────

def test_today_is_whose_move_with_the_board_under_it():
    day = _between(EXPERIENCE, "    function dayView() {", "    function formView() {")
    assert "h(window.FridayWhoseMove, {" in day
    for gone in ("fx-day-links", "fx-day-resume", "'Avatars & depth'"):
        assert gone not in day, gone
    # the notes that only appear when they apply are kept, under the columns, and the
    # board the home_cards tool writes stays visible, last, so no saved card is unseen
    for kept in ("h(SeeSoFar,", "h(OnboardingChecks,", "leftovers.length > 0", "knownHere.length > 0", "h(HomeCards,"):
        assert day.index("h(window.FridayWhoseMove, {") < day.index(kept), kept


def test_each_column_says_what_failed_and_what_would_appear():
    src = WHOSE.read_text(encoding="utf-8")
    assert src.count("failTitle:") == 3 and src.count("failNext:") == 3
    assert src.count("emptyTitle:") == 3 and src.count("emptyNext:") == 3
    col = _between(src, "  function Column(p) {", "\n  }\n")
    # a failure without items draws the failure, never the empty state or a count
    assert re.search(r"p\.error && !items\.length\s*\?\s*h\('div', \{ className: 'wm-state wm-failed'", col)
    assert "p.error && !items.length ? null : h('span', { className: 'wm-count'" in col


# ── the pure rules, over every small case ────────────────────────────────────

PROBE = r"""
globalThis.window = globalThis;
globalThis.document = { addEventListener(){}, removeEventListener(){}, body: { dataset: {} } };
globalThis.React = { createElement(){ return null; }, useState(v){ return [v, () => {}]; }, useEffect(){},
  useRef(){ return { current: null }; }, useCallback(f){ return f; }, Fragment: 'f' };
globalThis.ReactDOM = { createPortal(x){ return x; } };
require(process.argv[2]); require(process.argv[3]);
const S = globalThis.FridayShell, W = globalThis.FridayWhoseMove, out = {};
const intel = (model, row) => ({ serving: model ? { model } : {}, models: row ? [row] : [] });
out.answering = [
  S._answering(null), S._answering(intel('b2', { id: 'b2', label: 'Bonsai2', local: true })),
  S._answering(intel('b2', { id: 'b2', label: 'Bonsai2 (local)', state: 'resident' })),
  S._answering(intel('c1', { id: 'c1', label: 'Cloud one', local: false, state: 'cloud' })),
  S._answering(intel('x9', null))];
out.held = [S._heldName({ kind: 'news_refresh' }), S._heldName({ kind: 'x', payload: { title: '  Weekly summary ' } }),
  S._heldName({}), S._heldName({ kind: 'mail.send-later', payload: { title: '' , subject: 'Hello' } })];
const r = (typed, spoken, head) => ({ routing: { typed, spoken, tool_head: head } });
out.laya = [S._layaMode(null), S._layaMode(r('model', 'model', 'off')), S._layaMode(r('shadow', 'model', 'off')),
  S._layaMode(r('model', 'model', 'shadow')), S._layaMode(r('model', 'laya', 'off')), S._layaMode(r('laya', 'model', 'off')),
  S._layaMode(r('model', 'model', 'on'))];
out.heading = [0, 1, 2, 3, 10, 11].map(n => W._heading(n, 20)).concat([3, 9, 14, 21].map(hr => W._heading(0, hr)));
out.who = ['owner', 'owner:press', 'laya', 'friday', 'agent:x', 'device:phone1', '', 'someone'].map(p => W._who(p, 'Friday'));
out.where = ['local', 'ollama', 'anthropic', 'openai', '', 'mystery'].map(W._where);
console.log(JSON.stringify(out));
"""


@pytest.fixture(scope="module")
def rules():
    if not node:
        pytest.skip("node is not on PATH")
    with tempfile.TemporaryDirectory() as d:
        js = os.path.join(d, "probe.js")
        with open(js, "w", encoding="utf-8") as fh:
            fh.write(PROBE)
        out = subprocess.run([node, js, str(SHELL), str(WHOSE)], capture_output=True, text=True,
                             encoding="utf-8", timeout=60)
    # A probe that cannot run (no static/friday_shell.js, say) is handed to each test, so
    # each one FAILS on its own assert instead of erroring in setup.
    if out.returncode != 0:
        return {"error": out.stderr.strip()[-600:]}
    return json.loads(out.stdout)


def _ok(rules):
    assert "error" not in rules, rules.get("error")
    return rules


def test_who_is_answering_says_where_or_says_none(rules):
    rules = _ok(rules)
    none, local, resident, cloud, unknown = rules["answering"]
    assert none == {"label": "No model answering", "where": "", "state": "none"}
    assert local == {"label": "Bonsai2", "where": "on this PC", "state": "local"}
    assert resident["label"] == "Bonsai2" and resident["where"] == "on this PC"
    assert cloud == {"label": "Cloud one", "where": "in the cloud", "state": "cloud"}
    # a seat the catalogue does not list is named by its id; where it runs is not guessed
    assert unknown == {"label": "x9", "where": "", "state": "unknown"}


def test_a_held_item_always_has_a_name(rules):
    rules = _ok(rules)
    assert rules["held"] == ["News refresh", "Weekly summary", "Held task", "Hello"]


def test_laya_mode_words(rules):
    rules = _ok(rules)
    assert rules["laya"] == ["off", "off", "watching", "watching", "acting", "acting", "acting"]


def test_the_heading_says_whose_move_or_greets(rules):
    rules = _ok(rules)
    assert rules["heading"][:6] == ["Good evening.", "One move is yours.", "Two moves are yours.",
                                    "Three moves are yours.", "Ten moves are yours.", "11 moves are yours."]
    assert rules["heading"][6:] == ["A quiet night.", "Good morning.", "Good afternoon.", "Good evening."]


def test_receipts_say_who_and_where(rules):
    rules = _ok(rules)
    assert rules["who"] == ["You", "You", "Laya", "Friday", "Friday", "Your paired device", "", "someone"]
    assert rules["where"] == ["on this PC", "on this PC", "in the cloud", "in the cloud", "", ""]


# --- 1.4: every owner-only switch carries the "Only you" mark ------------------------------

def _guarded_keys() -> list[str]:
    """services/guarded_settings.GUARDED plus its ROOM_KEY, read from the module itself so a
    key added there without a mark on screen fails here. The module is standard library only,
    so it is loaded by path, without importing the agent_friday package."""
    import importlib.util
    path = ROOT / "src" / "agent_friday" / "services" / "guarded_settings.py"
    spec = importlib.util.spec_from_file_location("_guarded_settings_probe", path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return sorted([*mod.GUARDED, mod.ROOM_KEY])


def test_the_guarded_list_is_what_this_test_expects():
    # If this fails the list grew or shrank: mark the new row, then update this line.
    assert _guarded_keys() == ["chat_tool_routing", "laya_safe_writes",
                               "voice_room_approvals_require_name"]


@pytest.mark.parametrize("key", _guarded_keys())
def test_every_guarded_key_renders_the_only_you_mark(key):
    app = (ROOT / "ui_parts" / "app.html").read_text(encoding="utf-8")
    compiled = re.findall(r"FridayShell\.OnlyYou,\s*\{\s*setting:\s*['\"]([a-z_]+)['\"]", INDEX)
    mirrored = re.findall(r"FridayShell\.OnlyYou(?:,\s*\{\s*setting:\s*|\s+setting=)['\"]([a-z_]+)['\"]", app)
    assert compiled.count(key) == 1, f"index.html marks {key} {compiled.count(key)} times"
    assert mirrored.count(key) == 1, f"ui_parts/app.html marks {key} {mirrored.count(key)} times"


def test_the_only_you_mark_is_amber_with_a_key():
    src = SHELL.read_text(encoding="utf-8")
    body = _between(src, "function OnlyYou", "\n  }\n")
    assert "'Only you'" in body and "h('svg'" in body and "data-only-you" in body
    css = (ROOT / "static" / "friday_shell.css").read_text(encoding="utf-8")
    rule = _between(css, ".fs-only-you{", "}")
    assert "color:var(--fr-warn)" in rule
    assert "OnlyYou" in _between(src, "window.FridayShell = {", "};")


# --- Ctrl K reaches every Settings page; the tray closes on Escape --------------------------

SETTINGS_TABS = ["general", "voice", "intelligence", "costs", "privacy", "laya",
                 "connections", "appearance", "advanced", "about"]


@pytest.mark.parametrize("src_name", ["index.html", "ui_parts/app.html"])
def test_ctrl_k_lists_every_settings_page(src_name):
    src = (ROOT / src_name).read_text(encoding="utf-8")
    block = _between(src, "const settingsCommands = [", "];")
    assert re.findall(r"shellOpenSettings\('([a-z]+)'\)", block) == SETTINGS_TABS
    palette = _between(src, "const shellPalette", "onClose")
    assert "settingsCommands" in palette, "the palette is handed the Settings pages"


@pytest.mark.parametrize("src_name", ["index.html", "ui_parts/app.html"])
def test_the_needs_you_tray_closes_on_escape(src_name):
    src = (ROOT / src_name).read_text(encoding="utf-8")
    body = _between(src, "function StandaloneApprovals", "\nfunction ")
    assert re.search(r"e\.key\s*===\s*'Escape'\)\s*setOpen\(false\)", body)


def test_no_palette_hint_still_points_at_the_top_bar():
    assert "meta: 'Top bar'" not in INDEX


# --- The owner's dock choices still count: the sidebar follows them -----------------------

@pytest.mark.parametrize("src_name", ["index.html", "ui_parts/app.html"])
def test_the_sidebar_is_given_the_owners_dock_arrangement(src_name):
    src = (ROOT / src_name).read_text(encoding="utf-8")
    call = _between(src, "React.createElement(window.FridayShell.Sidebar, {", "onNewChat")
    assert "pinned: dockShape.configured ? dockShape.visible : null" in call


def test_the_sidebar_pins_the_given_list_or_the_six_defaults():
    src = SHELL.read_text(encoding="utf-8")
    side = _between(src, "function Sidebar(", "\n  }\n")
    assert "const ids = Array.isArray(p.pinned) ? p.pinned : PINNED;" in side
    assert ".slice(0, PIN_MAX)" in side and "const PIN_MAX = 10;" in src


# --- The sidebar holds the left edge; a chat tab has no dead Search; open is said ----------

@pytest.mark.parametrize("src_name", ["index.html", "ui_parts/app.html"])
def test_snapped_windows_sit_beside_the_sidebar(src_name):
    src = (ROOT / src_name).read_text(encoding="utf-8")
    area = _between(src, "function fridayDesktopArea()", "\n}\n")
    assert "document.querySelector('.fs-sidebar')" in area
    assert "area.x += shift" in area and "area.w = Math.max(1, area.w - shift)" in area


@pytest.mark.parametrize("src_name", ["index.html", "ui_parts/app.html"])
def test_a_chat_tab_draws_no_search_it_cannot_show(src_name):
    # The palette renders inside #ui-inner, which a chat tab hides.
    src = (ROOT / src_name).read_text(encoding="utf-8")
    assert re.search(r"window\.FridayShell\s*&&\s*!shellChat\s*&&\s*React\.createElement\(window\.FridayShell\.SearchButton", src)


def test_an_open_workspace_is_announced_open():
    side = _between(SHELL.read_text(encoding="utf-8"), "function Sidebar(", "\n  }\n")
    assert "', open'" in side and "'aria-label': isOpen ?" in side
