"""A refresh token Google has refused is not sent to Google again on every use.

Measured on the live server overnight (11-30): two accounts whose refresh tokens Google refuses
(RefreshError, invalid_grant) were refreshed about 650 times an hour, all night, by the callers that
poll Google state. Each try was a round trip to Google, a failed "refresh" audit line (the audit file
reached 173 MB) and a rewrite of the account index, and the account was already marked needs_reauth.

Held here: once Google refuses an account's refresh token, credentials_for returns None for that same
token without calling Google, auditing or re-marking; a new token (a reconnect writes one) is tried
again; a transient failure (Google unreachable) is still retried on the next use; a success forgets
the refusal. Synthetic credentials only.
"""
from __future__ import annotations

import pytest

from agent_friday.services import google_accounts as G


class RefreshError(Exception):
    """Named like google.auth.exceptions.RefreshError."""


class TransportError(Exception):
    """Named like google.auth.exceptions.TransportError."""


class _Creds:
    def __init__(self, token="rt-1", exc=None):
        self.refresh_token = token
        self.exc = exc
        self.expired, self.valid = True, False
        self.refreshes = 0

    def refresh(self, _request):
        self.refreshes += 1
        if self.exc is not None:
            raise self.exc
        self.expired, self.valid = False, True


@pytest.fixture
def world(monkeypatch):
    box = {"creds": None, "marks": [], "audits": []}
    monkeypatch.setattr(G, "_migrate_legacy_if_needed", lambda: None)
    monkeypatch.setattr(G, "_mark_status", lambda aid, status, touch_sync=False: box["marks"].append(status))
    monkeypatch.setattr(G.cs, "audit_event", lambda *a, **k: box["audits"].append((a, k)))
    monkeypatch.setattr(G, "_persist_token", lambda aid, creds: "saved")
    monkeypatch.setattr(G, "_raw_credentials", lambda aid: box["creds"])
    G._LAST_PROBLEM.clear()
    G._REFUSED.clear()
    yield box
    G._REFUSED.clear()


def test_a_refused_token_is_sent_to_google_once(world):
    world["creds"] = _Creds(exc=RefreshError("invalid_grant"))
    assert G.credentials_for("a1") is None
    for _ in range(5):
        assert G.credentials_for("a1") is None
    assert world["creds"].refreshes == 1, "a token Google refused was sent again"
    assert len(world["audits"]) == 1 and world["marks"] == ["needs_reauth"]
    assert G.last_problem("a1") == "needs_reauth"


def test_a_new_token_after_a_reconnect_is_tried(world):
    world["creds"] = _Creds(token="rt-1", exc=RefreshError("invalid_grant"))
    G.credentials_for("a1")
    world["creds"] = _Creds(token="rt-2")
    assert G.credentials_for("a1") is world["creds"]
    assert world["creds"].refreshes == 1


def test_a_transient_failure_is_still_retried(world):
    world["creds"] = _Creds(exc=TransportError("no route to host"))
    G.credentials_for("a1")
    G.credentials_for("a1")
    assert world["creds"].refreshes == 2, "an unreachable Google was taken as a refusal"
    assert G.last_problem("a1") == "unreachable"


def test_a_refusal_is_per_account(world):
    world["creds"] = _Creds(exc=RefreshError("invalid_grant"))
    G.credentials_for("a1")
    G.credentials_for("a2")
    assert world["creds"].refreshes == 2


def test_a_success_forgets_the_refusal(world):
    world["creds"] = _Creds(exc=RefreshError("invalid_grant"))
    G.credentials_for("a1")
    G._REFUSED["a1"] = "something else"          # as if the stored token had changed
    world["creds"] = _Creds()
    assert G.credentials_for("a1") is world["creds"]
    assert "a1" not in G._REFUSED


def test_the_refusal_keeps_no_token(world):
    world["creds"] = _Creds(token="rt-9f3c-fake", exc=RefreshError("invalid_grant"))
    G.credentials_for("a1")
    assert "rt-9f3c-fake" not in repr(G._REFUSED)
