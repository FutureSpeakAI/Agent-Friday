"""A closed panel is out of the Tab order (WCAG 2.2 2.4.3 focus order, 2.4.7; north star NS-34.14-2).

The quick Settings panel slides off screen when closed (right: -360px) but stayed
in the page: Tab walked through its buttons while nothing was visible, and a screen
reader read them. Closed, it is now hidden (visibility), after its slide-out; open,
it is visible at once.
"""
from __future__ import annotations

import re
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]


@pytest.mark.parametrize("rel", ["index.html", "ui_parts/head.html"])
def test_the_closed_settings_panel_is_hidden_after_it_slides_out(rel):
    css = (ROOT / rel).read_text(encoding="utf-8")
    rule = re.search(r"\.settings-panel \{([^}]*)\}", css).group(1)
    assert "visibility: hidden;" in rule
    assert "visibility 0s linear 0.35s" in rule, "hidden only once the slide-out has finished"
    assert ".settings-panel.open { right: 0; visibility: visible; transition-delay: 0s; }" in css


def test_a_dock_button_says_its_name_once():
    """The icon's alt text and the label beside it both said it: "Settings Settings"."""
    idx = (ROOT / "index.html").read_text(encoding="utf-8")
    assert "\"aria-label\": w.label + (noticeWs.has(w.id) && !openWins.has(w.id) ? ', something waiting' : '')," in idx
    app = (ROOT / "ui_parts" / "app.html").read_text(encoding="utf-8")
    assert "aria-label={w.label+((noticeWs.has(w.id)&&!openWins.has(w.id))?', something waiting':'')}" in app

def test_the_mirror_carries_322s_switches_and_pressed_dock_buttons():
    """#322 (AX1) gave index.html the quick-toggle switches and the dock buttons'
    pressed state; ui_parts/app.html, its JSX mirror, did not get them.

    The desktop redesign retired the Quick Settings panel that held the
    show-all-workspaces and off-the-record switches; both now live in the
    Settings workspace as StToggle switches. The mirror must agree there: the
    same two switches, read from the same settings, and a StToggle that is a
    real <button role="switch"> (so Enter and Space work natively) whose
    aria-checked follows its value."""
    idx = (ROOT / "index.html").read_text(encoding="utf-8")
    app = (ROOT / "ui_parts" / "app.html").read_text(encoding="utf-8")
    show_all = re.compile(
        r'label: "Show all workspaces",\s*value: s\.show_all_workspaces !== false,\s*'
        r'onChange: \(\) => save\(\{\s*show_all_workspaces: !\(s\.show_all_workspaces !== false\)')
    assert show_all.search(idx), "index.html: Settings > Workspaces carries the show-all switch"
    assert show_all.search(app), "ui_parts/app.html: Settings > Workspaces carries the show-all switch"
    assert re.search(r'label: "Go off the record",\s*value: !!s\.off_record,\s*'
                     r'onChange: \(\) => fridayToggleOffRecord\(!!s\.off_record, save\)', idx)
    assert ('<StToggle label="Go off the record" value={!!s.off_record} '
            'onChange={()=>fridayToggleOffRecord(!!s.off_record,save)}') in app
    toggle = re.compile(r'function StToggle\(\{[^}]*\}\) \{\s*return /\*#__PURE__\*/React\.createElement\("button", \{\s*'
                        r'type: "button",\s*role: "switch",\s*"aria-checked": !!value,')
    assert toggle.search(idx) and toggle.search(app), "StToggle is a native switch button in both"
    assert '"aria-pressed": openWins.has(w.id)' in idx
    assert "data-ws={w.id} aria-pressed={openWins.has(w.id)}" in app
