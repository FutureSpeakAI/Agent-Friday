"""Start Friday with the network cut: loopback only, every refusal recorded.

    python tools/offline_mvp_launch.py <path to server.py>

Run by tools/offline_mvp_acceptance.py with a scratch FRIDAY_HOME. Before
server.py is imported, the guard below replaces socket connect, connect_ex,
sendto and the name lookups for the whole process, the way safe mode's
`install_network_guard` does (services/safe_mode.py), but without turning
safe mode on: safe mode also drops user skills and model seats, which the
acceptance run must exercise. Every refused destination is appended to
$FRIDAY_HOME/offline_guard.jsonl with the module that asked, so the run can
say which code tried to leave the machine.

This is in-process enforcement scoped to Friday's own process, not a firewall
rule: nothing on the machine outside this process changes.
"""
from __future__ import annotations

import ipaddress
import json
import os
import runpy
import socket
import sys
import threading
import time
import traceback

_LOG = os.path.join(os.environ.get("FRIDAY_HOME") or ".", "offline_guard.jsonl")
_lock = threading.Lock()
_LOCAL_NAMES = {"localhost", "localhost.localdomain", "ip6-localhost", ""}
_SKIP = ("socket.py", "ssl.py", "connection.py", "connectionpool.py", "urllib3", "http/client.py",
         "http\\client.py", "httpx", "httpcore", "requests", "urllib", "aiohttp", "anyio", "asyncio",
         "offline_mvp_launch.py", "selectors.py", "concurrent")


def is_local(host) -> bool:
    if isinstance(host, (bytes, bytearray)):
        host = host.decode("ascii", "replace")
    if host is None:
        return True
    h = str(host).strip().strip("[]").lower()
    if h in _LOCAL_NAMES or h.endswith(".localhost"):
        return True
    try:
        ip = ipaddress.ip_address(h.split("%", 1)[0])
    except ValueError:
        return False
    if ip.version == 6 and ip.ipv4_mapped:
        ip = ip.ipv4_mapped
    return ip.is_loopback or ip.is_unspecified


def _caller() -> str:
    for fr in reversed(traceback.extract_stack()[:-3]):
        if not any(s in fr.filename for s in _SKIP):
            return "%s:%d" % (fr.filename.replace("\\", "/").split("/src/")[-1], fr.lineno)
    return "?"


def _record(kind: str, host, port=None) -> None:
    row = {"ts": round(time.time(), 3), "kind": kind, "host": str(host), "port": port, "caller": _caller()}
    with _lock:
        with open(_LOG, "a", encoding="utf-8") as f:
            f.write(json.dumps(row) + "\n")


def install() -> None:
    real_connect, real_connect_ex = socket.socket.connect, socket.socket.connect_ex
    real_sendto = socket.socket.sendto
    real_gai, real_ghbn, real_ghbn_ex = socket.getaddrinfo, socket.gethostbyname, socket.gethostbyname_ex
    inet = (socket.AF_INET, getattr(socket, "AF_INET6", -1))

    def _check(sock, addr, kind="connect"):
        if getattr(sock, "family", None) not in inet or not isinstance(addr, tuple) or not addr:
            return
        if not is_local(addr[0]):
            _record(kind, addr[0], addr[1] if len(addr) > 1 else None)
            raise ConnectionRefusedError("offline acceptance run: no connection leaves this machine (%s)" % (addr[0],))

    def _connect_kind(sock):
        # connect() on a UDP socket only asks the OS for a route (the network
        # monitor's probe); no packet leaves. Still refused, as on a cut
        # network, but logged apart so (6b) does not count it. sendto() sends.
        return "route_probe" if getattr(sock, "type", None) == socket.SOCK_DGRAM else "connect"

    def connect(self, addr, *a, **k):
        _check(self, addr, _connect_kind(self))
        return real_connect(self, addr, *a, **k)

    def connect_ex(self, addr, *a, **k):
        _check(self, addr, _connect_kind(self))
        return real_connect_ex(self, addr, *a, **k)

    def sendto(self, data, *rest):
        if rest:
            _check(self, rest[-1])
        return real_sendto(self, data, *rest)

    def _lookup(real, kind):
        def f(host, *a, **k):
            if not is_local(host):
                _record(kind, host)
                raise socket.gaierror("offline acceptance run: no name lookup for %s" % (host,))
            return real(host, *a, **k)
        return f

    socket.socket.connect, socket.socket.connect_ex, socket.socket.sendto = connect, connect_ex, sendto
    socket.getaddrinfo = _lookup(real_gai, "lookup")
    socket.gethostbyname = _lookup(real_ghbn, "lookup")
    socket.gethostbyname_ex = _lookup(real_ghbn_ex, "lookup")
    for k in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "http_proxy", "https_proxy", "all_proxy"):
        os.environ.pop(k, None)
    os.environ["NO_PROXY"] = os.environ["no_proxy"] = "*"
    import urllib.request as _ur
    _ur.getproxies = lambda: {}


if __name__ == "__main__":
    if not os.environ.get("FRIDAY_HOME"):
        sys.exit("FRIDAY_HOME must name the scratch home")
    install()
    server = os.path.abspath(sys.argv[1])
    sys.argv = [server]
    sys.path.insert(0, os.path.dirname(server))
    runpy.run_path(server, run_name="__main__")
