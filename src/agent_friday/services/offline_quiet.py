"""Offline mode is quiet: background work that would reach the internet pauses, and says so.

While Friday is local-only (the owner chose it, or the network monitor found
the machine offline and `offline_auto_local` folded local-only in; both are
`cloud_intent.routing_mode() == "local_only"`), nothing Friday does on its
own reaches for the network: no feed fetch, no catalogue refresh, no name
lookup. What paused is listed for the page's offline badge
(`/api/system/network-status` -> `paused`), so a quiet news panel reads as
"paused because offline", not as broken (Transparency: fail visibly).

This holds BACKGROUND work only. Something the owner asks for (a web search,
opening a link, signing in) keeps its own rules; local-only is a promise about
where models run and what leaves on Friday's initiative, not a ban on the
owner's own actions.

Not held, on purpose: the network monitor's route probe (a UDP connect to a
documentation address, which sends no packet). It is how Friday notices it is
online again; holding it would make offline mode permanent.
"""
from __future__ import annotations

import threading
import time
from typing import Dict, List

_LOCK = threading.Lock()
_PAUSED: Dict[str, dict] = {}

#: The sentence a held caller logs or returns.
WHY = "Friday is in offline mode (local only), so this background fetch is paused"


def active() -> bool:
    """True while Friday is local-only. An unreadable mode counts as local-only
    (cloud_intent.routing_mode fails closed the same way)."""
    try:
        from agent_friday.services.cloud_intent import routing_mode
        return routing_mode() == "local_only"
    except Exception:
        return True


def held(service: str, what: str) -> bool:
    """Should `service` skip its network step now? Records the pause (or clears
    it) for the offline badge. Never raises."""
    try:
        on = active()
    except Exception:
        on = True
    with _LOCK:
        if on:
            row = _PAUSED.get(service)
            if row is None:
                _PAUSED[service] = {"service": service, "what": str(what)[:120], "since": time.time(),
                                    "skipped": 1}
            else:
                row["skipped"] = int(row.get("skipped") or 0) + 1
                row["what"] = str(what)[:120]
        else:
            _PAUSED.pop(service, None)
    return on


def paused() -> List[dict]:
    """What is paused right now, oldest first. Empty once Friday is online and
    each service has run again (or immediately when local-only has ended)."""
    if not active():
        with _LOCK:
            _PAUSED.clear()
        return []
    with _LOCK:
        return sorted((dict(r) for r in _PAUSED.values()), key=lambda r: r["since"])


def reset() -> None:
    """Forget every pause (tests)."""
    with _LOCK:
        _PAUSED.clear()
