"""
Research objects — commission, plan, findings, report. All on disk.

Persistent from the first byte (deep-research.md §3.0). A commission that dies
with the process is not a promise Friday can make, and the work-queue precedent
already settled that argument. The directory on disk IS the state: a restart
resumes after the last completed step (`Commission.steps`: the plan, then one
entry per sub-question) rather than silently starting over, and
§6's progress endpoint reads the same structure the orb reads, so the UI can
never invent progress it does not have.

One deliberate shape choice: findings are append-only JSONL rather than a
rewritten JSON array. A crash mid-write then costs the last line, not the
ledger.
"""
from __future__ import annotations

import json
import logging
import math
import os
import shutil
import stat
import time
import uuid
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

# Status values a commission moves through. `delivered` and `failed` are the
# only terminal ones — RS9: no report and no failure account is `failed`, never
# `complete`.
PROPOSED = "proposed"
SCOPING = "scoping"
GRINDING = "grinding"
SYNTHESIZING = "synthesizing"
VERIFYING = "verifying"
DELIVERED = "delivered"
FAILED = "failed"
TERMINAL = frozenset({DELIVERED, FAILED})

# What two findings disagree about (NS-16.10-3). EMPIRICAL: what happened or what is measured; more evidence could
# settle it. VALUE: what matters or what should be done; evidence alone cannot settle it. UNCLEAR: not said which.
EMPIRICAL, VALUE, UNCLEAR = "empirical", "value", "unclear"
DISAGREEMENT_KINDS = (EMPIRICAL, VALUE, UNCLEAR)

_log = logging.getLogger(__name__)

# Confidence on a finding.
CONFIRMED = "confirmed"
SINGLE_SOURCE = "single_source"
CONTESTED = "contested"
UNCONFIRMED = "unconfirmed"


def research_root() -> Path:
    from agent_friday.core import FRIDAY_DIR
    return Path(FRIDAY_DIR) / "research"


def commission_dir(commission_id: str) -> Path:
    """The commission's folder. Raises ValueError unless the id is one plain
    name inside the research root; ids arrive in URLs and tool calls."""
    from agent_friday.paths import contained, safe_name
    return contained(research_root(), safe_name(commission_id, what="commission id"))


DEFAULT_BUDGET = {
    # Sized to match what Claude.ai's Research delivers
    # (docs/design/active/deep-research.md §3.3, decision Q6).
    "sub_questions": 10,
    "queries_per_sq": 5,
    "fetches_per_sq": 8,
    "fetches_total": 80,
    "followup_depth": 3,
    "escalations": 2,
    "wall_clock_soft_s": 2700,      # 45 minutes
}


@dataclass
class ProtectionPlan:
    """The judgment gate's verdict on this commission (§3.2 / RS2).

    Computed, never asserted. `scrub_tags` carries KINDS ONLY — the whole point
    is that a protection plan can be shown to the user without the plan itself
    becoming a place private values are written down.
    """
    cloud_allowed: bool = True
    question_sent: str | None = None
    scrub_tags: list[str] = field(default_factory=list)
    scrub_count: int = 0
    reason: str = ""

    def sentence(self) -> str:
        """The line shown in the proposal, up front
        (docs/design/active/deep-research.md, decision Q5)."""
        if not self.cloud_allowed:
            return ("Claude will never see this question — it cannot be asked "
                    f"without material that stays here. {self.reason} "
                    "A local model will frame it, which may give a weaker plan.")
        if self.scrub_count:
            kinds = ", ".join(sorted(set(self.scrub_tags))) or "identifying details"
            return (f"Claude will see a protected version of this question — "
                    f"{kinds} scrubbed ({self.scrub_count} span"
                    f"{'s' if self.scrub_count != 1 else ''}).")
        return "Claude will see this question as written; nothing needed scrubbing."


@dataclass
class SubQuestion:
    id: str
    text: str
    perspective: str = ""
    done_when: str = ""


_SUBQ_FIELDS = {"id", "text", "perspective", "done_when"}


@dataclass
class ResearchPlan:
    commission_id: str
    perspectives: list[dict] = field(default_factory=list)
    sub_questions: list[SubQuestion] = field(default_factory=list)
    working_title: str = ""
    internal_first: list[str] = field(default_factory=list)
    scoped_by: str = ""

    def to_dict(self) -> dict:
        d = asdict(self)
        d["sub_questions"] = [asdict(s) if not isinstance(s, dict) else s
                              for s in self.sub_questions]
        return d


@dataclass
class Finding:
    """A claim is born with its receipt or it is born unconfirmed (RS4).

    There is no later stage that "adds citations" — that stage is exactly where
    fabricated sourcing gets introduced, so it does not exist.
    """
    id: str
    sub_question_id: str
    claim: str
    quote: str
    source_id: str = ""
    span_id: str = ""
    url: str = ""
    confidence: str = SINGLE_SOURCE
    contradicts: list[str] = field(default_factory=list)
    struck_reason: str = ""          # set by verification when a receipt fails
    # other finding id -> what the disagreement with it is about (EMPIRICAL, VALUE, UNCLEAR); harness.link_disagreements
    disagreement_kinds: dict[str, str] = field(default_factory=dict)


class Commission:
    """A research commission and its directory on disk."""

    def __init__(self, question: str, *, context: str | None = None,
                 disposition: str = "now_local", budget: dict | None = None,
                 commission_id: str | None = None):
        self.id = commission_id or uuid.uuid4().hex[:12]
        self.created_at = time.time()
        self.question = question
        self.context = context
        self.disposition = disposition
        self.budget = {**DEFAULT_BUDGET, **(budget or {})}
        self.status = PROPOSED
        self.protection = ProtectionPlan()
        self.plan: ResearchPlan | None = None
        self.report_path: str | None = None
        self.styled_path: str | None = None
        self.colophon: dict = {}
        self.failure: str | None = None
        # [{a, b, kind, why}]: the findings that disagree and about what (harness.link_disagreements, NS-16.10-3)
        self.disagreements: list[dict] = []
        # When it reached a terminal status (delivered or failed): what retention counts from.
        self.ended_at: float | None = None
        # Where this commission reports, and the background task that runs it
        # (set when the deep_research tool started it). Persisted, so a run
        # adopted after a restart still reports to the conversation that
        # asked and still updates the task the person can see.
        self.conversation_id: str | None = None
        self.task_id: str | None = None
        # Completed steps, keyed "scope" and "sq:<id>". A step is recorded
        # only once its work is on disk; a resumed run skips every step here
        # and redoes, from a clean slate, the one it was in the middle of.
        self.steps: dict = {}
        # Live counters the progress endpoint reads (§6).
        self.progress: dict = {"stage": PROPOSED, "sub_question": 0,
                               "sub_questions_total": 0, "fetches": 0,
                               "findings": 0, "note": ""}
        self.dir.mkdir(parents=True, exist_ok=True)

    # ── paths ──
    @property
    def dir(self) -> Path:
        return commission_dir(self.id)

    @property
    def findings_path(self) -> Path:
        return self.dir / "findings.jsonl"

    @property
    def log_path(self) -> Path:
        return self.dir / "log.jsonl"

    @property
    def meta_path(self) -> Path:
        return self.dir / "commission.json"

    # ── persistence ──
    def save(self) -> None:
        data = {
            "id": self.id, "created_at": self.created_at,
            "question": self.question, "context": self.context,
            "disposition": self.disposition, "budget": self.budget,
            "status": self.status,
            "protection": asdict(self.protection),
            "plan": self.plan.to_dict() if self.plan else None,
            "report_path": self.report_path, "styled_path": self.styled_path,
            "colophon": self.colophon, "failure": self.failure,
            "disagreements": self.disagreements,
            "ended_at": self.ended_at,
            "progress": self.progress,
            "conversation_id": self.conversation_id, "task_id": self.task_id,
            "steps": self.steps,
        }
        tmp = self.meta_path.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(data, indent=2), encoding="utf-8")
        tmp.replace(self.meta_path)      # atomic: never a half-written state

    @classmethod
    def load(cls, commission_id: str) -> "Commission | None":
        try:
            p = commission_dir(commission_id) / "commission.json"
            d = json.loads(p.read_text(encoding="utf-8"))
        except Exception:
            return None
        c = cls(d["question"], context=d.get("context"),
                disposition=d.get("disposition", "now_local"),
                budget=d.get("budget"), commission_id=d["id"])
        c.created_at = d.get("created_at", c.created_at)
        c.status = d.get("status", PROPOSED)
        c.protection = ProtectionPlan(**(d.get("protection") or {}))
        c.report_path = d.get("report_path")
        c.styled_path = d.get("styled_path")
        c.colophon = d.get("colophon") or {}
        c.failure = d.get("failure")
        c.disagreements = list(d.get("disagreements") or [])
        c.ended_at = d.get("ended_at")
        c.progress = d.get("progress") or c.progress
        c.conversation_id = d.get("conversation_id")
        c.task_id = d.get("task_id")
        c.steps = d.get("steps") or {}
        pd = d.get("plan")
        if pd:
            c.plan = ResearchPlan(
                commission_id=pd.get("commission_id", c.id),
                perspectives=pd.get("perspectives") or [],
                # Tolerate fields an older build wrote and this one dropped.
                # A commission record is the user's work; refusing to load
                # one because of an extra key (e.g. a retired `cloud_allowed`)
                # means the run is unrecoverable and cannot even be reported,
                # including a commission frozen mid-grind.
                sub_questions=[SubQuestion(**{k: v for k, v in s.items()
                                             if k in _SUBQ_FIELDS})
                               for s in pd.get("sub_questions") or []],
                working_title=pd.get("working_title", ""),
                internal_first=pd.get("internal_first") or [],
                scoped_by=pd.get("scoped_by", ""))
        return c

    # ── progress, written AT execution time ──
    def log(self, message: str, **fields) -> None:
        """Emit a progress line as the work happens, not after it.

        The `dcf8caf` lesson: a log written at the end is a transcript, not
        progress. This is what makes a long commission legible while it runs.
        """
        entry = {"ts": time.time(), "msg": message, **fields}
        try:
            with open(self.log_path, "a", encoding="utf-8") as f:
                f.write(json.dumps(entry) + "\n")
        except Exception:
            pass

    def set_stage(self, stage: str, **progress) -> None:
        self.status = stage
        if stage in TERMINAL and self.ended_at is None:
            self.ended_at = time.time()
        self.progress["stage"] = stage
        self.progress.update(progress)
        self.save()
        self.log(f"stage: {stage}", **progress)

    def read_log(self, limit: int = 500) -> list[dict]:
        try:
            lines = self.log_path.read_text(encoding="utf-8").splitlines()
        except Exception:
            return []
        out = []
        for ln in lines[-limit:]:
            try:
                out.append(json.loads(ln))
            except Exception:
                continue
        return out

    # ── steps: what a resumed run does not redo ──
    def step_done(self, key: str) -> bool:
        return key in self.steps

    def mark_step(self, key: str, **detail) -> None:
        """Record a step as complete. Saved atomically with the rest of the
        commission, so a crash either keeps the mark or loses it whole."""
        self.steps[key] = {"ts": time.time(), **detail}
        self.save()
        self.log(f"step complete: {key}", step=key)

    def drop_findings(self, sub_question_id: str) -> int:
        """Remove the findings of a sub-question that did not finish.

        A step interrupted part-way left some of its findings behind. The
        resumed run redoes that step, so those partial findings would
        otherwise be counted twice. Returns how many were dropped.
        """
        keep, dropped = [], 0
        for f in self.findings():
            if f.sub_question_id == sub_question_id:
                dropped += 1
            else:
                keep.append(f)
        if not dropped:
            return 0
        tmp = self.findings_path.with_suffix(".jsonl.tmp")
        tmp.write_text("".join(json.dumps(asdict(f)) + "\n" for f in keep),
                       encoding="utf-8")
        tmp.replace(self.findings_path)
        self.progress["findings"] = len(keep)
        return dropped

    def rewrite_findings(self, findings: list[Finding]) -> None:
        """Write the findings back whole (atomic), for a pass that links them; the claims and quotes never change."""
        tmp = self.findings_path.with_suffix(".jsonl.tmp")
        tmp.write_text("".join(json.dumps(asdict(f)) + "\n" for f in findings), encoding="utf-8")
        tmp.replace(self.findings_path)

    # ── findings: append-only ──
    def add_finding(self, f: Finding) -> None:
        try:
            with open(self.findings_path, "a", encoding="utf-8") as fh:
                fh.write(json.dumps(asdict(f)) + "\n")
        except Exception:
            pass
        self.progress["findings"] = self.progress.get("findings", 0) + 1

    def findings(self) -> list[Finding]:
        try:
            lines = self.findings_path.read_text(encoding="utf-8").splitlines()
        except Exception:
            return []
        out = []
        for ln in lines:
            try:
                out.append(Finding(**json.loads(ln)))
            except Exception:
                continue
        return out

    # ── status, for the endpoint and the orb ──
    def status_dict(self) -> dict[str, Any]:
        return {
            "id": self.id, "question": self.question, "status": self.status,
            "progress": self.progress,
            "protection": {**asdict(self.protection), "sentence":
                           self.protection.sentence()},
            "sub_questions": [asdict(s) for s in (self.plan.sub_questions
                                                  if self.plan else [])],
            "findings": self.progress.get("findings", 0),
            "report_path": self.report_path, "styled_path": self.styled_path,
            "colophon": self.colophon, "failure": self.failure,
            "task_id": self.task_id,
            "steps_done": sorted(self.steps),
            "elapsed_s": round(time.time() - self.created_at, 1),
        }


def list_commissions(limit: int = 50) -> list[dict]:
    root = research_root()
    out = []
    try:
        dirs = [d for d in root.iterdir() if d.is_dir() and d.name != "sources"]
    except Exception:
        return []
    for d in sorted(dirs, key=lambda p: p.stat().st_mtime, reverse=True)[:limit]:
        c = Commission.load(d.name)
        if c:
            out.append({"id": c.id, "question": c.question, "status": c.status,
                        "created_at": c.created_at,
                        "report_path": c.report_path})
    return out


# ── retention (NS-16.4-10) ────────────────────────────────────────────────────
#
# How long research is kept is the owner's setting, never an invented threshold, as for the task records
# (services/task_journal.apply_retention): `research.retention_days` of 0 (the default) keeps everything; a positive
# number removes commissions that ended (delivered or failed) more than that many days ago, counted from when they
# ended. A commission still running is never removed.
#
# In scope: a commission's own folder under <home>/research/<id>/ (commission.json, findings.jsonl, log.jsonl and
# the sealed source snapshots), and the page cache under <home>/research/sources/ (services/web_fetch: the plain text
# of each page Friday read), whose pages fetched before the period are removed too, so nothing under research/ outlives
# the period the privacy map shows. A page fetched since the oldest still-running commission started is kept, because
# that commission may still verify a finding against it. Not in scope: the report a delivered commission landed in the wiki
# (Research/<title>.md, services/research/deliver.land) and whatever the knowledge graph learned from that page.
# Those are the owner's wiki pages, kept and deleted through the wiki like any other page; the privacy map says so.
# Nothing else is touched: other files and folders, and any link or junction, are left alone. Retention is applied
# when Friday starts and when the owner changes the period, as the task records' is.
# tests/unit/test_research_retention.py holds each rule. The link rule is held three times (_is_link here,
# commission_dir's realpath containment, and shutil.rmtree's own refusal of a link), and
# test_a_link_in_the_research_folder_is_never_followed checks the outcome end to end.

RETENTION_MAX_DAYS = 36500


def retention_days(settings: dict | None = None) -> int:
    """The owner's research retention in whole days; 0 (keep everything) for none or for anything unreadable."""
    if settings is None:
        from agent_friday.core import _load_settings
        settings = _load_settings() or {}
    block = settings.get("research") if isinstance(settings, dict) else None
    raw = block.get("retention_days") if isinstance(block, dict) else None
    if isinstance(raw, bool) or not isinstance(raw, (int, float)) or not math.isfinite(raw):
        return 0
    days = int(raw)
    return days if 0 < days <= RETENTION_MAX_DAYS and days == raw else 0


def _is_link(p: Path) -> bool:
    try:
        st = os.lstat(p)
    except OSError:
        return True
    reparse = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400)
    return stat.S_ISLNK(st.st_mode) or bool(getattr(st, "st_file_attributes", 0) & reparse)


def _ended(c: "Commission") -> float | None:
    if c.status not in TERMINAL:
        return None
    if isinstance(c.ended_at, (int, float)) and not isinstance(c.ended_at, bool):
        return float(c.ended_at)
    try:
        return c.meta_path.stat().st_mtime        # a commission from before ended_at: its last save
    except OSError:
        return None


def due_for_removal(days: int, now: float | None = None) -> list["Commission"]:
    """The commissions a retention of `days` would remove now: ended before the cutoff, never running."""
    if days <= 0:
        return []
    cutoff = (now if now is not None else time.time()) - days * 86400
    root = research_root()
    out = []
    try:
        entries = sorted(root.iterdir())
    except OSError:
        return []
    for d in entries:
        if d.name == "sources" or _is_link(d) or not d.is_dir():
            continue
        try:
            commission_dir(d.name)
        except ValueError:
            continue
        c = Commission.load(d.name) if (d / "commission.json").is_file() else None
        if c is None or c.id != d.name:
            continue
        ended = _ended(c)
        if ended is not None and ended < cutoff:
            out.append(c)
    return out


def _running_since() -> float | None:
    """When the oldest commission still running started, or None when none is running."""
    starts = []
    try:
        entries = list(research_root().iterdir())
    except OSError:
        return None
    for d in entries:
        if d.name == "sources" or _is_link(d) or not (d / "commission.json").is_file():
            continue
        c = Commission.load(d.name)
        if c is not None and c.status not in TERMINAL:
            starts.append(float(c.created_at))
    return min(starts) if starts else None


def prune_page_cache(days: int, now: float | None = None) -> int:
    """Remove cached pages (services/web_fetch, research/sources) fetched more than `days` ago, never one fetched
    since the oldest running commission started. 0 keeps every page. Returns how many pages were removed."""
    if days <= 0:
        return 0
    from agent_friday.services import web_fetch
    root = web_fetch._store_root()
    if _is_link(root) or not root.is_dir():
        return 0
    cutoff = (now if now is not None else time.time()) - days * 86400
    running = _running_since()
    if running is not None:
        cutoff = min(cutoff, running)
    removed = 0
    for meta in root.glob("*.json"):
        text = meta.with_suffix(".txt")
        if _is_link(meta) or (text.exists() and _is_link(text)):
            continue
        try:
            fetched = float(json.loads(meta.read_text(encoding="utf-8")).get("fetched_at"))
        except (OSError, ValueError, TypeError, AttributeError):
            try:
                fetched = meta.stat().st_mtime
            except OSError:
                continue
        if not math.isfinite(fetched) or fetched >= cutoff:
            continue
        try:
            text.unlink(missing_ok=True)
            meta.unlink()
            removed += 1
        except OSError as e:
            _log.warning("research retention: could not remove a cached page: %s", type(e).__name__)
    return removed


def apply_retention(now: float | None = None) -> list[str]:
    """Remove commissions that ended more than research.retention_days ago, and cached pages fetched before it.
    0 (the default) keeps everything. Returns the commission ids removed. Never raises: what cannot be removed is
    logged and kept."""
    gone = []
    days = retention_days()
    try:
        pages = prune_page_cache(days, now)
    except Exception as e:  # noqa: BLE001 - retention never breaks a start; logged, the cache stays
        _log.warning("research retention: page cache not pruned: %s", type(e).__name__)
        pages = 0
    if pages:
        _log.info("research retention removed %d cached page(s)", pages)
    for c in due_for_removal(days, now):
        try:
            shutil.rmtree(c.dir)
            gone.append(c.id)
        except OSError as e:
            _log.warning("research retention: could not remove a commission: %s", type(e).__name__)
    if gone:
        _log.info("research retention removed %d finished commission(s)", len(gone))
    return gone
