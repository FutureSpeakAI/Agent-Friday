"""Offline mode is quiet: while Friday is local-only, no background work reaches
for the network, and the page is told what paused (services/offline_quiet).

Found by the offline MVP acceptance run on live b194 (12-07, PR #1250): with
the network cut, news feeds and the brutalist scrape made 121 lookups, the
model-list sweep looked up openrouter.ai, and the local-address check looked up
its own name through DNS, all while Friday was in local-only mode.

Each test cuts the network for the test process (every non-loopback connect or
name lookup is refused AND recorded) and then runs one background step the way
Friday runs it. The step must make no attempt at all. A route is picked in every
test (A16a's hold for an unpicked route is a different rule and would otherwise
hide the gap). Nothing here reaches the network: the cut refuses it.
"""
from __future__ import annotations

import socket
import time
import uuid
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]

_LOCAL = {"127.0.0.1", "::1", "localhost", "0.0.0.0", ""}


def _is_local(host) -> bool:
    if isinstance(host, (bytes, bytearray)):
        host = host.decode("ascii", "replace")
    h = str(host or "").strip("[]").lower()
    return h in _LOCAL or h.startswith("127.") or h.endswith(".localhost")


@pytest.fixture
def cut(monkeypatch, offline_calls):
    """The network cut for this test. Returns `tried()`: every attempt that would
    have left the machine, at either seam: a socket connect or name lookup the
    cut refused, or a call the suite's transport doubles recorded
    (requests.get/post, urllib urlopen; tests/api/conftest)."""
    tried = []
    real_connect, real_gai = socket.socket.connect, socket.getaddrinfo

    def connect(self, addr, *a, **k):
        if isinstance(addr, tuple) and not _is_local(addr[0]) and self.type != socket.SOCK_DGRAM:
            tried.append(("connect", addr[0]))
            raise OSError("network cut for this test")
        return real_connect(self, addr, *a, **k)

    def getaddrinfo(host, *a, **k):
        if not _is_local(host):
            tried.append(("lookup", host))
            raise socket.gaierror("network cut for this test")
        return real_gai(host, *a, **k)

    monkeypatch.setattr(socket.socket, "connect", connect)
    monkeypatch.setattr(socket, "getaddrinfo", getaddrinfo)
    monkeypatch.setattr(socket, "gethostbyname", lambda h: getaddrinfo(h)[0][4][0])

    def everything(include_loopback: bool = True):
        """include_loopback=False drops calls to this PC (a local model server is
        not the network). Kept by default because the suite points some cloud
        bases (Brave) at a loopback stub, which stands for the real host."""
        sent = [("requests", str(c)[:120]) for c in offline_calls["requests"]]
        sent += [("urlopen", str(c)[:120]) for c in offline_calls["urlopen"]]
        if not include_loopback:
            sent = [x for x in sent if "//127.0.0.1" not in x[1] and "//localhost" not in x[1]]
        return tried + sent
    return everything


@pytest.fixture
def offline(monkeypatch):
    """Friday as on a machine whose network monitor found it offline, with a route
    already picked: the real overlay makes the routing mode local-only."""
    import agent_friday.core as core
    from agent_friday.services import cloud_intent, offline_quiet
    monkeypatch.setattr(cloud_intent, "route_unpicked", lambda *a, **k: False)
    offline_quiet.reset()
    core._set_network_state("offline")
    assert cloud_intent.routing_mode() == "local_only"
    yield
    core._set_network_state("online")
    offline_quiet.reset()


def _paused_services():
    from agent_friday.services import offline_quiet
    return {r["service"] for r in offline_quiet.paused()}


# ── news ───────────────────────────────────────────────────────────────────

def test_a_news_feed_is_not_fetched_offline(offline, cut):
    from agent_friday.services import news_engine
    out = news_engine._parse_feed("https://feeds.example.org/fresh-%s.xml" % uuid.uuid4().hex)
    assert out == []
    assert cut() == [], cut()
    assert "news" in _paused_services()


def test_the_brutalist_scrape_is_not_fetched_offline(offline, cut):
    from agent_friday.services import news_engine
    assert news_engine._fetch_brutalist_links() == []
    assert cut() == [], cut()
    assert "news" in _paused_services()


def test_the_news_search_is_not_sent_offline(offline, cut, monkeypatch):
    from agent_friday.services import news_engine, web_search
    monkeypatch.setattr(web_search, "brave_key", lambda: "test-key-not-real")  # pragma: allowlist secret
    assert news_engine._brave_results("weather") == []
    assert cut() == [], cut()


# ── the model-list sweep ───────────────────────────────────────────────────

KEYLESS_CLOUD = {"name": "openrouter", "base_url": "https://openrouter.ai/api/v1",
                 "discovery": {"mode": "api", "endpoint": "/models", "parser": "openrouter"},
                 "features": {"keyless_discovery": True}, "auth": {"type": "env_var"}}


def test_a_cloud_model_list_is_not_fetched_offline_and_the_saved_list_stays(offline, cut, monkeypatch):
    from agent_friday.services import model_discovery as md
    saved = [{"id": "vendor/saved-model"}]
    monkeypatch.setattr(md, "read_cache", lambda name: {"models": saved, "fetched_at": 0})
    wrote = []
    monkeypatch.setattr(md, "write_cache", lambda *a, **k: wrote.append(a))
    out = md.refresh_models(KEYLESS_CLOUD)
    assert cut() == [], cut()
    assert out["ok"] is False and "offline" in out["error"].lower()
    assert wrote == []                              # the saved list is not overwritten
    assert "model list" in _paused_services()


def test_a_local_model_server_is_still_listed_offline(offline, cut, monkeypatch):
    """Local seats keep working: a server on this PC is not 'the network'."""
    from agent_friday.services import model_discovery as md
    # Local is earned, not assumed (provider_descriptors.classification_of): a
    # registered local server declares it and sits at a private address.
    local = dict(KEYLESS_CLOUD, name="lmstudio", base_url="http://127.0.0.1:1/v1",
                 classification="local")
    out = md.refresh_models(local)
    assert "offline" not in str(out.get("error") or "").lower()
    assert any("127.0.0.1:1" in x[1] for x in cut()), cut()   # the local server WAS asked
    assert cut(include_loopback=False) == [], cut()


# ── the local-address check ────────────────────────────────────────────────

def test_the_local_address_check_answers_from_the_hosts_file_offline(offline, cut, monkeypatch, tmp_path):
    from agent_friday.services import local_address as la
    hosts = tmp_path / "hosts"
    hosts.write_text("127.0.0.1 localhost\n", encoding="utf-8")
    monkeypatch.setattr(la, "_hosts_path", lambda: hosts)
    assert la.resolves_to_loopback("agent.friday") is False
    hosts.write_text("127.0.0.1 localhost\n127.0.0.1 agent.friday\n", encoding="utf-8")
    assert la.resolves_to_loopback("agent.friday") is True
    assert cut() == [], cut()
    assert "local address" in _paused_services()


def _status_offline(monkeypatch, tmp_path):
    """The Settings card's background check, as Friday runs it, on a PC whose
    hosts file lists the name (so the name 'resolves' without DNS)."""
    from agent_friday.services import local_address as la
    hosts = tmp_path / "hosts"
    hosts.write_text("127.0.0.1 localhost\n127.0.0.1 agent.friday\n", encoding="utf-8")
    monkeypatch.setattr(la, "_hosts_path", lambda: hosts)
    monkeypatch.setattr(la, "resolve_host", lambda s=None: ("agent.friday", "test", ""))
    monkeypatch.setattr(la, "_proxy_status", lambda heal=False: {})
    monkeypatch.setattr(la, "state_dir", lambda: tmp_path)
    return la


def test_the_local_address_status_does_not_probe_the_name_offline(offline, cut, monkeypatch, tmp_path):
    """Found by the 12-08 night run: compute_status probed https://agent.friday,
    which resolves the name (local_address.py:298), after #1253 answered
    resolves_to_loopback from the hosts file."""
    la = _status_offline(monkeypatch, tmp_path)
    with la._STATUS_LOCK:
        la._STATUS.update(value=None, ts=0.0)
    st = la.compute_status()
    assert cut() == [], cut()
    for kind in ("https", "http"):
        assert "offline" in str(st[kind].get("error") or "").lower(), st[kind]
        assert st[kind].get("checked") is False, st[kind]
    assert "local address" in _paused_services()


def test_the_local_address_status_keeps_what_it_last_knew_offline(offline, cut, monkeypatch, tmp_path):
    """Pausing is not forgetting: the card keeps the last real answer and says
    it was not re-checked, instead of flipping to 'not working'."""
    la = _status_offline(monkeypatch, tmp_path)
    before = {"https": {"origin": "https://agent.friday", "answers": True, "friday": True,
                        "instance": la.INSTANCE_ID, "trusted": True, "redirect": None, "error": ""},
              "http": {"origin": "http://agent.friday", "answers": True, "friday": True,
                       "instance": la.INSTANCE_ID, "trusted": None, "redirect": None, "error": ""}}
    with la._STATUS_LOCK:
        la._STATUS.update(value=before, ts=time.time())
    try:
        st = la.compute_status()
    finally:
        with la._STATUS_LOCK:
            la._STATUS.update(value=None, ts=0.0)
    assert cut() == [], cut()
    assert st["https"]["instance"] == la.INSTANCE_ID and st["https"]["trusted"] is True
    assert st["https"]["checked"] is False and st["secure"] is True


# ── online is unchanged────────────────────────────────────────────────────

def test_online_nothing_is_paused(monkeypatch):
    import agent_friday.core as core
    from agent_friday.services import cloud_intent, offline_quiet
    monkeypatch.setattr(cloud_intent, "routing_mode", lambda: "smart")
    offline_quiet.reset()
    core._set_network_state("online")
    assert offline_quiet.held("news", "feed") is False
    assert offline_quiet.paused() == []


def test_the_pause_list_clears_when_friday_is_back_online(offline, cut):
    """The badge must not outlive offline mode: back online, nothing is listed."""
    import agent_friday.core as core
    from agent_friday.services import news_engine, offline_quiet
    news_engine._parse_feed("https://feeds.example.org/fresh-%s.xml" % uuid.uuid4().hex)
    assert [r["service"] for r in offline_quiet.paused()] == ["news"]
    core._set_network_state("online")
    assert offline_quiet.paused() == []


# ── the page is told ───────────────────────────────────────────────────────

def test_network_status_lists_what_paused(offline, cut, client):
    from agent_friday.services import news_engine
    news_engine._parse_feed("https://feeds.example.org/fresh-%s.xml" % uuid.uuid4().hex)
    d = client.get("/api/system/network-status").get_json()
    assert [p["service"] for p in d.get("paused") or []] == ["news"], d.get("paused")
    assert d["paused"][0]["what"]


@pytest.mark.parametrize("page", ["index.html", "ui_parts/app.html"])
def test_the_offline_badge_names_what_paused(page):
    """Both the served page and its mirror show the paused list (AGENTS.md: a UI
    change edits both)."""
    text = (ROOT / page).read_text(encoding="utf-8")
    assert "data-friday-offline-paused" in text
    assert "paused:" in text.replace(" ", "")          # setNetState carries d.paused
