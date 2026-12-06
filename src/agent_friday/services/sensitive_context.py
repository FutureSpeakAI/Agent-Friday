"""Which screens are sensitive (NS-20.6-3): Windows settings and system tools, software installers, permission
prompts, and health sites.

Recognising one never blocks it. On the desktop, a pointer, typing or key action in a sensitive app asks the owner
each time, whatever the app's grant (services/desktop_grants.classify). On the web, a health site is offered with the
safer choices, the local reader and no pictures, and the plan card says so; the owner can change them later
(spec friday_operates_websites, C4 and decision O3: a labelled suggestion, never a silent block, no per-step cards).

Pure: names in, a kind out. Nothing here reads the screen or the network.

Tests: tests/unit/test_sensitive_context.py, tests/unit/test_desktop_app_grants.py, tests/unit/test_web_tasks.py
"""
from __future__ import annotations

import re
from typing import Optional

SYSTEM_SETTINGS, INSTALLER, PERMISSION_DIALOG, APP_FRAME, HEALTH = (
    "system_settings", "installer", "permission_dialog", "app_frame", "health")

LABELS = {
    SYSTEM_SETTINGS: "Windows settings or a system tool",
    INSTALLER: "a software installer",
    PERMISSION_DIALOG: "a permission prompt",
    APP_FRAME: "a Windows app Friday cannot name from its window (Windows Settings runs this way)",
    HEALTH: "a health site",
}

_SYSTEM_SETTINGS_APPS = frozenset({
    "systemsettings.exe", "control.exe", "mmc.exe", "regedit.exe", "taskmgr.exe", "services.exe", "gpedit.exe",
    "useraccountcontrolsettings.exe", "msconfig.exe", "secpol.exe", "compmgmtlauncher.exe", "systempropertiesadvanced.exe",
})
_PERMISSION_APPS = frozenset({"consent.exe", "credentialuibroker.exe", "credwiz.exe"})
# Windows 11 Settings and other store apps draw inside a frame owned by ApplicationFrameHost.exe, so the window names
# the frame, not the app. Friday cannot tell Settings from Calculator there, so it asks.
_APP_FRAMES = frozenset({"applicationframehost.exe"})
_INSTALLER_APP = re.compile(r"^msiexec\.exe$|setup|install|^unins\d+\.exe$")

_HEALTH_WORDS = re.compile(r"health|clinic|hospital|medical|pharmacy|patient|mychart|kaiser")
_HEALTH_SITES = frozenset({
    "kp.org", "myuhc.com", "uhc.com", "aetna.com", "anthem.com", "cigna.com", "humana.com", "bcbs.com",
    "zocdoc.com", "labcorp.com", "questdiagnostics.com", "nhs.uk", "va.gov", "cvs.com", "walgreens.com",
    "goodrx.com", "teladoc.com", "onemedical.com",
})


def _app(name) -> str:
    return re.split(r"[\\/]", str(name or "").strip().strip('"'))[-1].lower()


def desktop_kind(app) -> Optional[str]:
    """system_settings | installer | permission_dialog | app_frame | None for a program name or path."""
    a = _app(app)
    if not a:
        return None
    if a in _PERMISSION_APPS:
        return PERMISSION_DIALOG
    if a in _APP_FRAMES:
        return APP_FRAME
    if a in _SYSTEM_SETTINGS_APPS:
        return SYSTEM_SETTINGS
    if _INSTALLER_APP.search(a):
        return INSTALLER
    return None


def web_kind(site) -> Optional[str]:
    """health | None for a site (a registrable domain, as the site list stores it)."""
    s = str(site or "").strip().lower()
    if not s:
        return None
    if s in _HEALTH_SITES or _HEALTH_WORDS.search(s):
        return HEALTH
    return None


def suggested_site_settings(kind) -> dict:
    """The choices a sensitive site is offered with; empty for an ordinary one."""
    if kind == HEALTH:
        return {"readers": "local_only", "pictures": "never", "keep_sign_in": False}
    return {}
