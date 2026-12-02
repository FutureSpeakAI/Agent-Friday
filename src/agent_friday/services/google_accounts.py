"""
google_accounts — secure multi-account Google integration (Gmail / Calendar / Drive).

Extends Friday's single-account Google support to N accounts, each with its own
OAuth token/refresh cycle, label, and per-service toggles. Security is the point:

  * Tokens are NEVER stored as plaintext JSON. Each account's token blob is
    encrypted at rest via services.credential_store (vault key → DPAPI → hardened
    plaintext, strongest-available).
  * Tokens are NEVER returned to the frontend or written to logs. Only derived,
    non-secret data (emails, events, message metadata, file listings) leaves this
    module. credentials_for() is internal.
  * Token refresh happens here, server-side, per account. One account expiring or
    being revoked never affects the others.
  * Every connect / refresh / access / revoke / disconnect is audited.

On-disk layout (all under ~/.friday/google_accounts/):
    accounts.json          non-secret index (id, email, label, status, services…)
    tokens/<id>.token.enc  encrypted token blob, one per account

The OAuth *client* secrets (client_id/secret) are NOT stored here — they are
discovered from disk/env by calendar_engine._google_client_config(), which keeps
them in environment variables or credential files, never in source.
"""

from __future__ import annotations

import hashlib
import json
import logging
import re
import threading
from datetime import datetime, timedelta, timezone
from pathlib import Path

from agent_friday import brand
import agent_friday.core as core
from agent_friday.core import FRIDAY_DIR, _load_settings
from agent_friday.services import credential_store as cs
from agent_friday.services.calendar_engine import (
    GOOGLE_TOKEN_PATH,
    _google_client_config,
    _google_client_type,
)
from agent_friday.user_errors import ExceptionText, UserFacingRuntimeError, exception_text

# ── scopes ───────────────────────────────────────────────────────────────────
# Read first (BD-06, connector contract): a new connection asks only to READ:
# Gmail, Calendar, Drive, Docs, Sheets, Tasks and Contacts. Changing the
# calendar or Google Tasks is asked for separately, per account, only when the
# owner presses "Allow calendar changes" / "Allow task changes" (Settings ->
# Connections -> Google; a refused write names the button), on the same terms
# as sending mail below: `build_auth_flow(include_calendar_write=True)` /
# `include_tasks_write=True`. Google keeps earlier grants (include_granted_scopes),
# so an account that already granted writes keeps them. Each account records the
# scopes it was actually granted, so a write (or a not-yet-consented read) is
# only attempted on accounts that granted it.
#
# Scope growth rule: accounts consented BEFORE a scope was added to this set
# do not hold it. Their tokens still work for everything already granted,
# but a call needing the newer scope fails with a normal Google 403
# (insufficient scope), surfaced per-account like any other live API error,
# never silently. Each account must be reconnected (Settings -> Connections ->
# Google -> the same Add Account flow) to pick up new scopes.
#
# A task write on an account that holds only tasks.readonly is refused before
# Google is called, with the words that say how to allow it (tasks_writable).
GMAIL_READ = "https://www.googleapis.com/auth/gmail.readonly"
CALENDAR_READ = "https://www.googleapis.com/auth/calendar.readonly"
CALENDAR_RW = "https://www.googleapis.com/auth/calendar"
DRIVE_READ = "https://www.googleapis.com/auth/drive.readonly"
DOCS_READ = "https://www.googleapis.com/auth/documents.readonly"
SHEETS_READ = "https://www.googleapis.com/auth/spreadsheets.readonly"
TASKS_READ = "https://www.googleapis.com/auth/tasks.readonly"
TASKS_RW = "https://www.googleapis.com/auth/tasks"
CONTACTS_READ = "https://www.googleapis.com/auth/contacts.readonly"
USERINFO_EMAIL = "https://www.googleapis.com/auth/userinfo.email"
GOOGLE_MULTI_SCOPES = [GMAIL_READ, CALENDAR_READ, DRIVE_READ, DOCS_READ, SHEETS_READ,
                       TASKS_READ, CONTACTS_READ, USERINFO_EMAIL]

#: The write scopes asked for only by their own button, and what each adds.
CALENDAR_WRITE_SCOPES = (CALENDAR_RW, "https://www.googleapis.com/auth/calendar.events")
ALLOW_CALENDAR_CHANGES = "Allow calendar changes"
ALLOW_TASK_CHANGES = "Allow task changes"
TASKS_NOT_ALLOWED = ("Friday can read this account's Google Tasks but has not been allowed to "
                     "change them. Press \"%s\" for this account in Settings > Connections > "
                     "Google, then ask again. Nothing was changed." % ALLOW_TASK_CHANGES)

# Sending mail is NOT in the list above, and that is the whole design.
#
# Every other scope here is one Friday needs to be useful at all, so they are
# requested together and the account is connected or it isn't. Sending is the
# one capability whose mistakes are unrecoverable and visible to other people,
# so it is asked for separately, per account, only when the owner ticks the box
# — `build_auth_flow(include_send=True)`. An account connected the ordinary way
# cannot send, and services/gmail_send.py checks the granted scopes rather than
# assuming.
#
# gmail.send, not gmail.compose: compose would additionally let Friday create,
# read, alter and delete drafts in the real mailbox. The review copy belongs on
# the approval card, where the owner already is.
GMAIL_SEND = "https://www.googleapis.com/auth/gmail.send"

# Changing the owner's own mailbox: labels, archive (removing INBOX), star,
# read/unread, and saving drafts. Like send, it is asked for only from an
# explicit "Reconnect with sending" in Settings, never on an ordinary connect
# or reconnect. It cannot delete mail permanently (that is mail.google.com,
# which Friday never requests), and Friday uses it for nothing but the label
# changes and drafts the owner makes, each of which can be undone.
GMAIL_MODIFY = "https://www.googleapis.com/auth/gmail.modify"

# Creating and editing the owner's Google Contacts. Like send, it is asked for
# only when the owner opts in: "Allow saving to Google Contacts" in the
# Contacts workspace, or the unticked-by-default tick on the Google card in
# Settings > Connections; never on an ordinary connect or reconnect. Every save
# still waits for the owner's decision (services/google_contacts_write.py).
CONTACTS_RW = "https://www.googleapis.com/auth/contacts"

# What the Reconnect-with-sending consent asks for, in plain words, shown in
# Settings before Google's own screen so the two can be compared line by line.
_SCOPE_PLAIN = {
    GMAIL_READ: "Read your email",
    GMAIL_SEND: "Send email on your behalf. Each message still waits for your approval card.",
    GMAIL_MODIFY: "Change your mailbox: labels, archive, star, read/unread, and saving drafts. Never permanent delete.",
    CALENDAR_READ: "See your calendar",
    CALENDAR_RW: "See, edit, share and delete your calendars and their events",
    DRIVE_READ: "Read Drive files",
    DOCS_READ: "Read Docs",
    SHEETS_READ: "Read Sheets",
    TASKS_READ: "See your Google Tasks",
    TASKS_RW: "Add, change, complete and delete Google Tasks. Each change still follows your approval rules.",
    CONTACTS_READ: "Read contacts",
    CONTACTS_RW: "Create and edit contacts. Each save still waits for your approval.",
    USERINFO_EMAIL: "See your email address",
}


def mailbox_scopes(granted=None) -> list:
    """Exactly the scopes a Reconnect-with-sending requests, with what each is
    for. `new` is judged against what the account has actually granted, when
    that is known; otherwise only send and modify are new."""
    have = set(granted) if granted is not None else None
    return [{"scope": sc, "what": _SCOPE_PLAIN.get(sc, sc),
             "new": (sc not in have) if have is not None else sc in (GMAIL_SEND, GMAIL_MODIFY)}
            for sc in list(GOOGLE_MULTI_SCOPES) + [GMAIL_SEND, GMAIL_MODIFY]]


#: The write capabilities an account can be given, each by its own button, and the
#: permissions each one asks Google for (build_auth_flow's include_* flags).
CAPABILITY_SCOPES = {
    "send": (GMAIL_SEND, GMAIL_MODIFY),          # "Reconnect with sending": one consent for both
    "calendar": (CALENDAR_RW,),
    "tasks": (TASKS_RW,),
    "contacts": (CONTACTS_RW,),
}
_CAPABILITY_STILL = {
    "send": ("Sending, archive, trash, spam, mute and unsubscribe each wait for your yes on a card; "
             "saving drafts, read/unread, star and labels change without one."),
    "calendar": ("Each change to your calendar still waits for your yes on a card (removing the "
                 "tentative holds Friday itself placed does not)."),
    "tasks": ("Each change to your Google Tasks still waits for your yes on a card; in a background "
              "run, one card covers that run's task changes."),
    "contacts": "Each save to Google Contacts still waits for your yes on a card.",
}


def permission_diff(account_id: str, capabilities) -> dict:
    """What turning on new write capabilities for an account changes (BD-06, NS-23.2-2): each
    permission Google will be asked for that the account does not have yet, what it lets Friday
    do, what stays as it is, and a `diff_id` the connect route requires, so a new write
    permission is never asked for without this having been shown first."""
    import hashlib as _h
    caps = sorted({str(c) for c in (capabilities or [])})
    unknown = [c for c in caps if c not in CAPABILITY_SCOPES]
    if unknown or not caps:
        raise ValueError("unknown capability: %s" % ", ".join(unknown or ["(none)"]))
    rec = get_account(account_id) or {}
    granted = set(rec.get("scopes") or [])
    # Exactly what build_auth_flow will ask Google for (calendar asks for the full calendar
    # permission even when calendar.events is already allowed: that is shown as added).
    asked = [s for c in caps for s in CAPABILITY_SCOPES[c]]
    adds = [s for s in dict.fromkeys(asked) if s not in granted]
    try:
        from agent_friday.services import connector_contracts as _cc
        lets = sorted({o["tool"].replace("_", " ") for o in _cc.GOOGLE_OPERATIONS
                       if o["access"] == "write" and set(o["scopes"]) & set(adds)})
    except Exception:  # noqa: BLE001
        lets = []
    body = "%s|%s|%s" % (account_id, ",".join(caps), ",".join(sorted(adds)))
    return {
        "account_id": account_id, "capabilities": caps,
        "adds": [{"scope": s, "what": _SCOPE_PLAIN.get(s, s)} for s in adds],
        "already": [{"scope": s, "what": _SCOPE_PLAIN.get(s, s)} for s in sorted(granted)],
        "lets_friday": lets,
        "still": [_CAPABILITY_STILL[c] for c in caps],
        "diff_id": _h.sha256(body.encode("utf-8")).hexdigest()[:16],
    }


def change_permissions(rec: dict) -> dict:
    """Whether an account may change its calendar and its Google Tasks (granted, not requested)."""
    sc = set((rec or {}).get("scopes") or [])
    return {"calendar": bool(sc & set(CALENDAR_WRITE_SCOPES)), "tasks": TASKS_RW in sc}


def tasks_writable(account_id: str) -> bool:
    """False only when the account's recorded grant is known and lacks the Tasks write scope.
    (A record without scopes is left to Google, which refuses with its own error.)"""
    rec = get_account(account_id) if account_id else None
    scopes = (rec or {}).get("scopes")
    if not scopes:
        return True
    return TASKS_RW in set(scopes)


def mail_permissions(rec: dict) -> dict:
    """What an account's granted scopes allow for mail (granted, not requested)."""
    sc = set((rec or {}).get("scopes") or [])
    return {"read": GMAIL_READ in sc or GMAIL_MODIFY in sc,
            "send": GMAIL_SEND in sc, "modify": GMAIL_MODIFY in sc}

# Legacy single-account scopes (what google_token.json was consented for).
_LEGACY_SCOPES = [GMAIL_READ, "https://www.googleapis.com/auth/calendar.readonly"]

# ── storage ──────────────────────────────────────────────────────────────────
ACCOUNTS_DIR = FRIDAY_DIR / "google_accounts"
TOKENS_DIR = ACCOUNTS_DIR / "tokens"
ACCOUNTS_INDEX = ACCOUNTS_DIR / "accounts.json"
_LOCK = threading.RLock()
_AUDIT_CATEGORY = "google_account"

# Distinct, color-blind-friendly hues for per-account event coloring / badges.
_PALETTE = list(brand.ACCOUNT_PALETTE)
# Accounts connected while the palette still held status hues carry one of these
# in their saved record. Each shows as the slot it once occupied, so a badge
# never reads as ok, warn or error.
_RETIRED_STATUS_HUES = brand.RETIRED_ACCOUNT_HUES


def _account_color(rec: dict):
    """The badge colour for an account record, never a status hue."""
    color = rec.get("color")
    slot = _RETIRED_STATUS_HUES.get(str(color).lower())
    return _PALETTE[slot] if slot is not None else color


_MIGRATION_DONE = False


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _account_id(email: str) -> str:
    """Stable, non-reversible id derived from the email. Keeps the raw address
    out of filenames and makes re-adding the same account idempotent."""
    return hashlib.sha256(email.strip().lower().encode("utf-8")).hexdigest()[:16]


def _log_ref(acct: str) -> str:
    """Short sha256 prefix used to name an account in friday.log lines, so the
    log never carries the stored id itself (it still tells two accounts apart)."""
    return hashlib.sha256(str(acct or "").encode("utf-8")).hexdigest()[:8]


#: `_account_id` is sixteen lowercase hex digits. A caller-supplied id that is
#: anything else (a path, a drive, a newline) never reaches the filesystem.
_ACCOUNT_ID = re.compile(r"[0-9a-f]{16}")


def _token_path(account_id: str) -> Path:
    if not isinstance(account_id, str) or not _ACCOUNT_ID.fullmatch(account_id):
        raise ValueError("not a Google account id")
    # contained() also proves the joined path stays in the tokens folder (the check CodeQL's
    # path-injection query recognises; the id pattern above already allows nothing else).
    from agent_friday.paths import contained as _contained
    return _contained(TOKENS_DIR, f"{account_id}.token.enc")


# ── index (non-secret metadata) ──────────────────────────────────────────────
def _load_index() -> dict:
    if not ACCOUNTS_INDEX.exists():
        return {"version": 1, "accounts": []}
    try:
        data = json.loads(ACCOUNTS_INDEX.read_text(encoding="utf-8"))
        if not isinstance(data, dict) or "accounts" not in data:
            return {"version": 1, "accounts": []}
        return data
    except Exception:
        return {"version": 1, "accounts": []}


def _save_index(data: dict) -> None:
    ACCOUNTS_DIR.mkdir(parents=True, exist_ok=True)
    tmp = ACCOUNTS_INDEX.with_name(ACCOUNTS_INDEX.name + ".tmp")
    tmp.write_text(json.dumps(data, indent=2), encoding="utf-8")
    tmp.replace(ACCOUNTS_INDEX)
    cs.harden_permissions(ACCOUNTS_INDEX)


# ── health: what the STORED STATUS says, not whether a record exists ─────────
# A record existing in accounts.json means Friday once held a grant for that
# address. It says nothing about whether that grant still works. Every surface
# that renders account state must ask the second question, so the derivation
# lives here once and is attached to every public record.
#
# An account can sit at status="needs_reauth" with a days-old last_sync while
# a page that renders the presence of the record says "connected". The result
# is days of confidently wrong calendar answers, with busy days reported as
# empty.

STALE_AFTER_DAYS = 2

# stored status -> (state, human label, is the account usable, needs the user)
_STATUS_PRESENTATION = {
    "connected":    ("connected",    "Connected",                True,  False),
    "needs_reauth": ("needs_reauth", "Needs reauthorisation",    False, True),
    "revoked":      ("needs_reauth", "Access revoked at Google", False, True),
    "error":        ("error",        "Error",                    False, True),
    "disconnected": ("disconnected", "Disconnected",             False, True),
    # A LOCAL PROBLEM, NOT A GOOGLE ONE. The token is on disk and Google has
    # revoked nothing; Friday cannot decrypt it, because the vault key this
    # process derived is not the key the token was written with.
    #
    # This had to stop being filed as needs_reauth. Reconnecting does appear
    # to fix it - it rewrites the token under whatever key the current process
    # has - which is the worst possible property for a wrong diagnosis to
    # have, because the remedy that hides the fault buys exactly one day.
    # Filed as needs_reauth, this produces thousands of audit entries a day
    # (11,508 in one day), every one recorded as if Google had pulled the
    # grant, and a reconnect every morning to clear it.
    "unreadable":   ("unreadable",   "Stored credential unreadable",
                     False, True),
}

#: Exception names that mean "this is a local storage or key problem", not
#: "the user's grant is gone". Matched by NAME rather than by class so this
#: module does not have to import the vault crypto just to classify an error.
_LOCAL_STORAGE_ERRORS = ("IntegrityError", "VaultCryptoError", "RuntimeError",
                         "InvalidTag", "PermissionError", "FileNotFoundError")


def _classify_credential_error(exc: BaseException) -> str:
    """Stored status for a credential that would not load.

    The distinction that matters to the user is whether the remedy is theirs
    at Google (reconnect) or Friday's on this machine (fix the key). Getting
    it wrong in the safe-looking direction - calling everything needs_reauth -
    is what produced the daily reconnect ritual.
    """
    return ("unreadable" if type(exc).__name__ in _LOCAL_STORAGE_ERRORS
            else "needs_reauth")


_log = logging.getLogger("friday.google_accounts")

#: Why credentials_for last returned None for an account, in THIS process:
#: "unreachable" (Google could not be reached; the grant was not judged),
#: "needs_reauth", "unreadable" or "disconnected". Cleared by a success.
_LAST_PROBLEM: dict = {}

#: A refresh token Google has refused, by account: a fingerprint of the token, never the token. Until
#: the account's stored token changes (a reconnect writes a new one) it is not sent to Google again.
#: Measured on the live server (11-30): two refused accounts were refreshed ~650 times an hour by the
#: callers that poll Google state, each a round trip, a failed audit line and an index rewrite.
#: Held by tests/unit/test_google_refused_refresh_is_not_retried.py.
_REFUSED: dict = {}


def _token_print(creds) -> str:
    return hashlib.sha256(str(getattr(creds, "refresh_token", "") or "").encode("utf-8")).hexdigest()[:16]

#: Exception names from a token refresh that mean "could not reach Google",
#: not "Google said no". google.auth wraps transport failures in TransportError.
_TRANSIENT_REFRESH_ERRORS = ("TransportError", "ConnectionError", "Timeout",
                             "ReadTimeout", "ConnectTimeout", "TimeoutError",
                             "SSLError", "ProxyError")


def _refresh_failure_is_transient(exc: BaseException) -> bool:
    """A refresh that never got an answer from Google is not a revoked grant.

    Right after a restart (or a laptop resume) the network can be a few
    seconds behind the server, and the first refresh failed with a transport
    error; filing that as needs_reauth told the owner to reconnect an account
    that was fine. Only a RefreshError that is not marked retryable is Google
    actually refusing the token."""
    if getattr(exc, "retryable", False):
        return True
    name = type(exc).__name__
    if name == "RefreshError":
        return False
    return name in _TRANSIENT_REFRESH_ERRORS or isinstance(exc, (OSError, TimeoutError))


def last_problem(account_id: str) -> str | None:
    """Why the last credentials_for(account_id) in this process returned None,
    or None when it last succeeded (or has not run)."""
    return _LAST_PROBLEM.get(account_id)

# Fail closed. An unrecognised or absent status is NOT evidence of health.
_UNKNOWN_PRESENTATION = ("unknown", "Status unknown", False, True)


def _sync_age_days(last_sync: str | None) -> float | None:
    if not last_sync:
        return None
    try:
        ts = datetime.fromisoformat(str(last_sync).replace("Z", "+00:00"))
    except Exception:
        return None
    if ts.tzinfo is None:
        ts = ts.replace(tzinfo=timezone.utc)
    return max(0.0, (datetime.now(timezone.utc) - ts).total_seconds() / 86400.0)


def account_health(rec: dict) -> dict:
    """Derive an account's real state from its STORED status + last sync.

    Never infers health from the record existing. The only input that can make
    `healthy` true is an explicit stored status of "connected"; everything else
    -- including a missing, empty or unrecognised status -- is unhealthy and
    actionable.

    `stale` is a second, independent signal: an account can be nominally
    connected and still not have synced for days, and "connected on September
    1st" tells a very different story from "connected".
    """
    raw = (rec or {}).get("status")
    key = str(raw).strip().lower() if raw else ""
    state, label, healthy, actionable = _STATUS_PRESENTATION.get(
        key, _UNKNOWN_PRESENTATION)
    last_sync = (rec or {}).get("last_sync")
    age = _sync_age_days(last_sync)
    stale = age is not None and age >= STALE_AFTER_DAYS
    if age is None:
        sync_phrase = "never synced"
    elif age < 1:
        sync_phrase = "last synced today"
    elif age < 2:
        sync_phrase = "last synced yesterday"
    else:
        sync_phrase = f"last synced {int(age)} days ago"
    if healthy and stale:
        summary = f"Connected, but {sync_phrase}"
    elif healthy:
        summary = f"Connected \u2014 {sync_phrase}"
    else:
        summary = f"{label} \u2014 {sync_phrase}"
    return {
        "state": state,
        "label": label,
        "healthy": bool(healthy),
        "actionable": bool(actionable),
        "action": "reconnect" if actionable else None,
        "stored_status": raw,
        "last_sync": last_sync,
        "stale": bool(stale),
        "stale_after_days": STALE_AFTER_DAYS,
        "sync_age_days": None if age is None else round(age, 2),
        "sync_phrase": sync_phrase,
        "summary": summary,
    }


def _public_record(rec: dict) -> dict:
    """A copy of an account record safe to send to the frontend. Defensive — the
    index never holds token material, but this guarantees nothing secret leaks
    even if the schema grows."""
    safe_keys = {"id", "email", "label", "status", "services", "color",
                 "created", "last_sync", "scopes", "enc_method"}
    out = {k: rec.get(k) for k in safe_keys if k in rec}
    if "color" in out:
        out["color"] = _account_color(rec)
    # Every consumer of a public record gets the derived verdict alongside the
    # raw status, so no surface has to (or gets to) invent its own answer.
    out["health"] = account_health(rec)
    out["mail"] = mail_permissions(rec)
    out["changes"] = change_permissions(rec)
    return out


# ── google credential helpers ────────────────────────────────────────────────
def _creds_from_json(token_json: str, scopes: list | None):
    from google.oauth2.credentials import Credentials
    info = json.loads(token_json)
    return Credentials.from_authorized_user_info(info, scopes or info.get("scopes"))


def _account_email(creds) -> str:
    """Resolve the account's email via the Gmail profile (gmail.readonly is always
    granted). Falls back to the OAuth2 userinfo endpoint."""
    from googleapiclient.discovery import build
    try:
        svc = build("gmail", "v1", credentials=creds, cache_discovery=False)
        prof = svc.users().getProfile(userId="me").execute()
        if prof.get("emailAddress"):
            return prof["emailAddress"]
    except Exception:
        pass
    try:
        svc = build("oauth2", "v2", credentials=creds, cache_discovery=False)
        return (svc.userinfo().get().execute() or {}).get("email", "")
    except Exception:
        return ""


def _persist_token(account_id: str, creds) -> str:
    """Encrypt + write a credentials object's token JSON. Returns enc method."""
    return cs.write_secret(_token_path(account_id), creds.to_json().encode("utf-8"))


# ── public API ───────────────────────────────────────────────────────────────
def has_accounts() -> bool:
    """Whether any account RECORD exists. Not whether any account WORKS.

    Callers that report a user-facing "connected" state must use
    has_working_accounts() instead -- this answers a storage question, and
    answering a health question with it reports a broken account as
    connected (see account_health above). Kept because the legacy fallback
    paths genuinely want "was this install ever connected".
    """
    _migrate_legacy_if_needed()
    return bool(_load_index().get("accounts"))


def _health_of(rec: dict) -> dict:
    """Health for a record from any source. Records built by hand (callers,
    tests, older code paths) have no `health` key; derive it rather than
    assuming, and never treat a missing key as healthy."""
    h = (rec or {}).get("health")
    return h if isinstance(h, dict) else account_health(rec)


def has_working_accounts() -> bool:
    """Whether at least one account is actually usable right now."""
    return any(_health_of(a)["healthy"] for a in list_accounts())


def accounts_summary() -> dict:
    """One honest snapshot for anything that reports Google connectivity.

    {total, healthy, connected, degraded, needs_attention:[{email,label,state,
    summary}], note} -- `connected` is true only when something works, and
    `degraded` marks the case a boolean cannot express: some accounts work and
    some do not.
    """
    accts = list_accounts()
    broken = [a for a in accts if not _health_of(a)["healthy"]]
    healthy_n = len(accts) - len(broken)
    if not accts:
        # Deliberately empty. "Never connected" is not an anomaly to warn the
        # model about -- it is the caller's ordinary not-connected case, and
        # the caller's own note explains how to connect. Emitting text here
        # would override that with something less useful.
        note = ""
    elif not healthy_n:
        note = ("Every Google account needs reauthorisation. Do NOT report "
                "Google as connected, and do not present any calendar or mail "
                "result as complete. Say which accounts need reconnecting: "
                + "; ".join(f"{a.get('email') or a.get('label')} "
                            f"({_health_of(a)['sync_phrase']})" for a in broken))
    elif broken:
        note = ("Some Google accounts work and some do not, so any calendar or "
                "mail answer is INCOMPLETE. Say so, and name the accounts that "
                "need reconnecting: "
                + "; ".join(f"{a.get('email') or a.get('label')} "
                            f"({_health_of(a)['sync_phrase']})" for a in broken))
    else:
        note = ""
    return {
        "total": len(accts),
        "healthy": healthy_n,
        "connected": healthy_n > 0,
        "degraded": bool(broken) and healthy_n > 0,
        "needs_attention": [
            {"email": a.get("email"), "label": a.get("label"),
             "state": _health_of(a)["state"], "summary": _health_of(a)["summary"]}
            for a in broken
        ],
        "note": note,
    }


def list_accounts() -> list:
    """Public, token-free metadata for every connected account."""
    _migrate_legacy_if_needed()
    with _LOCK:
        return [_public_record(r) for r in _load_index().get("accounts", [])]


def get_account(account_id: str) -> dict | None:
    with _LOCK:
        for r in _load_index().get("accounts", []):
            if r.get("id") == account_id:
                return _public_record(r)
    return None


def granted_scopes(creds) -> list:
    """The scopes Google actually GRANTED, for the account record.

    google-auth-oauthlib puts the scopes Friday ASKED for on `creds.scopes`
    and what Google's token response said was granted on
    `creds.granted_scopes`. A person can untick a permission on Google's
    screen, so only the second is evidence: recording `scopes` would say an
    account may save drafts (gmail.modify) or send when it may not. Older
    credentials without `granted_scopes` fall back to `scopes`."""
    g = getattr(creds, "granted_scopes", None)
    if isinstance(g, str):
        g = g.split()
    if isinstance(g, (list, tuple, set, frozenset)) and g:
        return [str(x) for x in g]
    return list(getattr(creds, "scopes", None) or GOOGLE_MULTI_SCOPES)


def upsert_account(creds, label: str = "", services: dict | None = None,
                   email: str | None = None) -> dict:
    """Add a new account (or update an existing one on re-consent).

    `creds` is a google credentials object freshly minted by the OAuth flow.
    Returns the public (token-free) record. Audited.
    """
    email = (email or _account_email(creds) or "").strip().lower()
    if not email:
        raise ValueError("could not determine the Google account email")
    aid = _account_id(email)
    with _LOCK:
        index = _load_index()
        accounts = index.setdefault("accounts", [])
        existing = next((r for r in accounts if r.get("id") == aid), None)
        method = _persist_token(aid, creds)
        granted = granted_scopes(creds)
        if existing:
            existing.update({
                "email": email, "status": "connected", "last_sync": _now_iso(),
                "scopes": granted, "enc_method": method,
            })
            if label:
                existing["label"] = label
            if services is not None:
                existing["services"] = _normalize_services(services)
            rec = existing
            event = "reconnect"
        else:
            rec = {
                "id": aid, "email": email,
                "label": label or email.split("@")[0],
                "status": "connected",
                "services": _normalize_services(services),
                "color": _PALETTE[len(accounts) % len(_PALETTE)],
                "created": _now_iso(), "last_sync": _now_iso(),
                "scopes": granted, "enc_method": method,
            }
            accounts.append(rec)
            event = "connect"
        _save_index(index)
    cs.audit_event(_AUDIT_CATEGORY, event, account_id=aid, label=rec.get("label"),
                   enc_method=method, scopes=len(rec.get("scopes", [])), success=True)
    return _public_record(rec)


def _normalize_services(services: dict | None) -> dict:
    base = {"gmail": True, "calendar": True, "drive": True,
            "docs": True, "tasks": True, "contacts": True}
    if isinstance(services, dict):
        for k in base:
            if k in services:
                base[k] = bool(services[k])
    return base


def set_services(account_id: str, services: dict) -> dict | None:
    with _LOCK:
        index = _load_index()
        rec = next((r for r in index.get("accounts", []) if r.get("id") == account_id), None)
        if not rec:
            return None
        rec["services"] = _normalize_services({**rec.get("services", {}), **(services or {})})
        _save_index(index)
    cs.audit_event(_AUDIT_CATEGORY, "set_services", account_id=account_id,
                   services=rec["services"], success=True)
    return _public_record(rec)


def set_label(account_id: str, label: str) -> dict | None:
    label = (label or "").strip()
    if not label:
        return None
    with _LOCK:
        index = _load_index()
        rec = next((r for r in index.get("accounts", []) if r.get("id") == account_id), None)
        if not rec:
            return None
        rec["label"] = label[:60]
        _save_index(index)
    cs.audit_event(_AUDIT_CATEGORY, "set_label", account_id=account_id, success=True)
    return _public_record(rec)


def remove_account(account_id: str) -> bool:
    """Revoke the grant at Google (best-effort), delete the encrypted token, and
    drop the index entry. Audited. False when there is no such account, or its token
    could not be deleted (it then stays listed)."""
    out = remove_account_detail(account_id)
    return bool(out and out.get("removed"))


def remove_account_detail(account_id: str):
    """remove_account, saying what happened: None when there is no such account, else
    {"removed", "revoked_at_google", "last_account"}. With the last account gone, the
    record of which Google services answered goes too (connector contract, NS-23.1-6)."""
    with _LOCK:
        index = _load_index()
        accounts = index.get("accounts", [])
        rec = next((r for r in accounts if r.get("id") == account_id), None)
        if not rec:
            return None
        # Best-effort remote revocation before we delete the local token.
        revoked = _revoke_remote(account_id)
        token_deleted = legacy_deleted = True
        try:
            _token_path(account_id).unlink(missing_ok=True)
        except Exception:
            token_deleted = False
        if not token_deleted:
            # The account stays listed (and its Remove button with it) while its token is
            # still on this PC: removing it from the list would hide a token left behind.
            cs.audit_event(_AUDIT_CATEGORY, "disconnect", account_id=account_id,
                           remote_revoked=revoked, token_deleted=False, success=False)
            return {"removed": None, "revoked_at_google": bool(revoked), "last_account": False,
                    "token_deleted": False, "legacy_deleted": True}
        index["accounts"] = [r for r in accounts if r.get("id") != account_id]
        _save_index(index)
        last = not index["accounts"]
        if last:
            # Nothing of Google's sign-in is left behind with the last account: the record of
            # which services answered, and the plaintext token the older single-account
            # connect page wrote (calendar_engine.GOOGLE_TOKEN_PATH).
            try:
                _SERVICE_STATE_FILE.unlink(missing_ok=True)
            except Exception:
                pass
            try:
                from agent_friday.services.calendar_engine import GOOGLE_TOKEN_PATH as _legacy
                _legacy.unlink(missing_ok=True)
            except Exception:
                legacy_deleted = False
    cs.audit_event(_AUDIT_CATEGORY, "disconnect", account_id=account_id,
                   remote_revoked=revoked, legacy_deleted=legacy_deleted, success=True)
    return {"removed": account_id, "revoked_at_google": bool(revoked), "last_account": last,
            "token_deleted": True, "legacy_deleted": legacy_deleted}


def _revoke_remote(account_id: str) -> bool:
    """POST the refresh token to Google's revoke endpoint. Never logs the token."""
    try:
        creds = _raw_credentials(account_id)
        token = getattr(creds, "refresh_token", None) or getattr(creds, "token", None)  # pragma: allowlist secret
        if not token:
            return False
        import requests
        resp = requests.post(
            "https://oauth2.googleapis.com/revoke",
            params={"token": token},
            headers={"content-type": "application/x-www-form-urlencoded"},
            timeout=10,
        )
        return resp.status_code == 200
    except Exception:
        return False


def _raw_credentials(account_id: str):
    """Load the stored credentials object WITHOUT refresh/audit (internal)."""
    if not isinstance(account_id, str) or not _ACCOUNT_ID.fullmatch(account_id):
        return None
    p = _token_path(account_id)
    if not p.exists():
        return None
    rec = next((r for r in _load_index().get("accounts", []) if r.get("id") == account_id), None)
    scopes = (rec or {}).get("scopes")
    token_json = cs.read_secret(p).decode("utf-8")
    return _creds_from_json(token_json, scopes)


def credentials_for(account_id: str):
    """Return a valid google credentials object for an account, refreshing and
    persisting if needed. INTERNAL — never expose the result to the frontend.

    Refresh failures are isolated per account: the account is marked
    'needs_reauth' and None is returned; other accounts are untouched.

    North-star A16a: before the owner chooses where Friday thinks, no Google
    connector is used. None is returned and the stored status is left exactly
    as it was (this is not a fault of the account).
    """
    from agent_friday.services.cloud_intent import outbound_held
    if outbound_held("connector", "google"):
        if isinstance(account_id, str):
            _LAST_PROBLEM[account_id] = "route_not_chosen"
        return None
    _migrate_legacy_if_needed()
    try:
        creds = _raw_credentials(account_id)
    except Exception as e:
        # A decryption failure is not a revoked grant. See
        # `_classify_credential_error` and the "unreadable" entry above.
        _LAST_PROBLEM[account_id] = _classify_credential_error(e)
        _mark_status(account_id, _LAST_PROBLEM[account_id])
        cs.audit_event(_AUDIT_CATEGORY, "access", account_id=account_id,
                       success=False, error=type(e).__name__,
                       detail=ExceptionText(str(e)[:200]))
        return None
    if creds is None:
        # NO TOKEN ON DISK, and the index still claiming whatever it last
        # claimed. Returning None while leaving the stored status alone is how
        # "connected" survived an account that could not produce a credential
        # at all - the settings page said fine, every fetch came back empty,
        # and nothing wrote down that they disagreed.
        _LAST_PROBLEM[account_id] = "disconnected"
        _mark_status(account_id, "disconnected")
        cs.audit_event(_AUDIT_CATEGORY, "access", account_id=account_id,
                       success=False, error="NoStoredToken")
        return None
    if creds.refresh_token and (creds.expired or not creds.valid):
        if _REFUSED.get(account_id) == _token_print(creds):
            # Google already refused this very token: asking again changes nothing.
            _LAST_PROBLEM[account_id] = "needs_reauth"
            return None
        try:
            from google.auth.transport.requests import Request as GoogleRequest
            creds.refresh(GoogleRequest())
        except Exception as e:
            cs.audit_event(_AUDIT_CATEGORY, "refresh", account_id=account_id,
                           success=False, error=type(e).__name__)
            if _refresh_failure_is_transient(e):
                # Google could not be REACHED (no network yet after a restart
                # or a resume, a timeout, a 5xx). That says nothing about the
                # grant, so the stored status stays as it was and the caller
                # hears "could not check yet", not "needs reconnecting".
                _LAST_PROBLEM[account_id] = "unreachable"
                _log.warning("google account ref=%s: token refresh could not reach Google "
                             "(%s); status left unchanged, will retry on next use",
                             _log_ref(account_id), type(e).__name__)
                return None
            _LAST_PROBLEM[account_id] = "needs_reauth"
            _REFUSED[account_id] = _token_print(creds)
            _mark_status(account_id, "needs_reauth")
            return None
        _REFUSED.pop(account_id, None)
        try:
            _persist_token(account_id, creds)
        except Exception as e:
            # The refresh WORKED; only saving the new token failed (on Windows a
            # concurrent reader can hold the file during the atomic replace).
            # The credential in hand is valid, so use it; the next refresh
            # writes it again.
            _log.warning("google account ref=%s: refreshed token could not be saved (%s); "
                         "using it in memory", _log_ref(account_id), type(e).__name__)
        _mark_status(account_id, "connected", touch_sync=True)
        cs.audit_event(_AUDIT_CATEGORY, "refresh", account_id=account_id, success=True)
    if not creds or not creds.valid:
        # Expired with no refresh token to spend: the grant really is gone and
        # reconnecting really is the remedy. This branch used to return None
        # silently, leaving the index saying "connected" for an account that
        # could not answer a single call.
        _LAST_PROBLEM[account_id] = "needs_reauth"
        _mark_status(account_id, "needs_reauth")
        cs.audit_event(_AUDIT_CATEGORY, "access", account_id=account_id,
                       success=False, error="NoUsableCredential")
        return None
    # SUCCESS CLEARS A STALE FAILURE. Only a successful *refresh* used to write
    # "connected" back, so an account marked bad by one transient failure stayed
    # bad for as long as its token remained valid - no refresh was due, so
    # nothing ever said otherwise, and every fetch skipped it: accounts
    # reading fine, audit full of success=true, and the connectors page
    # insisting they needed reauthorising.
    #
    # This is the other half of "the status is a live check, not a remembered
    # claim". A verdict that can only ever get worse is not a health check.
    try:
        if (_load_index_status(account_id) or "") != "connected":
            _mark_status(account_id, "connected", touch_sync=True)
    except Exception:
        pass
    _LAST_PROBLEM.pop(account_id, None)
    cs.audit_event(_AUDIT_CATEGORY, "access", account_id=account_id, success=True)
    return creds


def _load_index_status(account_id: str) -> str | None:
    rec = next((r for r in _load_index().get("accounts", [])
                if r.get("id") == account_id), None)
    return (rec or {}).get("status")


def _mark_status(account_id: str, status: str, touch_sync: bool = False) -> None:
    with _LOCK:
        index = _load_index()
        rec = next((r for r in index.get("accounts", []) if r.get("id") == account_id), None)
        if not rec:
            return
        rec["status"] = status
        if touch_sync:
            rec["last_sync"] = _now_iso()
        _save_index(index)


def primary_account_id() -> str | None:
    accts = _load_index().get("accounts", [])
    return accts[0]["id"] if accts else None


def primary_credentials():
    """Credentials for the first connected account — the back-compat anchor for
    the legacy single-account code paths."""
    aid = primary_account_id()
    return credentials_for(aid) if aid else None


# ── legacy migration ─────────────────────────────────────────────────────────
def _migrate_legacy_if_needed() -> None:
    """Import the legacy single-account ~/.friday/google_token.json as the first
    multi-account entry ("Personal"), encrypt it, then remove the plaintext file.

    Runs at most once per process and is a no-op if accounts already exist or no
    legacy token is present. This is what makes the rollout non-breaking: after
    migration the old _google_credentials() path resolves through this module.
    """
    global _MIGRATION_DONE
    if _MIGRATION_DONE:
        return
    with _LOCK:
        if _MIGRATION_DONE:
            return
        _MIGRATION_DONE = True
        if _load_index().get("accounts"):
            return
        if not GOOGLE_TOKEN_PATH.exists():
            return
        try:
            from google.oauth2.credentials import Credentials
            creds = Credentials.from_authorized_user_file(str(GOOGLE_TOKEN_PATH), _LEGACY_SCOPES)
        except Exception as e:
            cs.audit_event(_AUDIT_CATEGORY, "migrate", success=False, error=type(e).__name__)
            return
        try:
            email = _account_email(creds)
            rec = upsert_account(creds, label="Personal", email=email)
            # Verify the encrypted copy round-trips before destroying plaintext.
            check = _raw_credentials(rec["id"])
            if check is not None:
                GOOGLE_TOKEN_PATH.unlink(missing_ok=True)
            cs.audit_event(_AUDIT_CATEGORY, "migrate", account_id=rec["id"],
                           plaintext_removed=check is not None, success=True)
        except Exception as e:
            cs.audit_event(_AUDIT_CATEGORY, "migrate", success=False, error=type(e).__name__)


# ── merged / per-account data fetches (token-free output) ────────────────────
def _accounts_with(service: str) -> list:
    """Accounts that have `service` switched on AND are actually usable.

    FAIL CLOSED, via the one derivation. This used to read
    `status != "needs_reauth"`, which is a deny-list of exactly one value in
    a module whose header says health is never inferred from a record
    existing. Every other unhealthy state - "error", "disconnected",
    "revoked", a missing status, and the "unreadable" state - passed straight through it as usable. `account_health` is
    where usability is decided for every other surface; a fetch path that
    decides it a second way is how the connectors page and the data end up
    telling the user different stories.
    """
    out = []
    for r in _load_index().get("accounts", []):
        if not r.get("services", {}).get(service, True):
            continue
        if not account_health(r).get("healthy"):
            continue
        out.append(r)
    return out


# HOW FAR BACK "recent" REACHES, in days.
#
# A window hardcoded to 1 day inside the query string makes `limit` a lie:
# asking for 50 messages from an account that received 6 in the last 24
# hours returns 6, and the inbox then reports that as the account's whole
# state -- an account with steady traffic spread over a week looks far
# emptier than it is. A cap no caller asked for and none could change is the
# defect either way.
#
# Settable rather than merely widened: the right window depends on how much
# mail an account gets, which is not a thing this module can know.
_DEFAULT_GMAIL_WINDOW_DAYS = 7


# ── per-service condition at the provider ───────────────────────────────────
#
# AN ACCOUNT BEING HEALTHY DOES NOT MEAN EVERY SERVICE ON IT WORKS. Accounts
# can be connected, their tokens valid, their `services` maps carrying
# `drive: true` - and every Drive call return `403 Google Drive API has not
# been used in project <id> before or it is disabled`, because the Drive API
# was never switched on for the Cloud project. Unless that is recorded, the
# connectors page reports Drive as on, the model is told Drive is available,
# and the only evidence is a 403 thrown away inside an errors list nobody
# surfaces.
#
# A CONDITION AT THE PROVIDER IS STICKY UNTIL IT ISN'T. It is not a transient:
# enabling an API is a deliberate act in a console, so the condition persists
# until someone performs it. It is therefore worth recording - but cleared the
# instant a call succeeds, because a verdict that can only get worse is not a
# health check (the same rule `credentials_for` follows).

_SERVICE_STATE_FILE = ACCOUNTS_DIR / "service_state.json"

#: Substrings that mean "the provider has turned this off", as opposed to a
#: network blip. Matched conservatively: anything not recognised here is left
#: alone rather than recorded as a provider condition, because wrongly marking
#: a service degraded is the same class of mistake as wrongly marking an
#: account revoked.
_PROVIDER_OFF_SIGNS = (
    "has not been used in project",
    "is disabled",
    "accessnotconfigured",
    "insufficient authentication scopes",
    "insufficientpermissions",
)


#: How long a recorded provider-side refusal may be PRESENTED AS CURRENT.
#:
#: The record itself is kept indefinitely -- enabling an API is a console act, so
#: the condition is sticky -- but a reading has an age, and past this one it is
#: history rather than a measurement. Without an expiry, Drive keeps reporting
#: "not activated" long after the user has activated it, correcting itself only
#: when something happens to call Drive. A verdict that can be revised only by the
#: call it discourages cannot self-correct.
#:
#: The asymmetry decides the direction. If the service really is still off, the
#: cost of expiring is one failed call whose error re-records the condition
#: immediately. If it has been fixed, the cost of NOT expiring is a capability
#: disabled indefinitely for no reason. Ten minutes is short enough that a user
#: who flips the switch and comes back sees it work, and long enough that a
#: genuinely disabled API is not retried on every render.
_PROVIDER_OFF_TTL_S = 600.0


def _verdict_age_s(at) -> float | None:
    """Seconds since an ISO timestamp, or None when it cannot be read.

    None means "I do not know how old this is", which is deliberately NOT
    treated as fresh: records written before the TTL existed carry no `at`, and
    showing an undated refusal as the current state is the exact claim being
    fixed here.
    """
    if not at:
        return None
    try:
        from datetime import datetime, timezone
        when = datetime.fromisoformat(str(at))
        if when.tzinfo is None:
            when = when.replace(tzinfo=timezone.utc)
        return max(0.0, (datetime.now(timezone.utc) - when).total_seconds())
    except Exception:
        return None


def _load_service_state() -> dict:
    try:
        return json.loads(_SERVICE_STATE_FILE.read_text(encoding="utf-8")) or {}
    except Exception:
        return {}


def _save_service_state(state: dict) -> None:
    try:
        ACCOUNTS_DIR.mkdir(parents=True, exist_ok=True)
        tmp = _SERVICE_STATE_FILE.with_name(_SERVICE_STATE_FILE.name + ".tmp")
        tmp.write_text(json.dumps(state, indent=2), encoding="utf-8")
        tmp.replace(_SERVICE_STATE_FILE)
    except Exception:
        pass


def note_service_result(service: str, ok: bool, detail: str = "") -> None:
    """Record whether `service` is switched on at the provider.

    Only a RECOGNISED provider-side refusal is recorded. A timeout, a 500 or an
    unfamiliar message leaves the state untouched: "I could not check" is not
    "it is off", the same rule the seat probes and the credential classifier
    already follow.
    """
    state = _load_service_state()
    cur = state.get(service) or {}
    if ok:
        if cur.get("blocked"):
            state[service] = {"blocked": False, "detail": "",
                              "at": _now_iso()}
            _save_service_state(state)
        return
    low = (detail or "").lower()
    if not any(sign in low for sign in _PROVIDER_OFF_SIGNS):
        return
    if cur.get("blocked") and cur.get("detail") == detail:
        return
    state[service] = {"blocked": True, "detail": (detail or "")[:400],
                      "at": _now_iso()}
    _save_service_state(state)


def service_health(service: str):
    """Whether `service` can actually be used right now, across all accounts.

    Three questions, in order, because they have different answers and the
    surfaces that ask only the first are the ones that lie:

      1. Is any account configured for it at all?      -> ABSENT
      2. Are those accounts usable?                    -> NEEDS_USER / UNREADABLE
      3. Is the service switched on at the provider?   -> DEGRADED

    `routes/news.py` reported Gmail AND Calendar as connected from one check of
    the primary account's credentials, which answers none of these three.
    """
    from agent_friday.services import connector_health as _ch
    recs = [r for r in _load_index().get("accounts", [])
            if r.get("services", {}).get(service, True)]
    if not recs:
        return _ch.Health(state=_ch.ABSENT, source="google_accounts",
                          source_state="no-account",
                          summary="No Google account has %s switched on" % service)
    healths = [_ch.from_google_account(r) for r in recs]
    worst = _ch.worst(healths)
    if not worst.healthy:
        return worst
    cur = (_load_service_state().get(service) or {})
    if cur.get("blocked"):
        age = _verdict_age_s(cur.get("at"))
        if age is not None and age <= _PROVIDER_OFF_TTL_S:
            return _ch.Health(
                state=_ch.DEGRADED, source="google_accounts",
                source_state="provider-off", action="enable_api",
                detail=str(cur.get("detail") or ""),
                summary="Your Google account is connected, but %s is switched "
                        "off at Google for this project" % service)
        # Older than the TTL, or undated: this is a memory, not a reading. Say
        # so and let the service be used, because the next real call is what
        # settles it -- `note_service_result` records the outcome either way.
        import dataclasses as _dc
        seen = cur.get("at") or "an unknown time"
        return _dc.replace(
            worst, verified=False, stale=True,
            source="google_accounts", source_state="provider-off-unconfirmed",
            detail=str(cur.get("detail") or ""),
            summary="Your Google account is connected. %s was switched off at "
                    "Google when last seen (%s) and has not been re-checked "
                    "since, so it may already be on -- the next call will "
                    "settle it." % (service, seen))
    return worst


def _gmail_window_days(override: int | None = None) -> int:
    """Days of history a Gmail fetch covers. Caller > settings > default."""
    if override:
        try:
            return max(1, int(override))
        except Exception:
            pass
    try:
        from agent_friday.core import _load_settings
        v = (_load_settings() or {}).get("gmail_window_days")
        if v:
            return max(1, int(v))
    except Exception:
        pass
    return _DEFAULT_GMAIL_WINDOW_DAYS


def merged_gmail(limit_per_account: int = 15, days: int | None = None,
                  query: str | None = None) -> dict:
    """Gmail across all gmail-enabled accounts, each thread badged with the
    account it came from. Returns {accounts:[...], messages:[...], errors:[...]}.

    `days` overrides the configured window (see `_gmail_window_days`).
    `query` is a real Gmail search string (from:, subject:, quotes, booleans,
    newer_than:, etc.). When given, it is sent to Gmail's own `q=` parameter
    instead of the fixed unread/recent-window default -- Gmail does the
    matching, not a local substring filter over a tiny fetched window."""
    _migrate_legacy_if_needed()
    messages, errors, used, incomplete = [], [], [], []
    for rec in _accounts_with("gmail"):
        aid = rec["id"]
        creds = credentials_for(aid)
        if not creds and last_problem(aid) == "unreachable":
            # Not a broken grant: Google could not be reached to refresh it
            # (typically the first minute after a restart). Say so.
            errors.append({"account_id": aid, "label": rec.get("label"), "kind": "unavailable",
                           "error": "could not reach Google to check this account yet; "
                                    "it will be tried again"})
            continue
        if not creds:
            errors.append({"account_id": aid, "label": rec.get("label"),
                           "error": "needs_reauth"})
            continue
        used.append(_public_record(rec))
        for m in _gmail_for_creds(creds, limit_per_account, days=days, query=query):
            if m.get("more_available"):
                incomplete.append({"account_id": aid, "label": rec.get("label"),
                                   "estimated_total": m.get("estimate") or 0,
                                   "why": "this account has more matching mail than was read"})
                continue
            if "error" in m:
                errors.append({"account_id": aid, "label": rec.get("label"), "error": m["error"],
                               "kind": m.get("error_kind", "other"), "partial": bool(m.get("partial"))})
                continue
            m["account_id"] = aid
            m["account_label"] = rec.get("label")
            m["account_email"] = rec.get("email")
            m["account_color"] = _account_color(rec)
            messages.append(m)
    messages.sort(key=lambda m: m.get("timestamp", ""), reverse=True)
    return {"accounts": used, "messages": messages, "errors": errors, "incomplete": incomplete}


def _gmail_for_creds(creds, limit: int, days: int | None = None,
                      query: str | None = None) -> list:
    """Fetch messages for one account's credentials.

    When `query` is given (a real Gmail search string), it is sent directly
    as Gmail's own `q=`. With no query, the unread/recent-window default.

    Calls go through services/gmail_api: rate limits are retried with
    backoff and message details come from one batch request per 50 ids.
    Whatever was fetched before a failure is kept, and the failure is
    appended as {"error", "error_kind"} -- callers must report it, never
    read it as "no mail"."""
    try:
        from googleapiclient.discovery import build
    except Exception as e:
        return [{"error": ExceptionText(f"google-api-python-client not installed: {e}"), "error_kind": "other"}]
    from agent_friday.services import gmail_api
    out, seen = [], set()
    try:
        svc = build("gmail", "v1", credentials=creds, cache_discovery=False)
        q = (query or "").strip()
        if q:
            queries = (q,)
        else:
            window = "newer_than:%dd" % _gmail_window_days(days)
            queries = (f"is:unread {window}", window)
        ids, more, estimate = [], False, 0
        for qs in queries:
            resp = gmail_api.execute(svc.users().messages().list(userId="me", q=qs, maxResults=limit))
            for ref in resp.get("messages", []):
                mid = ref.get("id")
                if mid and mid not in seen:
                    seen.add(mid)
                    ids.append(mid)
            # Gmail's own word that the list goes on: what was read is not the total.
            if resp.get("nextPageToken"):
                more = True
                estimate = max(estimate, int(resp.get("resultSizeEstimate") or 0))
            if len(ids) >= limit:
                break
        if len(ids) > limit:
            more = True
        ids = ids[:limit]
        got, failed = gmail_api.batch_get(
            svc, ids, fmt="metadata",
            headers=["From", "To", "Cc", "Subject", "Date", "Content-Type", "Message-ID", "List-Unsubscribe"])
        for mid in ids:
            msg = got.get(mid)
            if not msg:
                continue
            headers = {h["name"].lower(): h["value"]
                       for h in msg.get("payload", {}).get("headers", [])}
            ts = msg.get("internalDate")
            try:
                ts_iso = datetime.fromtimestamp(int(ts) / 1000).isoformat() if ts else (headers.get("date") or "")
            except Exception:
                ts_iso = headers.get("date") or ""
            labels = msg.get("labelIds", []) or []
            ctype = (headers.get("content-type") or msg.get("payload", {}).get("mimeType") or "").lower()
            out.append({
                # Gmail's id rides alongside, not as "id": Friday's local
                # message state (archive, snooze, lane overrides) is keyed by
                # the id _message_id() derives for mail without one.
                "gmail_id": mid,
                "sender": headers.get("from", "unknown"),
                "to": headers.get("to", ""),
                "cc": headers.get("cc", ""),
                "subject": headers.get("subject", "(no subject)"),
                "snippet": (msg.get("snippet") or "").strip(),
                "timestamp": ts_iso,
                "thread_id": msg.get("threadId", ""),
                "labels": labels,
                "unread": "UNREAD" in labels,
                "list_unsubscribe": bool(headers.get("list-unsubscribe")),
                # multipart/mixed is how mail carries attachments; metadata
                # format has no part list, so this is the cheap signal
                "has_attachment": ctype.startswith("multipart/mixed"),
            })
        # A message deleted between the list and the read is gone, not a failed read.
        failed = [f for f in (failed or []) if f.get("kind") != "not_found"]
        if more:
            out.append({"more_available": True, "estimate": estimate})
        if failed:
            kinds = {f.get("kind") for f in failed}
            out.append({"error": "%d of %d messages could not be read: %s"
                                 % (len(failed), len(ids), failed[0].get("message")),
                        "error_kind": "rate_limited" if "rate_limited" in kinds else failed[0].get("kind", "other"),
                        # partial only when some mail WAS read; none read is a failed search
                        "partial": any("gmail_id" in m for m in out)})
        return out
    except gmail_api.GmailError as e:
        return out + [{"error": e.message, "error_kind": e.kind, "partial": bool(out)}]
    except Exception as e:
        d = gmail_api.describe(e)
        return out + [{"error": d["message"], "error_kind": d["kind"], "partial": bool(out)}]


#: The most pages one account's list is read to (each page up to Google's own maximum).
#: Beyond that the answer says there was more, never that it was all (NS-34.11-1).
MAX_LIST_PAGES = 4


def merged_calendar(days: int = 2) -> dict:
    """Events across all calendar-enabled accounts for [today, today+days),
    each event colored/tagged with its source account."""
    _migrate_legacy_if_needed()
    events, errors, used, incomplete = [], [], [], []
    now = datetime.now().astimezone()
    start = now.replace(hour=0, minute=0, second=0, microsecond=0)
    end = start + timedelta(days=max(1, days))
    for rec in _accounts_with("calendar"):
        aid = rec["id"]
        creds = credentials_for(aid)
        if not creds:
            errors.append({"account_id": aid, "label": rec.get("label"), "error": "needs_reauth"})
            continue
        used.append(_public_record(rec))
        for ev in _calendar_for_creds(creds, start, end):
            if ev.get("more_available"):
                incomplete.append({"account_id": aid, "label": rec.get("label"),
                                   "why": "this account has more events than were read"})
                continue
            if "error" in ev:
                errors.append({"account_id": aid, "label": rec.get("label"), "error": ev["error"]})
                continue
            ev["account_id"] = aid
            ev["account_label"] = rec.get("label")
            ev["account_email"] = rec.get("email")
            ev["account_color"] = _account_color(rec)
            events.append(ev)
    events.sort(key=lambda e: e.get("start_time", ""))
    # `incomplete`: accounts read in part (more than was fetched); not an error, never a total.
    return {"accounts": used, "events": events, "errors": errors, "incomplete": incomplete}


def _calendar_for_creds(creds, start, end) -> list:
    try:
        from googleapiclient.discovery import build
    except Exception as e:
        return [{"error": ExceptionText(f"google-api-python-client not installed: {e}")}]
    try:
        svc = build("calendar", "v3", credentials=creds, cache_discovery=False)
        items, token = [], None
        for _page in range(MAX_LIST_PAGES):
            kw = dict(calendarId="primary", timeMin=start.isoformat(), timeMax=end.isoformat(),
                      singleEvents=True, orderBy="startTime", maxResults=250)
            if token:
                kw["pageToken"] = token
            resp = svc.events().list(**kw).execute()
            items.extend(resp.get("items", []))
            token = resp.get("nextPageToken")
            if not token:
                break
        out = []
        for ev in items:
            s, e = ev.get("start", {}), ev.get("end", {})
            out.append({
                "id": ev.get("id", ""),
                "html_link": ev.get("htmlLink", ""),        # the event's own page; a briefing item links to it
                "title": ev.get("summary", "(untitled)"),
                "start_time": s.get("dateTime") or s.get("date") or "",
                "end_time": e.get("dateTime") or e.get("date") or "",
                "location": ev.get("location", ""),
                "attendees": [a.get("email", "") for a in ev.get("attendees", []) if a.get("email")],
                "description": (ev.get("description") or "").strip()[:500],
            })
        if token:
            out.append({"more_available": True})      # read up to MAX_LIST_PAGES pages; there is more
        return out
    except Exception as e:
        return [{"error": ExceptionText(f"Calendar fetch failed: {e}")}]


def drive_list(account_id: str, folder_id: str = "root", page_size: int = 50) -> dict:
    """Browse one account's Drive (file trees are NOT merged — that's confusing).
    Returns {account, files:[...]} with no token material."""
    _migrate_legacy_if_needed()
    rec = next((r for r in _load_index().get("accounts", []) if r.get("id") == account_id), None)
    if not rec:
        return {"error": "unknown account"}
    if not rec.get("services", {}).get("drive", True):
        return {"error": "drive disabled for this account"}
    creds = credentials_for(account_id)
    if not creds:
        return {"error": "needs_reauth", "account_id": account_id}
    try:
        from googleapiclient.discovery import build
    except Exception as e:
        return {"error": ExceptionText(f"google-api-python-client not installed: {e}")}
    try:
        svc = build("drive", "v3", credentials=creds, cache_discovery=False)
        q = f"'{folder_id}' in parents and trashed = false"
        resp = svc.files().list(
            q=q, pageSize=min(page_size, 200), orderBy="folder,modifiedTime desc",
            fields="files(id,name,mimeType,modifiedTime,size,webViewLink,iconLink)",
        ).execute()
        files = []
        for f in resp.get("files", []):
            files.append({
                "id": f.get("id"), "name": f.get("name"),
                "mime_type": f.get("mimeType"),
                "is_folder": f.get("mimeType") == "application/vnd.google-apps.folder",
                "modified": f.get("modifiedTime"), "size": f.get("size"),
                "link": f.get("webViewLink"), "icon": f.get("iconLink"),
            })
        note_service_result("drive", True)
        return {"account": _public_record(rec), "folder_id": folder_id, "files": files}
    except Exception as e:
        # A 403 saying the API is off at the Cloud project is the difference
        # between "Drive is broken" and "Drive was never switched on", and the
        # user can only act on the second if someone writes it down.
        note_service_result("drive", False, exception_text(e))
        return {"error": ExceptionText(f"Drive fetch failed: {e}"), "account_id": account_id}


def merged_drive_search(query: str = "", max_results: int = 20) -> dict:
    """Search file/folder NAMES across every drive-enabled account, merged and
    badged with source account — the natural shape for a chat search. Kept
    separate from drive_list() (single-account folder browse, used by the
    Drive UI panel) — merging a file TREE is confusing, merging search hits
    isn't."""
    _migrate_legacy_if_needed()
    files, errors, used = [], [], []
    for rec in _accounts_with("drive"):
        aid = rec["id"]
        creds = credentials_for(aid)
        if not creds:
            errors.append({"account_id": aid, "label": rec.get("label"), "error": "needs_reauth"})
            continue
        used.append(_public_record(rec))
        _saw_result = False
        for f in _drive_search_for_creds(creds, query, max_results):
            if "error" in f:
                errors.append({"account_id": aid, "label": rec.get("label"), "error": f["error"]})
                # The 403 that was being thrown away. See note_service_result.
                note_service_result("drive", False, str(f["error"]))
                _saw_result = True
                continue
            _saw_result = True
            note_service_result("drive", True)
            f["account_id"] = aid
            f["account_label"] = rec.get("label")
            f["account_email"] = rec.get("email")
            files.append(f)
    return {"accounts": used, "files": files, "errors": errors}


def _drive_search_for_creds(creds, query: str, max_results: int) -> list:
    try:
        from googleapiclient.discovery import build
    except Exception as e:
        return [{"error": ExceptionText(f"google-api-python-client not installed: {e}")}]
    try:
        svc = build("drive", "v3", credentials=creds, cache_discovery=False)
        safe_q = (query or "").strip().replace("\\", "\\\\").replace("'", "\\'")
        q = f"name contains '{safe_q}' and trashed = false" if safe_q else "trashed = false"
        resp = svc.files().list(
            q=q, pageSize=min(max_results, 50), orderBy="modifiedTime desc",
            fields="files(id,name,mimeType,modifiedTime,size,webViewLink)",
        ).execute()
        out = []
        for f in resp.get("files", []):
            out.append({
                "id": f.get("id"), "name": f.get("name"),
                "mime_type": f.get("mimeType"),
                "modified": f.get("modifiedTime"),
                "link": f.get("webViewLink"),
            })
        return out
    except Exception as e:
        return [{"error": ExceptionText(f"Drive search failed: {e}")}]


_DOC_MIME = "application/vnd.google-apps.document"
_SHEET_MIME = "application/vnd.google-apps.spreadsheet"


def read_doc_or_sheet(account_id: str, file_id: str, mime_type: str | None = None) -> dict:
    """Read a Google Doc's text, or a Sheet's first-tab values, by file id (get
    the id from merged_drive_search() first). `mime_type`, if already known
    from that search, skips an extra Drive metadata lookup."""
    creds = credentials_for(account_id)
    if not creds:
        return {"error": "needs_reauth", "account_id": account_id}
    try:
        from googleapiclient.discovery import build
    except Exception as e:
        return {"error": ExceptionText(f"google-api-python-client not installed: {e}")}
    name = ""
    try:
        if not mime_type:
            drive_svc = build("drive", "v3", credentials=creds, cache_discovery=False)
            meta = drive_svc.files().get(fileId=file_id, fields="name,mimeType").execute()
            mime_type = meta.get("mimeType")
            name = meta.get("name", "")
        if mime_type == _DOC_MIME:
            docs_svc = build("docs", "v1", credentials=creds, cache_discovery=False)
            doc = docs_svc.documents().get(documentId=file_id).execute()
            return {"name": name or doc.get("title", ""), "type": "doc",
                   "content": _extract_doc_text(doc)[:20000]}
        if mime_type == _SHEET_MIME:
            sheets_svc = build("sheets", "v4", credentials=creds, cache_discovery=False)
            meta = sheets_svc.spreadsheets().get(spreadsheetId=file_id).execute()
            first_sheet = None
            if meta.get("sheets"):
                first_sheet = meta["sheets"][0]["properties"]["title"]
            values = []
            if first_sheet:
                resp = sheets_svc.spreadsheets().values().get(
                    spreadsheetId=file_id, range=f"{first_sheet}!A1:Z200",
                ).execute()
                values = resp.get("values", [])
            return {"name": name or meta.get("properties", {}).get("title", ""),
                   "type": "sheet", "sheet_name": first_sheet, "rows": values[:200]}
        return {"error": f"Unsupported file type for reading: {mime_type}"}
    except Exception as e:
        return {"error": ExceptionText(f"Doc/Sheet read failed: {e}")}


def _extract_doc_text(doc: dict) -> str:
    """Flatten a Google Docs API document body into plain text."""
    out = []
    for el in doc.get("body", {}).get("content", []):
        para = el.get("paragraph")
        if not para:
            continue
        for run in para.get("elements", []):
            text_run = run.get("textRun")
            if text_run:
                out.append(text_run.get("content", ""))
    return "".join(out)


def merged_tasks(max_results: int = 50) -> dict:
    """Open tasks across every tasks-enabled account, each badged with its
    source account and task list."""
    _migrate_legacy_if_needed()
    tasks, errors, used, incomplete = [], [], [], []
    for rec in _accounts_with("tasks"):
        aid = rec["id"]
        creds = credentials_for(aid)
        if not creds:
            errors.append({"account_id": aid, "label": rec.get("label"), "error": "needs_reauth"})
            continue
        used.append(_public_record(rec))
        for t in _tasks_for_creds(creds, max_results):
            if t.get("more_available"):
                incomplete.append({"account_id": aid, "label": rec.get("label"),
                                   "why": "this account has more open tasks than were read"})
                continue
            if "error" in t:
                errors.append({"account_id": aid, "label": rec.get("label"), "error": t["error"]})
                continue
            t["account_id"] = aid
            t["account_label"] = rec.get("label")
            t["account_email"] = rec.get("email")
            tasks.append(t)
    return {"accounts": used, "tasks": tasks, "errors": errors, "incomplete": incomplete}


def _tasks_for_creds(creds, max_results: int) -> list:
    try:
        from googleapiclient.discovery import build
    except Exception as e:
        return [{"error": ExceptionText(f"google-api-python-client not installed: {e}")}]
    try:
        svc = build("tasks", "v1", credentials=creds, cache_discovery=False)
        lists, token = [], None
        for _page in range(MAX_LIST_PAGES):          # every list, not the first ten
            kw = {"maxResults": 100}
            if token:
                kw["pageToken"] = token
            lists_resp = svc.tasklists().list(**kw).execute()
            lists.extend(lists_resp.get("items", []))
            token = lists_resp.get("nextPageToken")
            if not token:
                break
        out = []
        for tl in lists:
            if len(out) > max_results:
                break        # enough read: the marker below says there is more (no further calls)
            if _inbox_fenced(None, tl.get("id")):
                continue
            items, ttoken = [], None
            for _page in range(MAX_LIST_PAGES):
                kw = {"tasklist": tl["id"], "showCompleted": False, "maxResults": 100}
                if ttoken:
                    kw["pageToken"] = ttoken
                resp = svc.tasks().list(**kw).execute()
                items.extend(resp.get("items", []))
                ttoken = resp.get("nextPageToken")
                if not ttoken:
                    break
            for t in items:
                out.append({
                    "id": t.get("id"),
                    "title": t.get("title", "(untitled)"),
                    "notes": (t.get("notes") or "")[:300],
                    "due": t.get("due", ""),
                    "status": t.get("status", "needsAction"),
                    "updated": t.get("updated", ""),
                    "list": tl.get("title", ""),
                    # Required by complete_task/update_task/delete_task — the
                    # Tasks API needs the tasklist id, not just its title, to
                    # address a task. Carrying it here means a write never has
                    # to re-fetch tasklists() to find it.
                    "tasklist_id": tl.get("id", ""),
                })
        if len(out) > max_results:
            out = out[:max_results] + [{"more_available": True}]
        elif token:
            out.append({"more_available": True})       # more lists than were read
        return out
    except Exception as e:
        return [{"error": ExceptionText(f"Tasks fetch failed: {e}")}]


# ── the inbox fence ──────────────────────────────────────────────────────────
# Friday's waiting list on the owner's phone (services/tasks_inbox) is a Google
# Tasks list that only that module may write. Every read below skips it and every
# write refuses it, whoever the caller is: Friday's own Tasks tools, a run that
# holds a run grant, a connector or a code session. A tick in that list must
# never be something Friday's own model could make.
INBOX_FENCE_REFUSAL = ("That list is Friday's waiting list on your phone. Only Friday's own "
                       "inbox may change it, and nothing else may read it as a task list.")


def _inbox_fenced(account_id, tasklist_id) -> bool:
    try:
        from agent_friday.services import tasks_inbox
        return tasks_inbox.is_inbox_list(account_id, tasklist_id)
    except ImportError:
        return False
    except Exception:
        return True                       # cannot tell: refuse


# ── writes ───────────────────────────────────────────────────────────────────
# Every write below takes an EXPLICIT account_id — never inferred, never
# fanned out across accounts like the reads above. A read from the wrong
# account is a wrong answer; a write to the wrong account is a task created,
# completed, or deleted on someone else's list. Each function also requires
# tasklist_id (except create_task, which may default to "@default") since
# the Tasks API addresses a task by (tasklist, task), not by task id alone.
def _write_task_for_creds(creds, tasklist_id: str, body: dict, task_id: str | None,
                          account_id: str | None = None, adopt: bool = False) -> dict:
    """Create (task_id=None) or patch (task_id given) one task.

    A change Google refused, could not be asked for, or did not confirm (a reply that names no
    task) comes back as an error and is noted as not done (services/connector_outcome)."""
    from agent_friday.services import connector_outcome as _co
    try:
        from googleapiclient.discovery import build
    except Exception as e:
        _co.not_done("failed", "Google Tasks")
        return {"error": ExceptionText(f"google-api-python-client not installed: {e}")}
    svc = None
    try:
        from agent_friday.services import egress_record as _er
        svc = _er.tasks(build("tasks", "v1", credentials=creds, cache_discovery=False))
        if task_id:
            result = svc.tasks().patch(tasklist=tasklist_id, task=task_id, body=body).execute()
        else:
            result = svc.tasks().insert(tasklist=tasklist_id, body=body).execute()
    except Exception as e:
        # A create that may have reached Google (a timeout, a 5xx, a dropped connection) is looked
        # for before anyone is told to check (F3): found once, it is done, and never made twice.
        found = (_find_just_made(svc, tasklist_id, body)
                 if adopt and not task_id and svc is not None and _co.classify(e) == "unconfirmed" else None)
        if found is None:
            return {"error": _co.failed(e, "Google Tasks", account_id=account_id)}
        result = found
    if not _co.confirmed(result) and adopt and not task_id and svc is not None:
        result = _find_just_made(svc, tasklist_id, body) or result
    if not _co.confirmed(result):
        return {"error": _co.not_done("unconfirmed", "Google Tasks"), "unconfirmed": True}
    # Read it back from Google (NS-4.6-1): there, with what was asked of it.
    _want = {k: body[k] for k in ("title", "status", "notes") if k in (body or {})}
    _co.reread("task", result.get("id"),
               lambda: svc.tasks().get(tasklist=tasklist_id, task=result["id"]).execute(),
               lambda r: isinstance(r, dict) and r.get("id") == result.get("id") and not r.get("deleted")
               and all((r.get(k) or "") == (v or "") for k, v in _want.items())
               and ("due" not in (body or {}) or str(r.get("due") or "")[:10] == str(body.get("due") or "")[:10]))
    return {"id": result.get("id"), "title": result.get("title", "(untitled)"),
            "status": result.get("status", "needsAction"), "due": result.get("due", "")}


#: Creates this process made, by idempotency key (F3): a repeat in the same turn returns the task
#: already made instead of making a second. Kept 30 minutes.
_RECENT_CREATES: dict = {}
_RECENT_TTL_S = 1800.0
_RECENT_LOCK = threading.Lock()


def _find_just_made(svc, tasklist_id: str, body: dict) -> dict | None:
    """The one open task with exactly this title, notes and due date changed in the last few
    minutes, when a create's reply was lost (F3; only for a create with an idempotency key). None
    when there is none or more than one: then nobody can say which, and the owner is asked to look.
    A task the owner made by hand differs in one of those far more often than not; matching all of
    them keeps Friday from adopting it (and from offering an Undo that would delete it)."""
    import datetime as _dt
    title = str((body or {}).get("title") or "")
    if not title:
        return None
    since = (_dt.datetime.now(_dt.timezone.utc) - _dt.timedelta(minutes=10)).strftime("%Y-%m-%dT%H:%M:%S.000Z")
    try:
        got = svc.tasks().list(tasklist=tasklist_id, showCompleted=True, showHidden=True,
                               updatedMin=since, maxResults=100).execute()
    except Exception as e:  # noqa: BLE001 - then nobody can say; the owner is asked to look
        _log.info("could not look for a task just made: %s", type(e).__name__)
        return None
    notes, due = str(body.get("notes") or ""), str(body.get("due") or "")[:10]
    same = [t for t in ((got or {}).get("items") or []) if isinstance(t, dict)
            and t.get("title") == title and not t.get("deleted")
            and (t.get("status") or "needsAction") == "needsAction"
            and str(t.get("notes") or "") == notes and str(t.get("due") or "")[:10] == due]
    return same[0] if len(same) == 1 else None


def _delete_task_for_creds(creds, tasklist_id: str, task_id: str,
                           account_id: str | None = None) -> dict:
    from agent_friday.services import connector_outcome as _co
    try:
        from googleapiclient.discovery import build
    except Exception as e:
        _co.not_done("failed", "Google Tasks")
        return {"error": ExceptionText(f"google-api-python-client not installed: {e}")}
    try:
        from agent_friday.services import egress_record as _er
        svc = _er.tasks(build("tasks", "v1", credentials=creds, cache_discovery=False))
        svc.tasks().delete(tasklist=tasklist_id, task=task_id).execute()
        return {"deleted": True, "id": task_id}
    except Exception as e:
        if _co._status(e) == 410:
            return {"deleted": True, "id": task_id, "already_gone": True}
        if _co._status(e) == 404:
            # nothing was read first, and the ids are the model's: a wrong or stale id is not a
            # delete that happened
            _co.not_done("refused", "Google Tasks")
            return {"error": "That task was not found in that list, so nothing was changed. "
                             "List the tasks again to get its current id.", "not_found": True}
        return {"error": _co.failed(e, "Google Tasks", account_id=account_id)}


def _gate_task_text(body: dict) -> tuple[dict, str]:
    """Classify the free-text fields of a Tasks write before they reach Google.

    title and notes are model-authored (tool args) and were the one Google
    write path with no gate (calendar writes have
    had one since security-boundary.md §19). Returns (gated_body, error);
    on error the caller refuses rather than sending unclassified text."""
    out = dict(body)
    try:
        from agent_friday.services import egress_gate as _eg
    except Exception as e:
        return out, ExceptionText(f"the privacy gate could not be reached ({e})")
    for field in ("title", "notes"):
        val = out.get(field)
        if not val:
            continue
        try:
            gated = _eg._gate_text(str(val), "google", f"tasks.{field}")
        except Exception as e:
            return out, ExceptionText(f"the privacy gate refused the {field} ({e})")
        if field == "title" and not gated:
            return out, "the title was withheld by the privacy gate"
        out[field] = gated
    return out, ""


def read_task(account_id: str, tasklist_id: str, task_id: str) -> dict | None:
    """One task as it is now ({title, notes, due, status}), for Undo to set back or make again
    (services/change_receipts). None when it cannot be read; a write never depends on it."""
    if not (account_id and tasklist_id and task_id):
        return None
    try:
        creds = credentials_for(account_id)
        if not creds:
            return None
        from googleapiclient.discovery import build
        svc = build("tasks", "v1", credentials=creds, cache_discovery=False)
        t = svc.tasks().get(tasklist=tasklist_id, task=task_id).execute()
    except Exception as e:  # noqa: BLE001 - Undo is then unavailable, said in the receipt
        _log.info("task could not be read before a change: %s", type(e).__name__)
        return None
    if not isinstance(t, dict) or not t.get("id"):
        return None
    return {"title": t.get("title") or "", "notes": t.get("notes") or "", "due": t.get("due") or "",
            "status": t.get("status") or "needsAction"}


def _no_task_credentials(account_id: str) -> dict:
    """The account produced no credentials before a Tasks change: nothing was sent. `error` keeps
    its code ("needs_reauth", or "unreachable" when the refresh never got an answer) and
    `message` says what to do."""
    from agent_friday.services import connector_outcome as _co
    message = _co.no_credentials(account_id, "Google Tasks")
    code = "unreachable" if last_problem(account_id) == "unreachable" else "needs_reauth"
    return {"error": code, "message": message, "account_id": account_id}


def _one_task_write(account_id: str, tasklist_id: str, task_id: str | None, body: dict,
                    adopt: bool = False) -> dict:
    """Shared account-resolution + audit wrapper for complete/update/create."""
    body, gate_err = _gate_task_text(body)
    if gate_err:
        return {"error": gate_err}
    if not account_id:
        return {"error": "account_id is required for a task write — call "
                         "list_tasks first to find it. Never guessed."}
    if not tasklist_id:
        return {"error": "tasklist_id is required for a task write — call "
                         "list_tasks first to find it."}
    if not tasks_writable(account_id):
        return {"error": TASKS_NOT_ALLOWED, "needs_permission": "tasks_write",
                "account_id": account_id}
    if _inbox_fenced(account_id, tasklist_id):
        return {"error": INBOX_FENCE_REFUSAL, "fenced": True}
    creds = credentials_for(account_id)
    if not creds:
        return _no_task_credentials(account_id)
    result = _write_task_for_creds(creds, tasklist_id, body, task_id, account_id,
                                   **({"adopt": True} if adopt else {}))
    ok = "error" not in result
    cs.audit_event(_AUDIT_CATEGORY, "tasks_write", account_id=account_id,
                   success=ok, error=None if ok else result.get("error"))
    if ok:
        result["account_id"] = account_id
    return result


def complete_task(account_id: str, tasklist_id: str, task_id: str) -> dict:
    """Mark one task completed, in the one account/tasklist named. No fan-out."""
    if not task_id:
        return {"error": "task_id is required."}
    return _one_task_write(account_id, tasklist_id, task_id, {"status": "completed"})


def update_task(account_id: str, tasklist_id: str, task_id: str, *,
                title: str | None = None, notes: str | None = None,
                due: str | None = None, status: str | None = None,
                clear_due: bool = False) -> dict:
    """Patch one task's fields, in the one account/tasklist named. `clear_due` removes the due
    date (Google wants null, not ""); reopening a task (status needsAction) clears its
    completed time the same way."""
    if not task_id:
        return {"error": "task_id is required."}
    body = {}
    if title is not None:
        body["title"] = title
    if notes is not None:
        body["notes"] = notes
    if due is not None:
        body["due"] = due
    if status is not None:
        body["status"] = status
        if status == "needsAction":
            body["completed"] = None
    if clear_due:
        body["due"] = None
    if not body:
        return {"error": "No fields to update (title/notes/due/status all empty)."}
    return _one_task_write(account_id, tasklist_id, task_id, body)


def create_task(account_id: str, title: str, tasklist_id: str = "@default",
                notes: str = "", due: str = "", idempotency_key: str | None = None) -> dict:
    """Create a new task in the one account named. tasklist_id defaults to the
    account's default list — "@default" is a Tasks API alias, not a lookup.

    With `idempotency_key` (F3: the same create in the same turn), a repeat returns the task
    already made, after checking it is still there, instead of making a second."""
    title = (title or "").strip()
    if not title:
        return {"error": "title is required."}
    import time as _time
    if idempotency_key:
        with _RECENT_LOCK:
            prior = _RECENT_CREATES.get(idempotency_key)
        if prior and _time.time() - prior[3] < _RECENT_TTL_S:
            still = read_task(prior[0], prior[1], prior[2])
            if still is not None:
                from agent_friday.services import connector_outcome as _co_r
                _co_r.verified("task", prior[2])      # read back just now
                return {"id": prior[2], "title": still.get("title"), "status": still.get("status"),
                        "due": still.get("due"), "account_id": prior[0],
                        "already_made": "This task was already made by this same request; it was "
                                        "not made twice."}
    body = {"title": title}
    if notes:
        body["notes"] = notes
    if due:
        body["due"] = due
    out = _one_task_write(account_id, tasklist_id or "@default", None, body,
                          **({"adopt": True} if idempotency_key else {}))
    if idempotency_key and out.get("id") and not out.get("error"):
        with _RECENT_LOCK:
            _RECENT_CREATES[idempotency_key] = (account_id, tasklist_id or "@default", out["id"], _time.time())
            for k in [k for k, v in list(_RECENT_CREATES.items()) if _time.time() - v[3] > _RECENT_TTL_S]:
                _RECENT_CREATES.pop(k, None)
    return out


def delete_task(account_id: str, tasklist_id: str, task_id: str) -> dict:
    """Permanently delete one task from the one account/tasklist named."""
    if not account_id or not tasklist_id or not task_id:
        return {"error": "account_id, tasklist_id, and task_id are all "
                         "required for a task delete — call list_tasks first "
                         "to find them. Never guessed."}
    if not tasks_writable(account_id):
        return {"error": TASKS_NOT_ALLOWED, "needs_permission": "tasks_write",
                "account_id": account_id}
    if _inbox_fenced(account_id, tasklist_id):
        return {"error": INBOX_FENCE_REFUSAL, "fenced": True}
    creds = credentials_for(account_id)
    if not creds:
        return _no_task_credentials(account_id)
    result = _delete_task_for_creds(creds, tasklist_id, task_id, account_id)
    ok = "error" not in result
    cs.audit_event(_AUDIT_CATEGORY, "tasks_write", account_id=account_id,
                   success=ok, error=None if ok else result.get("error"))
    if ok:
        result["account_id"] = account_id
    return result


def search_contacts(query: str = "", max_results: int = 15) -> dict:
    """Contacts across every contacts-enabled account matching `query`
    (name/email/phone substring, client-side filtered — avoids the People
    API's search-index warm-up quirk)."""
    _migrate_legacy_if_needed()
    contacts, errors, used = [], [], []
    for rec in _accounts_with("contacts"):
        aid = rec["id"]
        creds = credentials_for(aid)
        if not creds:
            errors.append({"account_id": aid, "label": rec.get("label"), "error": "needs_reauth"})
            continue
        used.append(_public_record(rec))
        for c in _contacts_for_creds(creds, query, max_results):
            if "error" in c:
                errors.append({"account_id": aid, "label": rec.get("label"), "error": c["error"]})
                continue
            c["account_id"] = aid
            c["account_label"] = rec.get("label")
            contacts.append(c)
    return {"accounts": used, "contacts": contacts, "errors": errors}


def _contacts_for_creds(creds, query: str, max_results: int) -> list:
    try:
        from googleapiclient.discovery import build
    except Exception as e:
        return [{"error": ExceptionText(f"google-api-python-client not installed: {e}")}]
    try:
        svc = build("people", "v1", credentials=creds, cache_discovery=False)
        ql = (query or "").strip().lower()
        out, page_token = [], None  # pragma: allowlist secret
        while len(out) < max_results:
            resp = svc.people().connections().list(
                resourceName="people/me", pageSize=200, pageToken=page_token,  # pragma: allowlist secret
                personFields="names,emailAddresses,phoneNumbers",
            ).execute()
            for p in resp.get("connections", []):
                names = p.get("names") or [{}]
                name = names[0].get("displayName", "(no name)")
                emails = [e.get("value", "") for e in (p.get("emailAddresses") or [])]
                phones = [ph.get("value", "") for ph in (p.get("phoneNumbers") or [])]
                if not ql or ql in " ".join([name] + emails + phones).lower():
                    out.append({"name": name, "emails": emails, "phones": phones})
                    if len(out) >= max_results:
                        break
            page_token = resp.get("nextPageToken")  # pragma: allowlist secret
            if not page_token:
                break
        return out
    except Exception as e:
        return [{"error": ExceptionText(f"Contacts fetch failed: {e}")}]


# ── OAuth flow helpers (per-account) ─────────────────────────────────────────
# Pinned for EVERY client type (Desktop and Web) — see multi_redirect_uri's
# docstring. Mirrors services/calendar_engine.py's GOOGLE_DESKTOP_REDIRECT_URI
# and mcp_oauth.py's http://127.0.0.1:{port}/callback pattern.
MULTI_CALLBACK_PATH = "/api/google/accounts/callback"
# Module constant for the default/not-running case only. Live callers must go
# through multi_redirect_uri(), which follows the actually-bound port (A6).
MULTI_DESKTOP_REDIRECT_URI = f"http://localhost:3000{MULTI_CALLBACK_PATH}"


def multi_redirect_uri(cfg, client_type=None):
    """Redirect URI for the multi-account callback.

    Never derived from request.host_url: that breaks consent for anyone
    reaching Friday via a non-loopback Host header (a hosts-file alias like
    http://agent.friday/, a tunnel, a LAN IP) — Google's
    secure-response-handling policy rejects any plain-HTTP non-loopback
    redirect_uri outright, checked against the literal URI, not something
    DNS/propagation ever fixes. Pinned to loopback regardless of the request
    Host; an advanced settings override exists for a genuine HTTPS-terminated
    reverse-proxy setup (DEFAULT_SETTINGS.google_oauth).

    A6 / decision D10: the HOST stays loopback for the reasons above; only
    the PORT follows the server's actual bind. A literal ":3000" breaks
    consent whenever _resolve_bind_port falls back to 3001+.
    """
    override = (_load_settings().get('google_oauth') or {}).get('redirect_base_override')
    if override:
        return override.rstrip("/") + MULTI_CALLBACK_PATH
    try:
        import agent_friday.core as _core
        return _core.server_base_url().rstrip("/") + MULTI_CALLBACK_PATH
    except Exception:
        return MULTI_DESKTOP_REDIRECT_URI


def active_client_kind() -> str:
    """"byo" | "bundled" | "none" -- which client a connect would use.

    Separate from build_auth_flow so the route can tell the user what is about
    to happen BEFORE sending them to Google. A person who meets the
    unverified-app warning unprepared assumes phishing and abandons.
    """
    try:
        from agent_friday.services import google_oauth_client as goc
        return goc.active_client(discover=_google_client_config)[2]
    except Exception:
        return "none"


def build_auth_flow(state: str | None = None, include_send: bool = False,
                    include_modify: bool = False, include_contacts_write: bool = False,
                    include_calendar_write: bool = False, include_tasks_write: bool = False):
    """Construct an OAuth Flow for a new account connection. Returns
    (flow, redirect_uri, client_type) or raises with a clear message.

    `include_send` adds GMAIL_SEND. Off by default so the ordinary connect
    path never asks for it: a person reconnecting a broken account should not
    have "Send email on your behalf" appear in the consent screen they are
    clicking through at speed. BOTH legs of the OAuth round-trip must pass the
    same value — the callback rebuilds this flow from scratch, and a mismatch
    changes what the token is exchanged for. `include_contacts_write` adds
    CONTACTS_RW on the same terms, and `include_calendar_write` /
    `include_tasks_write` add CALENDAR_RW / TASKS_RW (read first: an ordinary
    connect asks only to read the calendar and Tasks).
    """
    # Bundled client first-resort, the user's own always winning -- see
    # services/google_oauth_client.active_client for why that order matters.
    from agent_friday.services.cloud_intent import outbound_held
    _held = outbound_held("connector", "google sign-in")       # A16a
    if _held:
        raise UserFacingRuntimeError(_held)
    from agent_friday.services import google_oauth_client as goc
    cfg, _src, _kind = goc.active_client(discover=_google_client_config)
    if not cfg:
        # NOT a file path. A message like "Place a Desktop OAuth client JSON
        # at ~/.friday/credentials.json" asks a person who only wants their
        # mail summarised to know what an OAuth client is and where ~/.friday
        # lives on Windows; that is a wall, not an instruction.
        raise UserFacingRuntimeError(
            "Friday has no Google sign-in configured yet. Open Settings -> "
            "Connections -> Google and choose \"Use my own Google sign-in\" "
            "to set one up -- Friday walks you through it."
        )
    from google_auth_oauthlib.flow import Flow
    client_type = _google_client_type(cfg) or "installed"
    redirect_uri = multi_redirect_uri(cfg, client_type)
    scopes = list(GOOGLE_MULTI_SCOPES)
    if include_send:
        scopes.append(GMAIL_SEND)
    if include_modify:
        scopes.append(GMAIL_MODIFY)
    if include_contacts_write:
        scopes.append(CONTACTS_RW)
    if include_calendar_write:
        scopes.append(CALENDAR_RW)
    if include_tasks_write:
        scopes.append(TASKS_RW)
    flow = Flow.from_client_config(
        cfg, scopes=scopes, redirect_uri=redirect_uri, state=state
    )
    return flow, redirect_uri, client_type
