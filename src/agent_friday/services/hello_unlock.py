"""Windows Hello on this PC, as a device unlock for a risky card (Stephen, 2026-12-08, option b).

A card for a step that sends, spends, deletes or changes something outside Friday is approved only after a device
unlock: the owner's paired phone or tablet (device_pairing.device_unlock_key), or a press on Friday's own page on
this PC followed by Windows Hello. This module is the Hello half. approvals.decide_with_outcome asks it, once, after
a verified press on a risky card and before the decision is written.

What Windows tells us, and what it does not:

* ``UserConsentVerifier.CheckAvailabilityAsync`` says whether Hello is set up for this user. Hello cannot be set up
  without a PIN, so "Available" means the PIN is always offered as the fallback. That is the same rule as the
  phone: a key that accepts the device's own PIN, never a fingerprint-only key.
* ``UserConsentVerifier.RequestVerificationAsync`` shows the Hello prompt and answers only Verified or why not.
  It never says whether the face, the PIN or a fingerprint was used, so no rule here can depend on that.

Only ``Verified`` with the PIN fallback counts. Anything else (cancelled, not set up, busy, a helper that fails to
run, no answer in time) is a refusal. The card's title reaches the prompt through an environment variable, never
spliced into the script, so a title cannot change what runs.
"""
from __future__ import annotations

import base64
import json
import logging
import os
import subprocess
import sys
import threading
from typing import Any, Dict

_log = logging.getLogger(__name__)

ASK_TIMEOUT_S = 120.0
VERIFIED = "Verified"
_ENV = "FRIDAY_HELLO_REASON"

_PS = r"""
$ErrorActionPreference = 'Stop'
Add-Type -AssemblyName System.Runtime.WindowsRuntime
$asTask = ([System.WindowsRuntimeSystemExtensions].GetMethods() | Where-Object {
    $_.Name -eq 'AsTask' -and $_.GetParameters().Count -eq 1 -and
    $_.GetParameters()[0].ParameterType.Name -eq 'IAsyncOperation`1' })[0]
function Wait-Op($op, $type) {
    $t = $asTask.MakeGenericMethod($type).Invoke($null, @($op))
    $null = $t.Wait(-1)
    $t.Result
}
$null = [Windows.Security.Credentials.UI.UserConsentVerifier, Windows.Security.Credentials.UI, ContentType = WindowsRuntime]
$avail = Wait-Op ([Windows.Security.Credentials.UI.UserConsentVerifier]::CheckAvailabilityAsync()) ([Windows.Security.Credentials.UI.UserConsentVerifierAvailability])
if ("$avail" -ne 'Available') {
    Write-Output ('HELLO:' + (@{ result = "$avail"; available = "$avail" } | ConvertTo-Json -Compress))
    exit 0
}
$msg = [string]$env:FRIDAY_HELLO_REASON
$res = Wait-Op ([Windows.Security.Credentials.UI.UserConsentVerifier]::RequestVerificationAsync($msg)) ([Windows.Security.Credentials.UI.UserConsentVerificationResult])
Write-Output ('HELLO:' + (@{ result = "$res"; available = "$avail" } | ConvertTo-Json -Compress))
"""

_ASK_LOCK = threading.Lock()


def _powershell() -> str:
    root = os.environ.get("SystemRoot") or r"C:\Windows"
    full = os.path.join(root, "System32", "WindowsPowerShell", "v1.0", "powershell.exe")
    return full if os.path.exists(full) else "powershell"


def _parse(text: str) -> Dict[str, Any]:
    for line in (text or "").splitlines():
        line = line.strip().lstrip("\ufeff")
        if line.startswith("HELLO:"):
            try:
                body = json.loads(line[len("HELLO:"):])
            except ValueError:
                break
            if isinstance(body, dict):
                return body
    return {}


def _ask_windows(reason: str) -> Dict[str, Any]:
    """Show the Hello prompt on this PC. {"result": the Windows answer, "pin_fallback": Hello is set up (so its
    PIN is offered)}. Raises OSError when the helper cannot run."""
    if sys.platform != "win32":
        return {"result": "DeviceNotPresent", "pin_fallback": False}
    enc = base64.b64encode(_PS.encode("utf-16-le")).decode("ascii")
    argv = [_powershell(), "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass", "-EncodedCommand", enc]
    env = dict(os.environ)
    env[_ENV] = str(reason or "")[:200]
    flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    proc = subprocess.Popen(argv, stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=env, creationflags=flags)
    try:
        out, _err = proc.communicate(timeout=ASK_TIMEOUT_S)
    except subprocess.TimeoutExpired:
        proc.kill()
        proc.communicate()
        return {"result": "TimedOut", "pin_fallback": False}
    body = _parse(out.decode("utf-8", "replace") if isinstance(out, (bytes, bytearray)) else str(out or ""))
    return {"result": str(body.get("result") or ""), "pin_fallback": body.get("available") == "Available"}


def verify(reason: str) -> Dict[str, Any]:
    """Ask Windows Hello once. {"verified": bool, "why": plain words when not}. Verified only for Windows' own
    Verified with the PIN fallback; every other answer, and any failure to ask, is a refusal."""
    if not _ASK_LOCK.acquire(blocking=False):
        return {"verified": False, "why": "Windows Hello is already asking. Answer that prompt first."}
    try:
        try:
            ans = _ask_windows(f"Friday: approve \"{reason}\"" if reason else "Friday: approve this card")
        except Exception as e:  # the helper could not run: never an approval
            _log.warning("Windows Hello could not be asked: %s", type(e).__name__)
            return {"verified": False, "why": "Windows Hello could not be asked on this PC."}
        result = str((ans or {}).get("result") or "")
        if not (ans or {}).get("pin_fallback"):
            return {"verified": False, "why": "Windows Hello here does not keep its PIN as the fallback, so it "
                                               "does not count as the PC's unlock (never fingerprint-only)."}
        if result != VERIFIED:
            return {"verified": False, "why": f"Windows Hello did not verify you ({result or 'no answer'})."}
        return {"verified": True, "why": ""}
    finally:
        _ASK_LOCK.release()
