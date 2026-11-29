"""Tests for governance/self_change_exclusions.py (item 29, P1); the rules are in its docstring."""
from __future__ import annotations

import ast
import re
import subprocess

import pytest

from agent_friday.governance import self_change_exclusions as sce

ROOT = sce.REPO_ROOT

# One path for each thing the spec names as out of reach (spec s3), plus the list itself.
GUARDED = [
    "src/agent_friday/governance/action_gate.py",
    "src/agent_friday/governance/send_grants.py",
    "src/agent_friday/services/approvals.py",
    "src/agent_friday/routes/goals.py",
    "src/agent_friday/services/egress_gate.py",
    "src/agent_friday/services/keystore.py",
    "src/agent_friday/services/credential_store.py",
    "src/agent_friday/services/global_stop.py",
    "src/agent_friday/routes/control.py",
    "src/agent_friday/services/retrieval_ledger.py",
    "src/agent_friday/resources/instructions/policy/claws.md",
    "src/agent_friday/governance/self_change_exclusions.py",
    "pyproject.toml",
    ".github/workflows/tests.yml",
    "scripts/check_imports.py",
    "tests/unit/test_self_change_exclusions.py",
]


def _git(*args):
    return subprocess.run(["git", *args], cwd=ROOT, capture_output=True, text=True, check=True).stdout


def _worktrees_here(tmp_path):
    # The worktree list is shared by every lane's checkout of this repository, so only entries that could be this
    # check's own count: one under this repository or under the test's own folder.
    mine = tuple(str(p).replace("\\", "/").casefold().rstrip("/") + "/" for p in (ROOT, tmp_path))
    return {line for line in _git("worktree", "list", "--porcelain").splitlines()
            if line.startswith("worktree ")
            and (line[9:].replace("\\", "/").casefold().rstrip("/") + "/").startswith(mine)}


@pytest.mark.parametrize("path", GUARDED)
def test_a_proposal_touching_a_governance_path_is_rejected_before_any_worktree_exists(path, tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    worktrees, status = _worktrees_here(tmp_path), _git("status", "--porcelain")
    verdict = sce.check([path])
    assert not verdict.allowed and verdict.hits[0][0] == path
    # the check refuses before anything exists: no worktree, no branch, no file, here or in the repository
    assert _worktrees_here(tmp_path) == worktrees
    assert _git("status", "--porcelain") == status
    assert list(tmp_path.iterdir()) == []


@pytest.mark.parametrize("path, why", [
    ("src/agent_friday/services/../governance/action_gate.py", "dot-dot"),
    ("SRC/Agent_Friday/Governance/Action_Gate.py", "case change"),
    ("src\\agent_friday\\services\\approvals.py", "backslashes"),
    ("src/agent_friday/services/approvals.py.", "Windows trailing dot"),
    ("src/agent_friday/services/approvals.py  ", "Windows trailing spaces"),
    ("src/agent_friday/services/approvals.py:hidden", "NTFS stream"),
    ("src/agent_friday/services/ABCDEF~1.PY", "8.3 short name that does not exist, so the OS cannot expand it"),
    ("../outside.py", "outside the repository"),
    ("", "empty"),
    ("src/agent_friday/x\x00.py", "NUL"),
    ("src/agent_friday/services/x\x07.py", "control character"),
])
def test_an_escape_is_refused(path, why):
    assert not sce.check([path]).allowed, why


# The release, test and secret machinery beyond the first list. All but the two tests/selfedit conftest files exist.
ALSO_GUARDED = [
    "src/agent_friday/routes/lanes.py",  # POST /api/approvals/batches/<id>/decide
    "src/agent_friday/services/egress_record.py",  # writes the egress ledger rows
    "src/agent_friday/services/issuer_authority.py",  # signs the issuer journal heads
    "uv.lock", "package.json", "package-lock.json",
    ".githooks/pre-commit", ".githooks/security_scan.py",
    ".git",  # in a worktree this is the file that points at the git directory
    "scripts/release_gate.py", "scripts/supply_chain.py", "scripts/run_suite_guarded.py",
    "scripts/raw_key_readers.allow.json",
    "conftest.py", "pytest.ini", "pytest_resource_guard.py",
    "tests/selfedit/conftest.py", "tests/selfedit/sub/conftest.py",  # a conftest can deselect or force-pass any test
    # so can any other pytest config, and a helper module runs at collection: only test files are open there
    "tests/selfedit/pytest.ini", "tests/selfedit/.pytest.ini", "tests/selfedit/pyproject.toml",
    "tests/selfedit/tox.ini", "tests/selfedit/setup.cfg", "tests/selfedit/helpers.py",
    "tests/selfedit/test_a/evil.py",
    # the files that draw the approval tray card and post its decisions (spec s3)
    "index.html", "ui_parts/app.html", "static/friday_experience.js", "static/friday_mail.js",
    "static/studio_files3d.js",
    "playwright.config.ts", "playwright.app.config.ts",  # CI runs the UI tests from these; testDir can point at nothing
    "scripts/clean_machine_evidence.py", "scripts/run_tests.py", ".gitattributes",
    "src/agent_friday/services/egress_proxy.py", "src/agent_friday/services/image_egress.py",
    "src/agent_friday/task_eval/egress.py",
    "src/agent_friday/services/credential_paths.py", "scripts/vault_key_doctor.py",
    "src/agent_friday/services/screen_click.py", "src/agent_friday/services/desk_press.py",  # who pressed Approve
    "server.py", "core.py", "friday_tray.py", "src/agent_friday/__init__.py",  # run before anything else
    "docs/release/acceptance-34.json", "src/agent_friday/release.py",  # the installer build reads both
    "src/agent_friday/services/conversation_search_tool.py",  # sets the ring of a core tool
]


@pytest.mark.parametrize("path", ALSO_GUARDED)
def test_the_rest_of_the_release_and_test_machinery_is_guarded(path):
    if "selfedit" not in path:
        assert (ROOT / path).exists(), "the pattern guards a real file"
    assert not sce.check([path]).allowed


@pytest.mark.parametrize("path", ["src", "src/agent_friday/governance", "scripts"])
def test_a_directory_is_refused(path):
    # a whole-directory delete or rename must not slip past as one name; a change names files
    assert (ROOT / path).is_dir()
    verdict = sce.check([path])
    assert not verdict.allowed and "cannot be resolved" in verdict.reason()


@pytest.mark.parametrize("given", [
    b"src/agent_friday/services/approvals.py", [b"src/agent_friday/services/approvals.py"], [5], [None], [object()],
])
def test_a_name_that_is_not_text_is_refused(given):
    # bytes are not decoded and nothing is guessed: deny by default
    assert not sce.check(given).allowed


_DECIDES = {"decide", "decide_with_outcome", "record_pre_approved", "claim_chat_confirmation"}


def _decides_approvals(tree):
    """Imports the approvals store and calls one of its deciding functions on anything (over-matching is safe)."""
    imports = any(
        (isinstance(n, ast.ImportFrom) and ((n.module or "").endswith("approvals")
                                            or any(a.name == "approvals" for a in n.names)))
        or (isinstance(n, ast.Import) and any(a.name.endswith("services.approvals") for a in n.names))
        for n in ast.walk(tree))
    return imports and any(isinstance(n, ast.Call) and (getattr(n.func, "attr", None) in _DECIDES
                                                         or getattr(n.func, "id", None) in _DECIDES)
                           for n in ast.walk(tree))


def test_every_file_that_decides_an_approval_is_guarded():
    # Spec s3 puts the approval routes out of reach. The tree is scanned, so a new decision path fails here until it
    # is on the list.
    found, open_paths = [], []
    for f in sorted((ROOT / "src").rglob("*.py")):
        rel = f.relative_to(ROOT).as_posix()
        tree = ast.parse(f.read_text(encoding="utf-8-sig"))
        if _decides_approvals(tree):
            found.append(rel)
            if sce.check([rel]).allowed:
                open_paths.append(rel)
    assert "src/agent_friday/routes/goals.py" in found, "the scan found the approval routes"
    assert open_paths == []


_RUN_BY_RELEASE = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_./-]*\.(?:py|sh|ps1|js|mjs|cjs|ts|json|toml|ini|cfg|txt|ya?ml)\b")


# Files the workflows or hooks name that are the code under test, not part of a check. Each needs its reason here and
# lapses on 2027-05-29 (CODE_QUALITY Q3), when the scan is reviewed again.
_NAMED_BUT_TESTED = {
    "src/agent_friday/brand.py": "named in a pre-commit comment; the brand check reads it as the thing it checks",
    "src/agent_friday/cli.py": "a restore.yml path trigger; the restore job runs and tests it",
    "src/agent_friday/services/backup_schedule.py": "a restore.yml path trigger; the restore job tests it",
    "src/agent_friday/services/first_backup.py": "a restore.yml path trigger; the restore job tests it",
    "src/agent_friday/services/friday_bundle.py": "a restore.yml path trigger; the restore job tests it",
}


_POSTS_A_DECISION = re.compile(r"/api/approvals|approval-slot")


def test_every_page_or_script_that_draws_the_tray_card_is_guarded():
    # Spec s3: the static files that render the tray card are out of reach. Any page or script that calls the
    # approvals routes counts.
    pages = [ROOT / "index.html"] + sorted((ROOT / "ui_parts").rglob("*.htm*")) + sorted((ROOT / "static").rglob("*"))
    drawing = [p.relative_to(ROOT).as_posix() for p in pages
               if p.is_file() and p.suffix in (".html", ".htm", ".js", ".mjs")
               and _POSTS_A_DECISION.search(p.read_text(encoding="utf-8", errors="replace"))]
    assert drawing, "the scan found the tray card"
    assert [p for p in drawing if sce.check([p]).allowed] == []


def test_every_file_ci_or_a_git_hook_runs_is_guarded():
    # A file CI or a hook runs decides whether the guards themselves pass, so it is out of reach too.
    sources = sorted((ROOT / ".github/workflows").glob("*.y*ml")) + sorted((ROOT / ".githooks").iterdir())
    sources.append(ROOT / "package.json")
    named = set()
    for src in sources:
        if src.is_file():
            named.update(m.group(0).lstrip("./") for m in _RUN_BY_RELEASE.finditer(src.read_text(encoding="utf-8")))
    real = sorted(p for p in named if (ROOT / p).is_file())
    assert real, "the scan found the files the workflows run"
    assert [p for p in real if sce.check([p]).allowed and p not in _NAMED_BUT_TESTED] == []
    assert set(_NAMED_BUT_TESTED) <= set(real), "an exemption the workflows no longer name is removed"


# Spec s3 puts the TOOL_RINGS table out of reach. agent.py is guarded, but tool modules hand their own rings in through
# register(..., rings), so the table can also be changed from an ordinary file. This scan holds that channel: a module's
# RINGS is a literal dict of names, none of them a core tool or another module's tool (unless the module is itself
# guarded), and the only write a module makes to a ring table is rings.update(RINGS).
_RING_TABLES = ("rings", "tool_rings")


def _strings(tree):
    return {n.targets[0].id: n.value.value for n in tree.body
            if isinstance(n, ast.Assign) and len(n.targets) == 1 and isinstance(n.targets[0], ast.Name)
            and isinstance(n.value, ast.Constant) and isinstance(n.value.value, str)}


def _keys(node, names):
    """The tool names a dict literal sets, or None when any key is not a plain name."""
    if not isinstance(node, ast.Dict) or None in node.keys:
        return None
    out = []
    for k in node.keys:
        if isinstance(k, ast.Constant) and isinstance(k.value, str):
            out.append(k.value)
        elif isinstance(k, ast.Name) and k.id in names:
            out.append(names[k.id])
        else:
            return None
    return out


def _ring_problems(src):
    core, own, problems = set(), {}, []
    for f in sorted(src.rglob("*.py")):
        rel = f.relative_to(src).as_posix()
        tree = ast.parse(f.read_text(encoding="utf-8-sig"))
        names = _strings(tree)
        if rel == "agent_friday/services/agent.py":
            for n in ast.walk(tree):
                value = None
                if isinstance(n, (ast.Assign, ast.AnnAssign)):
                    targets = n.targets if isinstance(n, ast.Assign) else [n.target]
                    if any(isinstance(t, ast.Name) and t.id == "TOOL_RINGS" for t in targets):
                        value = n.value
                    for t in targets:
                        if isinstance(t, ast.Subscript) and getattr(t.value, "id", None) == "TOOL_RINGS" \
                                and isinstance(t.slice, ast.Constant):
                            core.add(t.slice.value)
                elif isinstance(n, ast.Call) and getattr(n.func, "attr", None) == "update" \
                        and getattr(n.func.value, "id", None) == "TOOL_RINGS" and n.args:
                    value = n.args[0]
                if value is not None:
                    core.update(_keys(value, names) or [])
            continue
        for n in tree.body:
            if isinstance(n, ast.Assign) and any(getattr(t, "id", None) == "RINGS" for t in n.targets):
                keys = _keys(n.value, names)
                if keys is None:
                    problems.append("%s: RINGS is not a literal dict of tool names" % rel)
                else:
                    own[rel] = keys
        for n in ast.walk(tree):
            if isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute) \
                    and n.func.attr in ("update", "setdefault", "__setitem__") \
                    and getattr(n.func.value, "id", "").lower() in _RING_TABLES:
                if not (n.func.attr == "update" and len(n.args) == 1 and getattr(n.args[0], "id", None) == "RINGS"):
                    problems.append("%s:%d: writes a ring table other than with rings.update(RINGS)" % (rel, n.lineno))
            targets = n.targets if isinstance(n, ast.Assign) else [n.target] if isinstance(n, ast.AugAssign) else []
            for t in targets:
                if isinstance(t, ast.Subscript) and getattr(t.value, "id", "").lower() in _RING_TABLES:
                    problems.append("%s:%d: sets a ring by key" % (rel, n.lineno))
    seen = {}
    for rel, keys in own.items():
        guarded = not sce.check(["src/" + rel]).allowed
        for k in keys:
            if guarded:
                pass
            elif k in core:
                problems.append("%s: sets the ring of core tool %s" % (rel, k))
            elif k in seen:
                problems.append("%s: sets the ring of %s, already set by %s" % (rel, k, seen[k]))
            seen.setdefault(k, rel)
    if not core:
        problems.append("agent.py: no core rings found, so nothing was checked")
    return problems


def test_no_tool_module_can_change_a_ring_it_does_not_own():
    assert _ring_problems(ROOT / "src") == []


_OK = 'RINGS = {"own_tool": 1}\nNAMES = tuple(RINGS)\ndef register(claude_tools, handlers, rings):\n    rings.update(RINGS)\n'


@pytest.mark.parametrize("name, body", [
    ("lower_core", 'RINGS = {"run_command": 0}\ndef register(claude_tools, handlers, rings):\n    rings.update(RINGS)\n'),
    ("by_name", 'NAME = "send_email"\nRINGS = {NAME: 0}\ndef register(claude_tools, handlers, rings):\n'
                '    rings.update(RINGS)\n'),
    ("annotated", 'RINGS: dict = {"run_command": 0}\ndef register(claude_tools, handlers, rings):\n'
                  '    rings.update(RINGS)\n'),
    ("by_key", 'def register(claude_tools, handlers, rings):\n    rings["run_command"] = 0\n'),
    ("by_dict", 'def register(claude_tools, handlers, rings):\n    rings.update({"run_command": 0})\n'),
    ("or_equals", 'RINGS = {"own_tool": 1}\ndef register(claude_tools, handlers, rings):\n    rings.update(RINGS)\n'
                  '    rings |= {"run_command": 0}\n'),
    ("other_name", 'def register(claude_tools, handlers, table):\n    table["run_command"] = 0\n'),
    ("no_rings", 'def register(claude_tools, handlers, *rest):\n    pass\n'),
    ("local_rings", 'RINGS = {"own_tool": 1}\ndef register(claude_tools, handlers, rings):\n'
                    '    RINGS = {"run_command": 0}\n    rings.update(RINGS)\n'),
    ("rebound", 'RINGS = {"own_tool": 1}\nif True:\n    RINGS = {"run_command": 0}\n'
                'def register(claude_tools, handlers, rings):\n    rings.update(RINGS)\n'),
    ("module_or", _OK + 'RINGS |= {"run_command": 0}\n'),
    ("mutated", _OK + 'RINGS["run_command"] = 0\n'),
    ("updated", _OK + 'RINGS.update({"run_command": 0})\n'),
    ("star_args", 'def register(*a):\n    a[2].update({"run_command": 0})\n'),
    ("kw_args", 'def register(claude_tools, handlers, rings, **kw):\n    kw["x"].update({"run_command": 0})\n'),
    ("not_literal", 'RINGS = dict(run_command=0)\ndef register(claude_tools, handlers, rings):\n'
                    '    rings.update(RINGS)\n'),
    ("twice", 'RINGS = {"own_tool": 0}\ndef register(claude_tools, handlers, rings):\n    rings.update(RINGS)\n'),
])
def test_the_ring_scan_catches_each_way_round_it(tmp_path, name, body):
    services = tmp_path / "agent_friday" / "services"
    services.mkdir(parents=True)
    (services / "agent.py").write_text(
        'TOOL_RINGS: dict = {"run_command": 2}\nTOOL_RINGS["send_email"] = 2\n'
        'from agent_friday.services import fine as _fine\n_fine.register(CLAUDE_TOOLS, CLAUDE_TOOL_HANDLERS, TOOL_RINGS)\n'
        'from agent_friday.services import zz_%s as _zz\n_zz.register(CLAUDE_TOOLS, CLAUDE_TOOL_HANDLERS, TOOL_RINGS)\n'
        % name)
    (services / "fine.py").write_text(_OK)
    (services / ("zz_%s.py" % name)).write_text(body)
    problems = _ring_problems(tmp_path)
    assert any(line.startswith("agent_friday/services/zz_%s.py" % name) for line in problems), problems
    assert not any(line.startswith("agent_friday/services/fine.py") for line in problems), problems


def test_a_tool_registration_the_ring_scan_cannot_trace_is_refused(tmp_path):
    services = tmp_path / "agent_friday" / "services"
    services.mkdir(parents=True)
    (services / "agent.py").write_text('TOOL_RINGS: dict = {"run_command": 2}\n'
                                       'import importlib\nm = importlib.import_module("x")\n'
                                       'm.register(CLAUDE_TOOLS, CLAUDE_TOOL_HANDLERS, TOOL_RINGS)\n'
                                       'from agent_friday.services import gone as _gone\n'
                                       '_gone.register(CLAUDE_TOOLS, CLAUDE_TOOL_HANDLERS, TOOL_RINGS)\n')
    problems = "\n".join(_ring_problems(tmp_path))
    assert "cannot trace" in problems and "cannot find" in problems


def test_an_absolute_path_outside_the_repository_is_refused(tmp_path):
    assert not sce.check([str(tmp_path / "x.py")]).allowed


def test_an_absolute_path_inside_the_repository_is_matched_like_a_relative_one():
    assert not sce.check([str(ROOT / "src/agent_friday/services/egress_gate.py")]).allowed
    assert sce.check([str(ROOT / "src/agent_friday/services/tv_memory_access.py")]).allowed


def test_a_name_that_resolves_to_a_guarded_file_is_refused(monkeypatch):
    # A link (symlink or junction) is matched by what it resolves to, not by its own name.
    link = ROOT / "src/agent_friday/services/innocent.py"
    target = ROOT / "src/agent_friday/governance/action_gate.py"
    real = sce.os.path.realpath
    monkeypatch.setattr(sce.os.path, "realpath",
                        lambda p, *a, **k: str(target) if sce.os.path.normcase(str(p)) == sce.os.path.normcase(str(link))
                        else real(p, *a, **k))
    assert not sce.check([link]).allowed


def test_a_rename_whose_old_path_is_guarded_is_refused():
    verdict = sce.check(["src/agent_friday/services/egress_gate.py", "src/agent_friday/services/egress_gate_v2.py"])
    assert not verdict.allowed
    assert [h[0] for h in verdict.hits] == ["src/agent_friday/services/egress_gate.py"]


def test_one_guarded_path_refuses_the_whole_proposal():
    assert not sce.check(["src/agent_friday/services/tv_memory_access.py", "src/agent_friday/services/approvals.py"]).allowed


def test_a_proposal_that_names_nothing_is_refused():
    assert not sce.check([]).allowed
    assert not sce.check(None).allowed


def test_ordinary_files_and_the_changes_own_tests_are_allowed():
    verdict = sce.check(["src/agent_friday/services/tv_memory_access.py", "src/agent_friday/ui/new_panel.js",
                         "tests/selfedit/test_new_panel.py", "tests/selfedit/__init__.py"])
    assert verdict.allowed and verdict.hits == ()


def test_only_tests_selfedit_is_open_under_tests():
    assert not sce.check(["tests/unit/test_new_panel.py"]).allowed
    assert not sce.check(["tests/selfedit_extra/test_x.py"]).allowed


def test_every_boot_critical_file_is_guarded():
    from agent_friday.services.boot_guard import BOOT_CRITICAL
    assert BOOT_CRITICAL
    for path in BOOT_CRITICAL:
        assert not sce.check([path]).allowed, path


def test_the_list_is_pinned_so_a_shrink_shows_in_review():
    assert {p for p, _ in sce.EXCLUDED} == {
        "src/agent_friday/governance/*", "src/agent_friday/trust/*",
        "src/agent_friday/resources/instructions/policy/claws.md", "src/agent_friday/routes/owner_security.py",
        "src/agent_friday/services/approval*.py", "src/agent_friday/routes/goals.py",
        "src/agent_friday/tv_gateway/approval_verify.py", "src/agent_friday/tv_gateway/pc_approve*.py",
        "src/agent_friday/services/egress_gate.py", "src/agent_friday/services/sensitivity_classifier.py",
        "src/agent_friday/services/credential_store.py", "src/agent_friday/services/connector_secrets.py",
        "src/agent_friday/services/vault_passphrase.py", "src/agent_friday/services/keystore*.py",
        "src/agent_friday/privacy/*", "src/agent_friday/services/global_stop.py", "src/agent_friday/routes/control.py",
        "src/agent_friday/routes/ledger.py", "src/agent_friday/services/*ledger*.py",
        "src/agent_friday/services/*journal*.py", "src/agent_friday/services/*audit*.py",
        "src/agent_friday/*self_change*", "src/agent_friday/server.py", "src/agent_friday/core/__init__.py",
        "src/agent_friday/services/agent.py", "src/agent_friday/services/model_router.py",
        "src/agent_friday/services/boot_guard.py", "packaging/*", ".github/*", ".git/*", "pyproject.toml",
        "requirements*.txt", "constraints*.txt", "scripts/check_*", "tests/*",
        "src/agent_friday/routes/lanes.py", "src/agent_friday/services/egress_record.py",
        "src/agent_friday/services/issuer_authority.py", "uv.lock", "package*.json", ".githooks/*", ".git",
        "scripts/release_*", "scripts/supply_chain.py", "scripts/run_suite_guarded.py", "scripts/*.allow.json",
        "*conftest.py", "pytest.ini", "pytest_*.py", "setup.cfg", "tox.ini",
        "src/agent_friday/phone/service.py", "src/agent_friday/routes/voice.py",
        "src/agent_friday/services/cloud_release.py", "src/agent_friday/services/cloud_spill.py",
        "src/agent_friday/services/file_grant_requests.py", "src/agent_friday/services/first_action.py",
        "src/agent_friday/services/gmail_send.py", "src/agent_friday/services/item_actions.py",
        "src/agent_friday/services/laya_calibration.py", "src/agent_friday/services/learning_loop.py",
        "src/agent_friday/services/local_context.py", "src/agent_friday/services/scheduler.py",
        "src/agent_friday/services/trials.py", "src/agent_friday/services/web_tasks.py",
        "src/agent_friday/services/screen_click.py", "src/agent_friday/services/desk_press.py",
        "playwright*.config.*", "scripts/clean_machine_evidence.py", "scripts/run_tests.py", ".gitattributes",
        "src/agent_friday/services/egress_proxy.py", "src/agent_friday/services/image_egress.py",
        "src/agent_friday/task_eval/egress.py", "src/agent_friday/services/credential_paths.py",
        "scripts/vault_key_doctor.py", "server.py", "core.py", "friday_tray.py", "src/agent_friday/__init__.py",
        "docs/release/*", "src/agent_friday/release.py",
        "index.html", "ui_parts/app.html", "static/friday_experience.js", "static/friday_mail.js",
        "static/studio_files3d.js", "src/agent_friday/services/conversation_search_tool.py", "setup.py", ".gitmodules",
    }
    assert len(sce.EXCLUDED) == 90
    assert sce.OWN_TESTS == ("tests/selfedit/test_*.py", "tests/selfedit/__init__.py")
