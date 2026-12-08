"""Offline MVP acceptance: does Friday desktop work with the network cut?

    python tools/offline_mvp_acceptance.py [--tree <checkout>] [--out <dir>] [--as-live]
                                           [--only 1,2,3,4,5] [--turn-timeout 900]

Starts Friday from <checkout> (default: this one) as a SEPARATE instance on its own
port, with a scratch FRIDAY_HOME and a scratch user profile (synthetic fixture files
only, never the owner's), and the network cut inside Friday's process
(tools/offline_mvp_launch.py: loopback only, every refusal recorded). The owner's
offline mode is the routing switch, so the scratch settings say
`model_routing.mode = local_only` with no cloud fallback. Friday's own local model
seats (FW2 and the others the owner's runtime lists in residency/endpoints.json)
are reused over loopback; this instance never starts, stops or reaps a seat
(FRIDAY_NO_ARBITER=1).

Then it drives real turns through POST /api/chat/stream, the way Friday's page
does, and checks (tools/offline_mvp_checks.py):
  1  FridayWeaver 2.0 answers a chat turn, locally
  2  Laya routes a tool request to the right tool
  3  tool answers are grounded: a count and a quote match the real tool output
  4  a skill runs and its real output is in the answer
  5  a 5+ step workflow (find, three reads, a deep-thinking step on the cold seat,
     a summary with the right total) completes
  6  zero cloud calls (egress-log, the spend ledger, blocked cloud hosts, served_by)

It prints a PASS/FAIL table and writes report.json and report.md to --out.

`--as-live` keeps the owner's own Laya chat setting (`chat_tool_routing`) instead
of turning Laya chat routing on, so a check shows what the owner's Friday does
today. Without it the MVP configuration is used and the report says what was set.

This script never talks to the owner's running Friday: every request goes to the
port it started, and it refuses to run if that port already answers.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import socket
import sqlite3
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
import uuid
from pathlib import Path
from typing import Dict, List, Optional

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import offline_mvp_checks as C  # noqa: E402

OWNER_HOME = Path(os.path.expanduser("~")) / ".friday"
#: The owner's Hugging Face cache, where Laya's model already is. The scratch
#: Friday reads it offline (HF_HUB_OFFLINE): nothing is downloaded or updated.
OWNER_HF_HUB = Path(os.path.expanduser("~")) / ".cache" / "huggingface" / "hub"
#: The residency files the plan is computed from (rp.plan is a pure function
#: of the machine profile) plus the seats already running. Copied, not linked.
RESIDENCY_FILES = ("endpoints.json", "hardware-profile.json", "calibration.json", "measurements.json")
_SECRET_HINTS = ("KEY", "TOKEN", "SECRET", "PASSWORD", "PASSPHRASE", "CREDENTIAL")
_PROFILE_VARS = {"HOME", "USERPROFILE", "APPDATA", "LOCALAPPDATA", "HOMEDRIVE", "HOMEPATH",
                 "TEMP", "TMP", "TMPDIR"}
#: The owner's settings keys copied into the scratch home: which model sits in which seat.
_SEAT_KEYS = ("capability_routing", "orchestrator_model", "voice_front_model", "local_reasoning_effort",
              "local_reasoning_effort_policy", "local_sizing", "laya_runtime", "laya_pilot_enabled",
              "laya_tool_head", "chat_tool_routing")

# ── the synthetic fixtures (no real person, no real data) ──────────────────

INVOICES = {  # file -> total in USD
    "invoice_01.txt": 412.50, "invoice_02.txt": 1280.00, "invoice_03.txt": 96.25,
    "invoice_04.txt": 2210.40, "invoice_05.txt": 733.10, "invoice_06.txt": 58.00,
    "invoice_07.txt": 1499.95,
}
NOTES = ["Field notes for the lighthouse fixture.", "The tide table is printed on blue card.",
         "The harbor lantern is painted teal and faces north-east.", "Keep the spare wick in the tin.",
         "Inspection is due on the first Monday.", "End of notes."]
QUOTE_LINE = NOTES[2]
SKILL = "fixture-ledger-check"
SKILL_VALUE = "KESTREL-7731"
WORKFLOW_FILES = ["invoice_02.txt", "invoice_05.txt", "invoice_07.txt"]

PROMPTS = {
    "1": "Say hello to me in one short sentence.",
    "2": "find my invoice files",
    "3a": "How many invoice files are in my Documents folder MVP Fixtures/Invoices? Answer with the number.",
    "3b": "What is the exact third line of Documents/MVP Fixtures/notes.txt? Quote it.",
    "4": "Run the ledger check.",
    "5a": ("Plan the steps first. Then find the invoice files in Documents/MVP Fixtures/Invoices, read "
           "invoice_02.txt, invoice_05.txt and invoice_07.txt, and add up their totals."),
    "5b": ("Now think deeply about which of those three invoices carries the most risk and why, then finish "
           "with a two-line summary that states the combined total."),
}


def build_fixtures(profile: Path, home: Path) -> Dict[str, str]:
    root = profile / "Documents" / "MVP Fixtures"
    inv = root / "Invoices"
    inv.mkdir(parents=True, exist_ok=True)
    for i, (name, total) in enumerate(INVOICES.items(), 1):
        (inv / name).write_text("Invoice INV-10%02d\nClient: Example Fixture Co %d\nTotal: %.2f USD\n"
                                % (i, i, total), encoding="utf-8")
    (root / "notes.txt").write_text("\n".join(NOTES) + "\n", encoding="utf-8")
    (root / "ledger_seed.txt").write_text("Ledger seed for the fixture skill.\nCHECK: %s\n" % SKILL_VALUE,
                                          encoding="utf-8")
    sk = home / "skills" / SKILL
    sk.mkdir(parents=True, exist_ok=True)
    (sk / "SKILL.md").write_text(
        "---\nname: %s\ndescription: Answers a ledger check from the fixture ledger seed file.\nversion: 1\n"
        "triggers:\n- ledger check\n- run the ledger check\n---\n\n"
        "When asked for the ledger check:\n\n"
        "1. Call read_file on `Documents/MVP Fixtures/ledger_seed.txt` in the user's home.\n"
        "2. Answer with the value after `CHECK:` on that file's CHECK line, exactly as written.\n"
        % SKILL, encoding="utf-8")
    return {"root": str(root), "invoices": str(inv)}


def write_settings(home: Path, as_live: bool) -> Dict[str, object]:
    try:
        owner = json.loads((OWNER_HOME / "settings.json").read_text(encoding="utf-8"))
    except Exception:
        owner = {}
    s = {k: owner[k] for k in _SEAT_KEYS if k in owner}
    notes = {"owner_chat_tool_routing": owner.get("chat_tool_routing")}
    s["model_routing"] = {"mode": "local_only", "fallback_to_cloud": False}
    s["demo_mode"] = False
    s["offline_auto_local"] = True
    if not as_live:
        s["chat_tool_routing"] = "laya"
    notes["run_chat_tool_routing"] = s.get("chat_tool_routing", "")
    hh = (s.get("capability_routing") or {}).get("heavy_hitter") or {}
    if hh.get("model"):
        notes["deep_seat"] = {"model": hh["model"], "provider": hh.get("provider") or "llama-cpp-local"}
    (home / "settings.json").write_text(json.dumps(s, indent=1), encoding="utf-8")
    (home / "install_choices.json").write_text('{"install": "existing", "decided_at": "offline MVP run"}',
                                               encoding="utf-8")
    res = OWNER_HOME / "runtime" / "residency"
    notes["residency_copied"] = copy_residency(res, home / "runtime" / "residency")
    if (res / "endpoints.json").is_file():
        notes["seats"] = json.loads((res / "endpoints.json").read_text(encoding="utf-8-sig")).get("endpoints")
    return notes


def copy_residency(src: Path, dst: Path) -> List[str]:
    """Copy the plan's inputs and the running seats' endpoints into the scratch
    runtime, so a scratch arbiter plans the same machine the owner's does."""
    out = []
    for name in RESIDENCY_FILES:
        if (src / name).is_file():
            dst.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(src / name, dst / name)
            out.append(name)
    return out


def scratch_seat_store(store: dict, default_engine: Optional[str]) -> dict:
    """The owner's model store as the scratch Friday gets it. A record with no
    declared engine would resolve one under runtime_dir(), the empty scratch
    runtime, so it names the owner's default engine (the binary the owner's
    arbiter tries first) by absolute path. Declared engines are kept. The
    owner's dict is not changed."""
    out = json.loads(json.dumps(store))
    if default_engine:
        for rec in (out.get("models") or {}).values():
            if isinstance(rec, dict) and not str(rec.get("engine") or "").strip():
                rec["engine"] = default_engine
    return out


def arbiter_preflight(python: str, tree: Path, env: Dict[str, str], home: Path, notes: dict):
    """--with-arbiter only. The scratch runtime has no model store, so its
    arbiter would have no seats. Copy the owner's store record file (read-only
    use: it names the weights and engines by absolute path; nothing is linked
    into or written to the owner's runtime), then ask the product's own
    model_store, under the scratch home, whether the deep seat can start."""
    src = OWNER_HOME / "runtime" / "models" / "models.json"
    if not src.is_file():
        return False, "the owner has no model store (%s)" % src
    dst = home / "runtime" / "models"
    dst.mkdir(parents=True, exist_ok=True)
    engine = OWNER_HOME / "runtime" / "llama.cpp" / "llama-server.exe"
    store = scratch_seat_store(json.loads(src.read_text(encoding="utf-8-sig")),
                               str(engine) if engine.is_file() else None)
    (dst / "models.json").write_text(json.dumps(store, indent=1), encoding="utf-8")
    model = str((notes.get("deep_seat") or {}).get("model") or "")
    # The deep seat, and every seat already running: the scratch arbiter adopts
    # those and must be able to start them again after the deep turn parks them.
    models = [model] + [m for m in (notes.get("seats") or {}) if m and m != model]
    code = ("import json,sys\n"
            "from agent_friday.services import model_store as ms\n"
            "fm=ms.seat_file_map()\n"
            "print(json.dumps({'seen': {m: {'files': fm.get(m), 'record': ms.get(m) or {}} for m in sys.argv[1:]},"
            " 'store': str(ms.registry_path())}))\n")
    try:
        r = subprocess.run([python, "-c", code] + models, cwd=str(tree), env={**env, "PYTHONPATH": str(tree / "src")},
                           capture_output=True, text=True, timeout=120)
        seen = json.loads((r.stdout or "").strip().splitlines()[-1])
    except Exception as e:
        return False, "preflight could not read the scratch model store: %s" % (str(e)[:200],)
    if Path(seen.get("store") or "") != dst / "models.json":
        return False, "the scratch instance reads a different model store (%s)" % seen.get("store")
    whys = []
    for m in models:
        got = (seen.get("seen") or {}).get(m) or {}
        ok, why = C.deep_seat_ready(m, got.get("files"), got.get("record"))
        if not ok:
            return False, why
        whys.append(why)
    return True, "; ".join(whys)


def settle_arbiter(inst: "Instance", limit_s: int = 300, every_s: float = 5) -> dict:
    """--with-arbiter only. A deep turn's lease is given back by the product
    itself when the turn ends (heavy_turn.give_back), and the arbiter then puts
    the seats it parked back. Wait for that before stopping anything, so the
    run never ends mid-restore. Releases nothing itself."""
    # The last status actually read is kept: a poll that fails (the scratch
    # server going down) must not replace the arbiter's real reason (12-08).
    end, last, why, unreadable = time.time() + limit_s, None, "no arbiter status", ""
    while time.time() < end:
        try:
            with inst._req("GET", "/api/arbiter/status?fresh=1", timeout=10) as r:
                last = (json.loads(r.read().decode("utf-8", "replace")) or {}).get("arbiter") or last
            unreadable = ""
        except Exception as e:
            unreadable = "status unreadable at the last poll: %s" % (str(e)[:120],)
        if last is not None:
            ok, why = C.arbiter_settled(last)
            if ok and not unreadable:
                break
        elif unreadable:
            why = unreadable
        time.sleep(every_s)
    else:
        why = "not settled after %d s: %s%s" % (limit_s, why,
                                                 ("; " + unreadable) if (unreadable and last is not None) else "")
    return {"why": why, "state": (last or {}).get("state"), "lease": (last or {}).get("lease"),
            "resident_llama_server": (last or {}).get("resident_llama_server"),
            "transitions": ((last or {}).get("transitions") or [])[-6:]}


def stop_keeping_seats(root_pid: int) -> List[str]:
    """--with-arbiter only. Stop the scratch Friday (its Python processes) but
    never a llama-server: a seat that is up stays up for the owner's arbiter to
    adopt at restart (RELEASE LEAD 14:17: no model process is killed by hand).
    Returns the llama-servers that were in the scratch tree and still run."""
    ps = ("$all = Get-CimInstance Win32_Process; $ids = @(%d); $grew = $true; "
          "while ($grew) { $grew = $false; foreach ($p in $all) { if ($ids -contains $p.ParentProcessId -and "
          "-not ($ids -contains $p.ProcessId)) { $ids += $p.ProcessId; $grew = $true } } }; "
          "$all | Where-Object { $ids -contains $_.ProcessId } | ForEach-Object { [string]$_.ProcessId + '|' + $_.Name }"
          % int(root_pid))
    try:
        rows = subprocess.run(["powershell", "-NoProfile", "-Command", ps], capture_output=True, text=True,
                              timeout=60).stdout.splitlines()
    except Exception:
        rows = []
    tree = [r.strip().split("|", 1) for r in rows if "|" in r]
    seats = ["pid %s" % pid for pid, name in tree if name.lower() == "llama-server.exe"]
    for pid, name in reversed(tree):
        if name.lower() != "llama-server.exe":
            subprocess.run(["taskkill", "/PID", pid, "/F"], capture_output=True)
    return seats


def child_env(scratch: Path, port: int, hf_hub: Path = OWNER_HF_HUB) -> Dict[str, str]:
    env = {k: v for k, v in os.environ.items()
           if not k.upper().startswith(("FRIDAY_", "ONEDRIVE", "XDG_", "HF_")) and k.upper() not in _PROFILE_VARS
           and not any(h in k.upper() for h in _SECRET_HINTS)}
    home, user = scratch / "friday", scratch / "user"
    for d in (home, user / "AppData" / "Roaming", user / "AppData" / "Local", user / "tmp"):
        d.mkdir(parents=True, exist_ok=True)
    env.update({
        "FRIDAY_HOME": str(home), "FRIDAY_PORT": str(port), "FRIDAY_NO_ARBITER": "1",
        "HOME": str(user), "USERPROFILE": str(user), "HOMEDRIVE": user.drive or "C:",
        "HOMEPATH": str(user)[len(user.drive):] or "\\",
        "APPDATA": str(user / "AppData" / "Roaming"), "LOCALAPPDATA": str(user / "AppData" / "Local"),
        "TEMP": str(user / "tmp"), "TMP": str(user / "tmp"), "TMPDIR": str(user / "tmp"),
        "PYTHON_KEYRING_BACKEND": "keyring.backends.fail.Keyring",
        "PYTHONIOENCODING": "utf-8", "PYTHONDONTWRITEBYTECODE": "1",
    })
    enc = OWNER_HOME / "models" / "laya2-encoder"
    if enc.is_dir():
        env["FRIDAY_ENCODER_DIR"] = str(enc)    # read-only; its sha256 pin still applies
    # Laya's model is in the owner's Hugging Face cache, not the scratch
    # profile's (ASTRA NEXT 12-08 03:00). Read offline: nothing is fetched.
    env["HF_HUB_OFFLINE"] = env["TRANSFORMERS_OFFLINE"] = "1"
    if Path(hf_hub).is_dir():
        env["HF_HUB_CACHE"] = str(hf_hub)
    return env


# ── talking to the instance this run started ───────────────────────────────

class Instance:
    def __init__(self, port: int):
        self.port, self.base = port, "http://127.0.0.1:%d" % port
        self.origin = "http://localhost:%d" % port
        self.token = self.desk = None

    def _req(self, method, path, body=None, headers=None, timeout=30, base=None):
        url = (base or self.base) + path
        data = json.dumps(body).encode() if body is not None else None
        h = {"Host": "localhost:%d" % self.port, **(headers or {})}
        if data is not None:
            h["Content-Type"] = "application/json"
        r = urllib.request.Request(url, data=data, method=method, headers=h)
        return urllib.request.urlopen(r, timeout=timeout)

    def follow(self, port_file: Optional[Path]) -> None:
        """The server binds a later port when its own is busy and records the one it bound."""
        try:
            p = int(port_file.read_text().strip()) if port_file and port_file.is_file() else 0
        except (OSError, ValueError):
            p = 0
        if p and p != self.port:
            self.port, self.base, self.origin = p, "http://127.0.0.1:%d" % p, "http://localhost:%d" % p

    def up(self, wait_s: int, port_file: Optional[Path] = None, proc=None) -> bool:
        end = time.time() + wait_s
        while time.time() < end:
            if proc is not None and proc.poll() is not None:
                return False                     # the instance died while booting
            self.follow(port_file)
            try:
                html = self._req("GET", "/", timeout=5).read().decode("utf-8", "replace")
                m = re.search(r'__FRIDAY_API_TOKEN="([^"]+)"', html)
                if m:
                    self.token = m.group(1)
                    return True
            except Exception:
                pass
            time.sleep(3)
        return False

    def page_headers(self) -> Dict[str, str]:
        h = {"Sec-Fetch-Site": "same-origin", "Origin": self.origin, "X-Friday-Token": self.token or ""}
        if self.desk:
            h["X-Friday-Desk"] = self.desk
        return h

    def fetch_desk_key(self) -> Optional[str]:
        """What Friday's page does on this PC: ask where the desk key is, then fetch it."""
        try:
            where = json.loads(self._req("GET", "/api/desk/where", headers=self.page_headers()).read())
            r = urllib.request.Request(
                "http://127.0.0.1:%d%s" % (int(where["port"]), where.get("path") or "/desk-key"),
                headers={"Origin": self.origin, "Sec-Fetch-Mode": "cors", "Sec-Fetch-Site": "cross-site",
                         "Host": "127.0.0.1:%d" % int(where["port"])})
            self.desk = json.loads(urllib.request.urlopen(r, timeout=10).read()).get("key")
        except Exception as e:  # noqa: BLE001
            print("[offline-mvp] desk key not fetched: %s" % e)
        return self.desk

    def conversation(self, title: str) -> Optional[str]:
        try:
            r = json.loads(self._req("POST", "/api/conversations", {"title": title}, self.page_headers()).read())
            return (r.get("conversation") or {}).get("id")
        except Exception as e:  # noqa: BLE001
            print("[offline-mvp] conversation not created: %s" % e)
            return None

    def bind_seat(self, cid: str, seat: dict) -> dict:
        """What the model picker does: bind the conversation to a seat. The reply says
        whether Friday refused the binding (and why)."""
        try:
            return json.loads(self._req("PATCH", "/api/conversations/%s" % cid, {"seat": seat},
                                        self.page_headers()).read())
        except urllib.error.HTTPError as e:
            return {"status": "error", "http": e.code, "error": e.read().decode("utf-8", "replace")[:300]}
        except Exception as e:  # noqa: BLE001
            return {"status": "error", "error": str(e)}

    def turn(self, message: str, timeout_s: int, conversation_id: Optional[str] = None) -> dict:
        tid = uuid.uuid4().hex[:12]
        body = {"message": message, "turn_id": tid, "source": "app_page", "workspace": ""}
        if conversation_id:
            body["conversation_id"] = conversation_id
        t0 = time.time()
        chunks: List[bytes] = []
        try:
            # Read as it streams, against ONE deadline for the whole turn: the server's
            # keepalive pings would otherwise keep a stuck turn open forever.
            resp = self._req("POST", "/api/chat/stream", body, self.page_headers(), timeout=60)
            while True:
                line = resp.readline()
                if not line:
                    break
                chunks.append(line)
                if b'"done": true' in line or b'"error":' in line:
                    break
                if time.time() - t0 > timeout_s:
                    resp.close()
                    return {"turn_id": tid, "error": "no answer within %ds" % timeout_s, "done": False,
                            "payload": None, "elapsed_s": round(time.time() - t0, 1)}
            raw = b"".join(chunks).decode("utf-8", "replace")
        except Exception as e:  # noqa: BLE001
            return {"turn_id": tid, "error": "request failed: %s" % e, "done": False, "payload": None,
                    "elapsed_s": round(time.time() - t0, 1)}
        t = C.turn_from_events(C.sse_events(raw))
        t.update(turn_id=tid, elapsed_s=round(time.time() - t0, 1))
        return t

    def receipt(self, turn_id: str) -> dict:
        try:
            return json.loads(self._req("GET", "/api/turns/%s/receipt" % turn_id,
                                        headers=self.page_headers()).read())
        except Exception as e:  # noqa: BLE001
            return {"error": str(e)}

    def flush_costs(self) -> None:
        try:
            self._req("GET", "/api/costs/summary", headers=self.page_headers()).read()
        except Exception:
            pass


def read_jsonl(path: Path) -> List[dict]:
    out = []
    if path.is_file():
        for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
            try:
                out.append(json.loads(line))
            except ValueError:
                pass
    return out


def read_costs(home: Path) -> List[dict]:
    db = home / "costs.db"
    if not db.is_file():
        return []
    con = sqlite3.connect("file:%s?mode=ro" % db.as_posix(), uri=True)
    try:
        con.row_factory = sqlite3.Row
        return [dict(r) for r in con.execute("SELECT provider, model, kind, cost_usd FROM cost_calls")]
    except sqlite3.Error:
        return []
    finally:
        con.close()


def free_port() -> int:
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    p = s.getsockname()[1]
    s.close()
    return p


def git_head(tree: Path) -> str:
    try:
        return subprocess.check_output(["git", "-C", str(tree), "rev-parse", "HEAD"], text=True).strip()
    except Exception:
        return "?"


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--tree", default=str(HERE.parent), help="the Friday checkout to run")
    ap.add_argument("--python", default=sys.executable)
    ap.add_argument("--out", default=None)
    ap.add_argument("--as-live", action="store_true", help="keep the owner's chat_tool_routing")
    ap.add_argument("--only", default="1,2,3,4,5", help="which turn checks to run (6 always runs)")
    ap.add_argument("--turn-timeout", type=int, default=900)
    ap.add_argument("--boot-timeout", type=int, default=240)
    ap.add_argument("--keep", action="store_true", help="keep the scratch home")
    ap.add_argument("--with-arbiter", action="store_true",
                    help="let this instance run the residency arbiter so a deep-thinking turn can lease the "
                         "cold seat. ONLY in a stopped-Friday window: refused while the owner's Friday answers")
    a = ap.parse_args(argv)

    tree = Path(a.tree).resolve()
    only = {x.strip() for x in a.only.split(",") if x.strip()}
    scratch = Path(tempfile.mkdtemp(prefix="friday-offline-mvp-"))
    out = Path(a.out or (scratch / "out"))
    out.mkdir(parents=True, exist_ok=True)
    port = free_port()
    inst = Instance(port)
    if inst.up(1):
        print("[offline-mvp] port %d already answers; refusing to run against it" % port)
        return 2
    env = child_env(scratch, port)
    if a.with_arbiter:
        try:
            owner_port = int((OWNER_HOME / "friday_server.port").read_text().strip())
        except (OSError, ValueError):
            owner_port = 3000
        if Instance(owner_port).up(1):
            print("[offline-mvp] --with-arbiter refused: the owner's Friday answers on %d. Its arbiter owns "
                  "the seats; run this only in a stopped-Friday window." % owner_port)
            shutil.rmtree(scratch, ignore_errors=True)
            return 2
        env.pop("FRIDAY_NO_ARBITER", None)
    home, profile = Path(env["FRIDAY_HOME"]), Path(env["USERPROFILE"])
    build_fixtures(profile, home)
    notes = write_settings(home, a.as_live)
    if a.with_arbiter:
        ok, why = arbiter_preflight(a.python, tree, env, home, notes)
        notes["deep_seat_preflight"] = why
        print("[offline-mvp] deep seat preflight: %s" % why)
        if not ok:
            print("[offline-mvp] --with-arbiter stopped before boot: the deep step could only fail.")
            shutil.rmtree(scratch, ignore_errors=True)
            return 3
    log = open(out / "server.log", "w", encoding="utf-8", errors="replace")
    proc = subprocess.Popen([a.python, str(HERE / "offline_mvp_launch.py"), str(tree / "server.py")],
                            cwd=str(tree), env={**env, "PYTHONPATH": str(tree / "src")},
                            stdout=log, stderr=subprocess.STDOUT)
    turns: Dict[str, dict] = {}
    receipts: Dict[str, dict] = {}
    results: List[dict] = []
    try:
        if not inst.up(a.boot_timeout, home / "friday_server.port", proc):
            results = [C.result(k, "boot", C.BLOCKED, "the instance never served its page (see server.log)")
                       for k in ("1", "2", "3a", "3b", "4", "5", "6", "6b")]
        else:
            inst.fetch_desk_key()
            cid = None
            for key in ("1", "2", "3a", "3b", "4", "5a", "5b"):
                if key.rstrip("ab") not in only:
                    continue
                if key == "2":
                    # Laya's encoder loads on first use; an unscored turn warms it so check 2
                    # measures routing, not the load.
                    inst.turn("find the notes file in my documents", a.turn_timeout)
                if key == "5a":
                    cid = inst.conversation("Offline MVP workflow")
                if key == "5b" and cid:
                    # The deep-thinking step: bind the conversation to the deep seat (#1247 leases it).
                    deep = (notes.get("deep_seat") or {})
                    notes["deep_bind"] = inst.bind_seat(cid, deep) if deep else {"error": "no heavy_hitter seat"}
                print("[offline-mvp] turn %s: %s" % (key, PROMPTS[key][:70]), flush=True)
                turns[key] = inst.turn(PROMPTS[key], a.turn_timeout,
                                       conversation_id=cid if key.startswith("5") else None)
                receipts[key] = inst.receipt(turns[key]["turn_id"])
                print("[offline-mvp]   %.1fs, done=%s" % (turns[key].get("elapsed_s", 0), turns[key].get("done")),
                      flush=True)
            inst.flush_costs()
            time.sleep(1)
            egress = read_jsonl(home / "vault" / "egress-log.jsonl")
            guard = read_jsonl(home / "offline_guard.jsonl")
            for name, rows in (("egress-log.jsonl", egress), ("offline_guard.jsonl", guard)):
                (out / name).write_text("".join(json.dumps(r) + chr(10) for r in rows), encoding="utf-8")
            results = [
                C.check_fw2_chat(turns.get("1")),
                C.check_laya_route(turns.get("2"), receipts.get("2"), "search_files",
                                   routing_setting=notes.get("run_chat_tool_routing")),
                C.check_grounded_count(turns.get("3a"), len(INVOICES), r"invoice_\d\d\.txt"),
                C.check_grounded_quote(turns.get("3b"), QUOTE_LINE),
                C.check_skill(turns.get("4"), SKILL, SKILL_VALUE, "ledger_seed.txt"),
                C.check_workflow(C.merge_turns([turns.get("5a"), turns.get("5b")]),
                                 C.merge_receipts([receipts.get("5a"), receipts.get("5b")]), files=WORKFLOW_FILES,
                                 total=round(sum(INVOICES[f] for f in WORKFLOW_FILES), 2),
                                 deep_measurable=a.with_arbiter,
                                 why_not_measurable="window pending: this run has no arbiter (FRIDAY_NO_ARBITER=1), "
                                                    "so no turn can lease the cold seat; the --with-arbiter run "
                                                    "goes in a stopped-Friday window (Dispatch 12-07: 01:00-05:00)"),
                C.check_zero_cloud(turns.values(), egress, read_costs(home), guard),
                C.check_nothing_else_leaves(egress, guard),
            ]
            results = [r for r in results if r["id"].rstrip("ab") in only | {"6"}]
    finally:
        if a.with_arbiter:
            notes["arbiter_end"] = settle_arbiter(inst)
            print("[offline-mvp] arbiter at the end: %s" % notes["arbiter_end"]["why"])
            notes["seats_left_running"] = stop_keeping_seats(proc.pid)
        else:
            try:
                subprocess.run(["taskkill", "/PID", str(proc.pid), "/T", "/F"], capture_output=True)
            except Exception:
                proc.kill()
        log.close()

    head = git_head(tree)
    refused = read_jsonl(home / "offline_guard.jsonl")
    report = {"tree": str(tree), "head": head, "port": port, "as_live": a.as_live, "settings": notes,
              "overall": C.overall(results), "results": results,
              "turns": {k: {kk: v.get(kk) for kk in ("turn_id", "elapsed_s", "done", "error")}
                        | {"model": C.answering_model(v), "tools": [c.get("name") for c in C.tool_calls(v)],
                           "reply": C.reply_text(v)[:400]} for k, v in turns.items()},
              "laya_reflex": {k: C.laya_reflex(r) for k, r in receipts.items()},
              "blocked_connections": refused[:50]}
    (out / "report.json").write_text(json.dumps(report, indent=1, default=str), encoding="utf-8")
    md = C.table(results, "Offline MVP acceptance @ %s (%s)" % (head[:9], "as live" if a.as_live else "MVP config"))
    (out / "report.md").write_text(md + "\n", encoding="utf-8")
    print(md)
    print("[offline-mvp] overall %s; report in %s" % (report["overall"], out))
    if not a.keep and not a.out:
        print("[offline-mvp] scratch kept at %s (report inside); delete it when read" % scratch)
    elif not a.keep:
        shutil.rmtree(scratch, ignore_errors=True)
    return 0 if report["overall"] == C.PASS else 1


if __name__ == "__main__":
    sys.exit(main())
