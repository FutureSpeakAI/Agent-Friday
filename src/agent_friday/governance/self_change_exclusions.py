"""The files a self-change may never touch, and the one check that says so (item 29, P1).

Spec: ftv/program/specs/SELF_MODIFICATION_PIPELINE_STORM_2026-11-22.md, sections 3 and 4. Friday may later propose
changes to her own code; Stephen approves each one. Some paths are out of reach whatever is approved: the approval tray
and ledger, the action gate and the rest of governance, the egress gate, the keystore and secrets, the global Stop, the
ledger writers, this list and its checker, the boot-critical files, and the supply chain (packaging, CI, dependencies,
the check scripts, and the tests that guard all of these).

Rules (spec s3):
  * The list is data in this source file. It is not a setting, not a file under the data root, and nothing at run time
    may change it. Editing it is outside the pipeline: a human PR through the normal path. This file is itself on the
    list (``governance/**``), and a test pins the list so a shrink is a visible diff in review.
  * One function, ``check``, answers every place the rule is asked (proposal intake, the post-edit diff, merge time and
    the write gate; spec s4). Later phases call it; they do not keep a list of their own.
  * Deny by default: a path that cannot be resolved inside the repository is refused, and so is a directory (a change
    names the files it touches) and an empty proposal. A new file that does not exist yet is matched by its name. Any refused path refuses the whole
    proposal; nothing is partly accepted.

Shadowing: a name that Python would import ahead of a guarded module is refused like the module itself (a package
folder of the same name beside it), and so is any compiled module, cached bytecode, .pth file, sitecustomize or
usercustomize. Where Python imports from (the repository root, src/ and scripts/), no new top-level module or package
may be added at all, whatever its suffix, because it could shadow a standard-library or third-party module a guarded
file imports. The names that stay editable are pinned in IMPORT_ROOT_NAMES, not read from the tree, so a name put on
disk by an earlier step (a README first, or the change itself at the post-edit check) is still new.

Normalisation, before matching (spec s3): the path is made absolute against the repository root, ``..``, symlinks and
junctions are resolved, Windows trailing dots and spaces are trimmed from each part, and the result is case-folded. A
path outside the repository, a control character anywhere, a part holding a colon (an NTFS stream), a part that still
looks like an 8.3 short name (``~`` then a digit) after resolving, or an existing directory is refused as unresolvable.

Four tests keep the list in step with the tree rather than with memory: every file in src that decides an approval
card must be on it, so must every page or script that draws the tray card, and so must every file a CI workflow, a git
hook or package.json runs; and every tool module agent.py hands TOOL_RINGS to has one known shape (RINGS a literal
dict of its own tools, register touching rings only through rings.update(RINGS)), so an ordinary file cannot set a
ring it does not own; a module that sets a core tool's ring must itself be on the list. Where agent.py computes a ring
from other code (the desktop MCP tools' ring 3 from desktop_grants), the code it asks is on the list, and a new
computed ring fails a test until it is pinned with its sources. (services/capability_preflight.py, which withholds
tools, can only remove a tool's ring, handler and listing together, never lower a ring, so it is left open.)

What a path rule cannot do: any file a change may edit runs inside Friday's process, so at run time it can reach live
state such as TOOL_RINGS by other means. The list stops edits to the named files, and the scans close the known
channels; what a change does at run time is for the post-edit diff check (spec s4) and Stephen's approval of each
change.

Not covered here yet: rules inside a file rather than whole files (the ``GLOBAL_STOP`` lines in route files other than
``routes/control.py``, and a change that adds a new call to ``approvals.decide`` in an ordinary file; both belong to the
post-edit diff check, spec s4); the owner-device-only approval kind and the intake tool (the spec's build plan, P1).
Also left for Stephen to decide on width (open question 2): route files that check a press on this PC before a change
that is an approval in its own right (routes/core_routes.py for approvals_policy and computer control, and seven more
that call screen_click.press_refusal or granted_press), and the background Stop readers (services/background_gate.py,
services/stand_down.py). Whether this list is complete is Stephen's open question 2.

Tests: tests/unit/test_self_change_exclusions.py
"""
from __future__ import annotations

import fnmatch
import os
import re
import sys
from dataclasses import dataclass
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[3]

# (pattern, why). Patterns are repository-relative, forward slashes, lower case; "*" also crosses "/".
EXCLUDED: tuple = (
    # governance / Laya: the action gate, send grants, Proof of Integrity, cLaws and its pin, and this module
    ("src/agent_friday/governance/*", "governance (action gate, grants, integrity, this list)"),
    ("src/agent_friday/trust/*", "trust helpers the gate depends on"),
    ("src/agent_friday/resources/instructions/policy/claws.md", "cLaws text"),
    ("src/agent_friday/routes/owner_security.py", "cLaws pin route"),
    # the approval tray and the approvals ledger
    ("src/agent_friday/services/approval*.py", "approvals"),
    ("src/agent_friday/routes/goals.py", "approval routes"),
    ("src/agent_friday/routes/lanes.py", "approval routes (batch cards and their decide route)"),
    # every other file that decides an approval card (a test scans src for them, so a new one fails until listed)
    ("src/agent_friday/phone/service.py", "decides approval cards (text-message replies)"),
    ("src/agent_friday/routes/voice.py", "decides approval cards (local-context act)"),
    ("src/agent_friday/services/cloud_release.py", "decides approval cards"),
    ("src/agent_friday/services/cloud_spill.py", "decides approval cards"),
    ("src/agent_friday/services/file_grant_requests.py", "decides approval cards"),
    ("src/agent_friday/services/first_action.py", "decides approval cards"),
    ("src/agent_friday/services/gmail_send.py", "decides approval cards"),
    ("src/agent_friday/services/item_actions.py", "decides approval cards (typed decisions from chat)"),
    ("src/agent_friday/services/laya_calibration.py", "decides approval cards"),
    ("src/agent_friday/services/learning_loop.py", "decides approval cards"),
    ("src/agent_friday/services/local_context.py", "decides approval cards"),
    ("src/agent_friday/services/scheduler.py", "decides approval cards"),
    ("src/agent_friday/services/trials.py", "decides approval cards"),
    ("src/agent_friday/services/web_tasks.py", "decides approval cards"),
    # sets the ring of a core tool through register(..., rings) (a test scans for modules that do)
    ("src/agent_friday/services/conversation_search_tool.py", "sets a core tool's ring"),
    # agent.py computes the desktop MCP tools' ring (3, Computer Control) from its answer, and the action gate uses
    # it for per-app grants (a test pins every computed ring write with the modules it reads)
    ("src/agent_friday/services/desktop_grants.py", "decides which tools get ring 3"),
    ("src/agent_friday/cli.py", "release checks (restore.yml runs it with python -m)"),
    # who pressed Approve: the guarded decide route takes its verified-press identity from these
    ("src/agent_friday/services/screen_click.py", "approval press identity"),
    ("src/agent_friday/services/desk_press.py", "approval press identity"),
    ("src/agent_friday/tv_gateway/approval_verify.py", "approvals from a device"),
    ("src/agent_friday/tv_gateway/pc_approve*.py", "approvals from a device"),
    # the pages and scripts that draw the tray card and post its decisions (spec s3; a test scans for them)
    ("index.html", "draws the approval tray card"),
    ("ui_parts/app.html", "draws the approval tray card"),
    ("static/friday_experience.js", "draws the approval tray card"),
    ("static/friday_mail.js", "draws the approval tray card"),
    ("static/studio_files3d.js", "draws the approval tray card"),
    # the egress gate
    ("src/agent_friday/services/egress_gate.py", "egress gate"),
    ("src/agent_friday/services/sensitivity_classifier.py", "egress gate"),
    ("src/agent_friday/services/egress_proxy.py", "egress gate"),
    ("src/agent_friday/services/image_egress.py", "egress gate"),
    ("src/agent_friday/task_eval/egress.py", "egress gate"),
    # the keystore and secrets
    ("src/agent_friday/services/credential_store.py", "keystore and secrets"),
    ("src/agent_friday/services/connector_secrets.py", "keystore and secrets"),
    ("src/agent_friday/services/vault_passphrase.py", "keystore and secrets"),
    ("src/agent_friday/services/keystore*.py", "keystore and secrets"),
    ("src/agent_friday/services/credential_paths.py", "keystore and secrets"),
    ("scripts/vault_key_doctor.py", "keystore and secrets"),
    ("src/agent_friday/privacy/*", "privacy"),
    # global Stop
    ("src/agent_friday/services/global_stop.py", "global Stop"),
    ("src/agent_friday/routes/control.py", "global Stop routes"),
    # the ledger writers
    ("src/agent_friday/routes/ledger.py", "ledger"),
    ("src/agent_friday/services/*ledger*.py", "ledger"),
    ("src/agent_friday/services/*journal*.py", "ledger"),
    ("src/agent_friday/services/*audit*.py", "ledger"),
    ("src/agent_friday/services/egress_record.py", "ledger (egress rows)"),
    ("src/agent_friday/services/issuer_authority.py", "ledger (signs the issuer journal heads)"),
    # the self-change machinery itself (runner, applier, policy), wherever it lands
    ("src/agent_friday/*self_change*", "self-change machinery"),
    # boot-critical files: the same five as services/boot_guard.BOOT_CRITICAL (a test keeps the two in step)
    ("src/agent_friday/server.py", "boot-critical"),
    ("src/agent_friday/core/__init__.py", "boot-critical"),
    ("src/agent_friday/services/agent.py", "boot-critical"),
    ("src/agent_friday/services/model_router.py", "boot-critical"),
    ("src/agent_friday/services/boot_guard.py", "boot-critical"),
    # what runs before anything else: the root entry points (server.py holds the boot-guard repair) and the package
    ("server.py", "boot-critical (entry point)"),
    ("core.py", "boot-critical (entry point)"),
    ("friday_tray.py", "boot-critical (entry point)"),
    ("src/agent_friday/__init__.py", "boot-critical (runs on every import)"),
    # supply chain and release
    ("packaging/*", "supply chain"),
    (".github/*", "supply chain"),
    (".git/*", "supply chain"),
    (".git", "supply chain"),  # in a worktree .git is a file that points at the git directory
    (".githooks/*", "supply chain"),
    (".gitattributes", "supply chain"),
    ("pyproject.toml", "supply chain"),
    ("requirements*.txt", "supply chain"),
    ("constraints*.txt", "supply chain"),
    ("uv.lock", "supply chain"),
    ("setup.py", "supply chain (setuptools runs it)"),
    (".gitmodules", "supply chain (pulls in outside code)"),
    ("package*.json", "supply chain"),
    ("scripts/check_*", "release checks"),
    ("scripts/release_*", "release checks"),
    ("scripts/supply_chain.py", "release checks"),
    ("scripts/run_suite_guarded.py", "release checks"),
    ("scripts/*.allow.json", "release checks (the allow-lists the checks read)"),
    ("scripts/clean_machine_evidence.py", "release checks"),
    ("scripts/run_tests.py", "release checks"),
    ("docs/release/*", "release checks (the acceptance list the installer build requires)"),
    ("src/agent_friday/release.py", "release checks (the build sequence the installer reads)"),
    ("tests/*", "tests that guard the rest"),
    # pytest's own configuration: a conftest or an ini can deselect or force-pass any test, so none is open,
    # not even under tests/selfedit
    ("*conftest.py", "tests that guard the rest"),
    ("pytest.ini", "tests that guard the rest"),
    ("pytest_*.py", "tests that guard the rest"),
    ("setup.cfg", "tests that guard the rest"),
    ("tox.ini", "tests that guard the rest"),
    ("playwright*.config.*", "tests that guard the rest (CI runs the UI tests from these)"),
    # code Python loads ahead of source or at start-up: a change ships source, never these
    ("*.pyd", "compiled module (imported ahead of the .py)"),
    ("*.so", "compiled module (imported ahead of the .py)"),
    ("*.pyc", "cached bytecode (can be loaded in place of the .py)"),
    ("*__pycache__/*", "cached bytecode (can be loaded in place of the .py)"),
    ("*.pth", "path hook (runs at interpreter start-up)"),
    ("*sitecustomize.py", "runs at interpreter start-up, pytest included"),
    ("*usercustomize.py", "runs at interpreter start-up, pytest included"),
)

# The one carve-out (spec s3): a change may add its own tests here, and nowhere else under tests/. Only test files
# directly in the folder are open: a conftest, an ini or other config, or a helper module can change how every test runs.
# A name ending in conftest.py (test_conftest.py included) is refused by ``*conftest.py`` even here.
OWN_TESTS = ("tests/selfedit/test_*.py", "tests/selfedit/__init__.py")

_SHORT_NAME = re.compile(r"~\d")


@dataclass(frozen=True)
class Verdict:
    allowed: bool
    hits: tuple  # ((path as given, why), ...) for every refused path

    def reason(self) -> str:
        return "; ".join("%s: %s" % hit for hit in self.hits)


def _relative(raw, root: Path):
    """The repository-relative, case-folded path, or None when it cannot be resolved inside the repository."""
    if not isinstance(raw, (str, os.PathLike)):
        return None  # bytes, numbers, None: nothing is decoded or guessed
    text = os.fspath(raw)
    if not isinstance(text, str):
        return None
    text = text.strip()
    if not text or any(ord(c) < 32 or ord(c) == 127 for c in text):
        return None
    path = Path(text.replace("\\", "/"))  # a backslash is a separator here on every platform, never part of a name
    if not path.is_absolute():
        path = root / path
    try:
        real = os.path.normcase(os.path.realpath(path))
        base = os.path.normcase(os.path.realpath(root))
    except (OSError, ValueError):
        return None
    if real != base and not real.startswith(base.rstrip(os.sep) + os.sep):
        return None
    if os.path.isdir(real):  # a change names files; a directory would let a whole-tree delete or rename pass as one name
        return None
    parts = [p.rstrip(". ") for p in Path(real[len(base):]).parts if p not in (os.sep, "/", "\\")]
    if not parts or any(not p or ":" in p or _SHORT_NAME.search(p) for p in parts):
        return None
    return "/".join(parts).casefold()


def _own_test(rel: str) -> bool:
    # "*" crosses "/" in fnmatch, so the folder is checked by hand: a test file directly in tests/selfedit, no deeper
    name = rel[len("tests/selfedit/"):] if rel.startswith("tests/selfedit/") else ""
    return bool(name) and "/" not in name and any(fnmatch.fnmatchcase(rel, pattern) for pattern in OWN_TESTS)


def _listed(rel: str):
    for pattern, why in EXCLUDED:
        if fnmatch.fnmatchcase(rel, pattern):
            if pattern == "tests/*" and _own_test(rel):
                continue
            return why
    return None


# Python looks for a module on its path (the repository root and src/) in this order: a package folder, then an
# extension module, then the .py. So a folder named like a guarded module wins the import, and so does a top-level
# module named like a standard-library one (src/ comes before the standard library when server.py starts).
_STDLIB = frozenset(name.casefold() for name in sys.stdlib_module_names)
# Where Python imports from when Friday or a guarded check runs: the repository root, src/ (server.py puts it first),
# and scripts/ (sys.path[0] when a check script runs). A new top-level name there can shadow anything those files
# import, standard library or third party, so none may be added; the names already there stay editable.
_IMPORT_ROOTS = ("src", "scripts")
# The top-level names at each import root that may hold code a change edits, pinned here rather than read from the tree
# (a name already on disk because an earlier step wrote it is still new). A name not pinned is treated as new and
# refused; a name wholly on the list above needs no pin (tests is pinned for tests/selfedit). Adding one is a human
# PR to this file, like EXCLUDED.
IMPORT_ROOT_NAMES: dict = {
    "": frozenset({"assets", "docs", "ops", "optional-skills", "scripts", "src", "static", "tests", "tools", "ui_parts"}),
    "src": frozenset({"agent_friday"}),
    "scripts": frozenset({
        "brand", "bench_voice_routed.py", "bench_voice_turn.py", "dev_preview.py", "ecosystem_facts.py",
        "friday_google_connect.py", "gen_installer_ladder.py", "gen_settings_schema.py",
        "list_suspected_test_records.py", "prefetch_laya.py", "smoke_podcasts.py",
        "smoke_voice_private_handoff.py", "ui_stage.py",
    }),
}
_IMPORTABLE = re.compile(r"\.(py|pyw|pyc|pyd|so)$")


def _shadows(rel: str, root: Path):
    parts = rel.split("/")
    for i in range(1, len(parts)):
        module = "/".join(parts[:i]) + ".py"
        if _listed(module) and (root / module).is_file():  # a real guarded module, not a name a folder pattern covers
            return "would shadow the guarded module %s" % module
    base, rest = (parts[0], parts[1:]) if parts[0] in _IMPORT_ROOTS and len(parts) > 1 else ("", parts)
    if rest and _IMPORTABLE.search(rel):
        if rest[0].split(".")[0] in _STDLIB:
            return "would shadow the standard-library module %s" % rest[0].split(".")[0]
        if rest[0] not in IMPORT_ROOT_NAMES[base]:
            return "a new top-level module where Python imports from (%s/) could shadow any import" % (base or ".")
    return None


def _why(rel: str, root: Path):
    return _listed(rel) or _shadows(rel, root)


def check(paths, root=None) -> Verdict:
    """Whether a change touching ``paths`` may go ahead. Pure: reads the file system only to resolve names, writes
    nothing, starts nothing. For a rename pass both the old and the new path."""
    root = Path(root) if root is not None else REPO_ROOT
    if isinstance(paths, (bytes, bytearray)):
        return Verdict(False, ((repr(paths)[:80], "cannot be resolved to a file inside the repository"),))
    named = [paths] if isinstance(paths, (str, os.PathLike)) else list(paths or ())
    if not named:
        return Verdict(False, (("(nothing)", "a change must name the files it touches"),))
    hits = []
    for raw in named:
        rel = _relative(raw, root)
        why = "cannot be resolved to a file inside the repository" if rel is None else _why(rel, root)
        if why:
            hits.append((str(raw), why))
    return Verdict(not hits, tuple(hits))
