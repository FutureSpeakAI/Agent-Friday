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
    open_paths = []
    for f in sorted((ROOT / "src").rglob("*.py")):
        rel = f.relative_to(ROOT).as_posix()
        tree = ast.parse(f.read_text(encoding="utf-8-sig"))
        if _decides_approvals(tree) and sce.check([rel]).allowed:
            open_paths.append(rel)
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
        "static/studio_files3d.js",
    }
    assert len(sce.EXCLUDED) == 87
    assert sce.OWN_TESTS == ("tests/selfedit/test_*.py", "tests/selfedit/__init__.py")
