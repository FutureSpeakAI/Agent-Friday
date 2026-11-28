"""Open any installed app by its name, and ask before guessing.

The apps come from what Windows itself lists: the Start apps (`Get-StartApps`,
which covers Store apps and every Start-menu shortcut, already resolved to its
target), the App Paths registry, and the programs on PATH outside the Windows
folder. They are read once and kept for ten minutes.

How a spoken name resolves:
  * the exact name of one app (any case, any spacing): launch it;
  * a name that only resembles one or more apps: ask which, never launch;
  * an app whose target is a shell, script host or system tool (cmd,
    PowerShell, the registry editor ...), however its shortcut is named:
    refuse, and leave it to the owner;
  * a path or a file name, or nothing alike: no answer, so the caller's file
    resolver and the model carry on as before.

Held by tests/unit/test_app_index.py.
"""
from __future__ import annotations

import difflib
import json
import os
import re
import subprocess
import sys
import threading
import time
from dataclasses import dataclass, field
from pathlib import PureWindowsPath
from typing import List, Optional

TTL_S = 600.0
SIMILAR = 0.75
MAX_ASK = 3

#: Programs that run other code or change the system: never launched by name.
BLOCKED_EXES = frozenset({
    "cmd", "powershell", "powershell_ise", "pwsh", "wt", "windowsterminal", "conhost", "wsl", "bash",
    "wscript", "cscript", "mshta", "rundll32", "regsvr32", "regedit", "reg", "msiexec", "installutil",
    "msbuild", "certutil", "bitsadmin", "schtasks", "sc", "net", "netsh", "wmic", "diskpart", "format",
    "bcdedit", "shutdown", "taskkill", "takeown", "icacls", "python", "pythonw", "py", "node",
})
BLOCKED_APP_IDS = ("Microsoft.WindowsTerminal", "Microsoft.PowerShell")
#: Start entries that open a document, not a program.
_NOT_APPS = frozenset({".chm", ".url", ".txt", ".pdf", ".htm", ".html", ".rtf", ".md", ".ini", ".log"})
#: A target with one of these endings is a file for the file resolver.
_FILE_ENDINGS = re.compile(
    r"\.(pdf|docx?|xlsx?|pptx?|csv|md|txt|log|json|xml|png|jpe?g|gif|webp|mp3|wav|mp4|mkv|mov|zip|"
    r"exe|lnk|bat|cmd|ps1|py|html?)$", re.I)


def _norm(name: str) -> str:
    return re.sub(r"\s+", " ", re.sub(r"[^\w+# ]", " ", str(name or "").lower())).strip()


@dataclass(frozen=True)
class App:
    name: str
    target: str
    kind: str          # "start" (an AppsFolder id), "apppath" or "path" (an executable)

    def exe_stem(self) -> str:
        last = PureWindowsPath(self.target).name
        return last.rsplit(".", 1)[0].lower() if last.lower().endswith(".exe") else ""

    def blocked(self) -> bool:
        return self.exe_stem() in BLOCKED_EXES or self.target.startswith(BLOCKED_APP_IDS)

    def command(self) -> List[str]:
        if self.kind == "start":
            return ["explorer.exe", "shell:AppsFolder\\" + self.target]
        return [self.target]


@dataclass
class Resolution:
    kind: Optional[str]                      # "launch", "ask", "refuse" or None
    app: Optional[App] = None
    candidates: List[App] = field(default_factory=list)


def parse_start_apps(text: str) -> List[App]:
    """`Get-StartApps | ConvertTo-Json` as apps, without devices and documents."""
    try:
        rows = json.loads(text)
    except ValueError:
        return []
    if isinstance(rows, dict):
        rows = [rows]
    out = []
    for r in rows if isinstance(rows, list) else []:
        if not isinstance(r, dict):
            continue
        name, app_id = str(r.get("Name") or "").strip(), str(r.get("AppID") or "").strip()
        if not name or not app_id or app_id.startswith("::"):
            continue
        if PureWindowsPath(app_id).suffix.lower() in _NOT_APPS:
            continue
        out.append(App(name, app_id, "start"))
    return out


class AppIndex:
    def __init__(self, apps: List[App]):
        self.apps = list(apps)
        self._by = {}
        for a in self.apps:
            self._by.setdefault(_norm(a.name), []).append(a)

    def resolve(self, spoken: str) -> Resolution:
        raw = str(spoken or "").strip()
        if not raw or any(c in raw for c in "/\\:~") or _FILE_ENDINGS.search(raw):
            return Resolution(None)
        key = _norm(raw)
        if not key:
            return Resolution(None)
        exact = self._by.get(key, [])
        if len(exact) == 1:
            a = exact[0]
            return Resolution("refuse", a) if a.blocked() else Resolution("launch", a)
        words = set(key.split())
        scored = []
        for a in self.apps:
            if a.blocked():
                continue
            n = _norm(a.name)
            score = difflib.SequenceMatcher(None, key, n).ratio()
            if words <= set(n.split()) or score >= SIMILAR:
                scored.append((max(score, SIMILAR if words <= set(n.split()) else 0), a))
        scored.sort(key=lambda s: (-s[0], s[1].name))
        seen, picks = set(), []
        for _s, a in scored:
            if a.name not in seen:
                seen.add(a.name)
                picks.append(a)
        if exact and any(a.blocked() for a in exact) and not picks:
            return Resolution("refuse", exact[0])
        return Resolution("ask", candidates=picks[:MAX_ASK]) if picks else Resolution(None)

    @staticmethod
    def answer(r: Resolution) -> str:
        """What Friday says for an "ask" or a "refuse"."""
        if r.kind == "refuse":
            return (f"I don't open **{r.app.name}** by name: it runs commands on this PC. "
                    "Open it yourself if you need it.")
        names = [f"**{a.name}**" for a in r.candidates]
        if len(names) == 1:
            return f"Did you mean {names[0]}? Say \"open {r.candidates[0].name}\" and I'll launch it."
        return (f"I found {', '.join(names[:-1])} and {names[-1]}. Which one should I open? "
                "Say its name.")


# ── the machine's own index ─────────────────────────────────────────────────

def _start_apps() -> List[App]:
    try:
        out = subprocess.run(["powershell", "-NoProfile", "-NonInteractive", "-Command",
                              "Get-StartApps | ConvertTo-Json -Compress"],
                             capture_output=True, text=True, timeout=20,
                             creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0)).stdout
    except (OSError, subprocess.SubprocessError):
        return []
    return parse_start_apps(out)


def _app_paths() -> List[App]:
    try:
        import winreg
    except ImportError:
        return []
    out = []
    for hive in (winreg.HKEY_CURRENT_USER, winreg.HKEY_LOCAL_MACHINE):
        try:
            root = winreg.OpenKey(hive, r"SOFTWARE\Microsoft\Windows\CurrentVersion\App Paths")
        except OSError:
            continue
        with root:
            for i in range(4096):
                try:
                    sub = winreg.EnumKey(root, i)
                except OSError:
                    break
                try:
                    with winreg.OpenKey(root, sub) as k:
                        target = str(winreg.QueryValueEx(k, "")[0] or "").strip().strip('"')
                except OSError:
                    continue
                if target.lower().endswith(".exe"):
                    out.append(App(sub[:-4] if sub.lower().endswith(".exe") else sub, target, "apppath"))
    return out


def _path_programs() -> List[App]:
    windir = os.path.normcase(os.environ.get("WINDIR", r"C:\Windows"))
    out = []
    for d in os.environ.get("PATH", "").split(os.pathsep):
        if not d or os.path.normcase(d).startswith(windir):
            continue
        try:
            names = os.listdir(d)
        except OSError:
            continue
        out += [App(n[:-4], os.path.join(d, n), "path") for n in names if n.lower().endswith(".exe")]
    return out


def _read_sources() -> List[App]:
    if sys.platform != "win32":
        return []
    apps, seen = [], set()
    for a in _start_apps() + _app_paths() + _path_programs():
        k = _norm(a.name)
        if k not in seen:       # Start's entry for a name wins over the registry's and PATH's
            seen.add(k)
            apps.append(a)
    return apps


_lock = threading.Lock()
_cached: Optional[AppIndex] = None
_cached_at = 0.0


def index() -> AppIndex:
    global _cached, _cached_at
    with _lock:
        if _cached is None or time.monotonic() - _cached_at > TTL_S:
            _cached, _cached_at = AppIndex(_read_sources()), time.monotonic()
        return _cached


def resolve(spoken: str) -> Resolution:
    return index().resolve(spoken)


def reset() -> None:
    global _cached
    with _lock:
        _cached = None
