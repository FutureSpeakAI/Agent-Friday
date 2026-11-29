"""Open any installed app by its name, and ask before guessing.

The apps come from what Windows itself lists: the Start apps (the AppsFolder,
which covers Store apps and every Start-menu shortcut, each with the file it
really runs), the App Paths registry, and the programs on PATH outside the Windows
folder. They are read once and kept for ten minutes.

How a spoken name resolves:
  * the exact name of one app (any case, any spacing): launch it;
  * a name that only resembles one or more apps: ask which, never launch;
  * an app whose target is a shell, script host, interpreter or system tool
    (cmd, PowerShell, WSL, Git Bash, Python, the registry editor, a management
    console ...), or anything that is neither an .exe nor a packaged app (a
    batch file, a script, a .msc), however its shortcut is named: refuse, and
    leave it to the owner;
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
    "cmd", "powershell", "powershell_ise", "pwsh", "wt", "windowsterminal", "conhost", "wsl", "wslg", "bash",
    "sh", "zsh", "git-bash", "git-cmd", "mintty", "ubuntu", "debian", "kali", "wscript", "cscript", "mshta",
    "rundll32", "regsvr32", "regedit", "regedt32", "reg", "msiexec", "installutil", "msbuild", "certutil",
    "bitsadmin", "schtasks", "sc", "net", "net1", "netsh", "wmic", "diskpart", "format", "bcdedit",
    "shutdown", "taskkill", "takeown", "icacls", "mmc", "control", "gpedit", "secpol", "compmgmt",
    "python", "pythonw", "py", "pyw", "node", "deno", "bun", "perl", "ruby", "php", "java", "javaw",
})
#: An interpreter named with its version (python3, python3.12, node18) is the interpreter.
_VERSIONED = re.compile(r"^(python|pythonw|py|pyw|node|perl|ruby|php|pwsh|java)[\d.]*$")
#: Packaged apps that are shells or Linux systems (WSL and its distributions).
BLOCKED_APP_IDS = ("Microsoft.WindowsTerminal", "Microsoft.PowerShell", "Microsoft.WSL",
                   "MicrosoftCorporationII.WindowsSubsystemForLinux", "CanonicalGroupLimited.",
                   "TheDebianProject.", "KaliLinux.", "46932SUSE.", "SUSE.", "WhitewaterFoundry",
                   "36828agowa338.", "Microsoft.Git")
#: What a Start entry may point at besides an .exe: nothing that is run by a script host or a
#: console, whatever the shortcut is named (a management console, a batch file, a script).
_RUN_BY_HOST = frozenset({".msc", ".bat", ".cmd", ".ps1", ".psm1", ".vbs", ".vbe", ".js", ".jse", ".wsf",
                          ".wsh", ".hta", ".lnk", ".scr", ".cpl", ".msi", ".msp", ".reg", ".inf", ".sh",
                          ".py", ".pyw", ".jar", ".com", ".pif", ".url", ".appref-ms"})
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
    runs: str = ""     # for a Start entry, the file it really runs (System.Link.TargetParsingPath), if any

    def exe_stem(self, path: str = "") -> str:
        last = PureWindowsPath(path or self.target).name
        return last.rsplit(".", 1)[0].lower() if last.lower().endswith(".exe") else ""

    @staticmethod
    def _bad_exe(path: str) -> bool:
        """A file path that is not an .exe, or an .exe that is a shell, script host,
        interpreter or system tool."""
        low = path.strip().lower()
        if any(low.endswith(ext) for ext in _RUN_BY_HOST) or not low.endswith(".exe"):
            return True
        stem = PureWindowsPath(low).name[:-4]
        return stem in BLOCKED_EXES or bool(_VERSIONED.match(stem))

    def blocked(self) -> bool:
        """True unless what this entry really runs is known and is an ordinary program.

        Judged by the file it runs, never by its name or id: a Start entry is judged by its
        real target (`runs`) when it has one; a path is judged as itself; a packaged app's id
        (Publisher.App_hash!App) is an app, unless it is a shell or Linux package. Anything
        else, an id that hides its target (Microsoft.AutoGenerated.{GUID}, the Run dialog), is
        refused: what it runs cannot be seen, so it is never launched by name."""
        t = self.target.strip()
        low = t.lower()
        if low.startswith(tuple(p.lower() for p in BLOCKED_APP_IDS)):
            return True
        if any(low.endswith(ext) for ext in _RUN_BY_HOST):
            return True
        if self.runs.strip():
            return self._bad_exe(self.runs)
        if "\\" in t or "/" in t or self.kind != "start":
            return self._bad_exe(t)
        if "!" in t:
            return False
        return True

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
    """The Start apps list ({Name, AppID, Target} rows, as JSON) as apps, without devices
    and documents. Target is the file the entry really runs, when Windows shows one."""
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
        runs = str(r.get("Target") or "").strip()
        if not name or not app_id or app_id.startswith("::"):
            continue
        if PureWindowsPath(app_id).suffix.lower() in _NOT_APPS:
            continue
        out.append(App(name, app_id, "start", runs))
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

#: Every Start entry with the file it really runs (an AutoGenerated id hides it otherwise).
_START_APPS_PS = (
    "$s = New-Object -ComObject Shell.Application; "
    "$s.Namespace('shell:AppsFolder').Items() | ForEach-Object { [pscustomobject]@{ "
    "Name = $_.Name; AppID = $_.Path; "
    "Target = [string]$_.ExtendedProperty('System.Link.TargetParsingPath') } } | ConvertTo-Json -Compress")


def _start_apps() -> List[App]:
    try:
        out = subprocess.run(["powershell", "-NoProfile", "-NonInteractive", "-Command",
                              _START_APPS_PS],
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
