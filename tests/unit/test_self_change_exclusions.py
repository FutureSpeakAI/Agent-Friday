"""Tests for governance/self_change_exclusions.py (item 29, P1); the rules are in its docstring."""
from __future__ import annotations

import ast
import re
import subprocess
import sys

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
    "src/agent_friday/services/desktop_grants.py",  # decides which MCP tools get ring 3
    "src/agent_friday/cli.py",  # restore.yml runs it with python -m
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


_RUN_BY_RELEASE = re.compile(r"[A-Za-z0-9_.][A-Za-z0-9_./-]*\.(?:py|sh|ps1|js|mjs|cjs|ts|json|toml|ini|cfg|txt|ya?ml)\b")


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


def test_the_tray_card_scan_sees_a_new_page(tmp_path, monkeypatch):
    # the scan above must fail for a page it has not seen: point it at a copy with one more page
    for part in ("static", "ui_parts"):
        (tmp_path / part).mkdir()
    (tmp_path / "index.html").write_text("<html></html>")
    (tmp_path / "static" / "zz_tray_probe.js").write_text('fetch("/api/approvals/x/decide", {method: "POST"});')
    monkeypatch.setattr(sys.modules[__name__], "ROOT", tmp_path)
    with pytest.raises(AssertionError):
        test_every_page_or_script_that_draws_the_tray_card_is_guarded()


def _named_by_release(text):
    """Repository files a workflow, hook or package.json names, leaving out comments and paths: trigger lists (those
    choose which changes start a job; they do not run anything)."""
    named, paths_indent = set(), None
    for line in text.splitlines():
        body = line.lstrip()
        indent = len(line) - len(body)
        if paths_indent is not None:
            if body.startswith("-") and indent >= paths_indent:
                continue
            paths_indent = None
        if re.match(r"paths(-ignore)?:\s*$", body):
            paths_indent = indent
            continue
        if body.startswith("#"):
            continue
        named.update(m.group(0).removeprefix("./") for m in _RUN_BY_RELEASE.finditer(line))
        for m in re.finditer(r"-m\s+([A-Za-z_][A-Za-z0-9_.]*)", line):
            mod = m.group(1).replace(".", "/")
            named.update({"src/%s.py" % mod, "src/%s/__main__.py" % mod, "%s.py" % mod})
    return named


def test_every_file_ci_or_a_git_hook_runs_is_guarded():
    # A file CI or a hook runs decides whether the guards themselves pass, so it is out of reach too.
    sources = sorted((ROOT / ".github/workflows").glob("*.y*ml")) + sorted((ROOT / ".githooks").iterdir())
    sources.append(ROOT / "package.json")
    named = set()
    for src in sources:
        if src.is_file():
            named |= _named_by_release(src.read_text(encoding="utf-8"))
    real = sorted(p for p in named if (ROOT / p).is_file())
    assert "scripts/check_imports.py" in real, "the scan found the files the workflows run"
    assert [p for p in real if sce.check([p]).allowed] == []


def test_the_release_scan_reads_runs_not_triggers_or_comments():
    text = "on:\n  push:\n    paths:\n      - \"src/a.py\"\n      - 'src/b.py'\njobs:\n  x:\n    steps:\n" \
           "      # runs scripts/c.py\n      - run: python scripts/d.py && ./.githooks/e.sh\n" \
           "      - run: python -m agent_friday.cli restore\n"
    assert _named_by_release(text) == {"scripts/d.py", ".githooks/e.sh", "src/agent_friday/cli.py",
                                       "src/agent_friday/cli/__main__.py", "agent_friday/cli.py"}


# Spec s3 puts the TOOL_RINGS table out of reach. agent.py is guarded, but tool modules hand their own rings in through
# register(claude_tools, handlers, rings), so the table could also be changed from an ordinary file. The scan accepts one
# known shape and refuses everything else: RINGS is bound once, at module level, to a literal dict naming only the
# module's own tools (none of them a core tool or another module's, unless the module is itself guarded); register takes
# (claude_tools, handlers, rings, ...) with no *args or **kwargs; rings appears in one statement, rings.update(RINGS);
# and RINGS is otherwise only read inside tuple(), list(), sorted(), set(), frozenset() or len().
_READS = {"tuple", "list", "sorted", "set", "frozenset", "len"}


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


def _core_rings(tree, names):
    core = set()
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
    return core


def _registered(tree):
    """The modules agent.py hands TOOL_RINGS to (as src-relative paths), and any call it makes that cannot be traced."""
    aliases = {}
    for n in ast.walk(tree):
        if isinstance(n, ast.ImportFrom) and (n.module or "").startswith("agent_friday"):
            for a in n.names:
                aliases[a.asname or a.name] = "%s/%s.py" % (n.module.replace(".", "/"), a.name)
    found, untraced = set(), []
    for n in ast.walk(tree):
        if isinstance(n, ast.Call) and any(getattr(x, "id", None) == "TOOL_RINGS"
                                           for x in list(n.args) + [k.value for k in n.keywords]):
            base = getattr(n.func, "value", None)
            if getattr(n.func, "attr", None) == "register" and isinstance(base, ast.Name) and base.id in aliases:
                found.add(aliases[base.id])
            elif getattr(n.func, "id", None) not in ("dict", "len", "sorted", "list", "set", "frozenset", "tuple"):
                untraced.append(n.lineno)
    return found, untraced


def _shape_problem(tree, registered=False):
    """None when the module's RINGS and register are the one known shape, else what is wrong."""
    parents = {child: node for node in ast.walk(tree) for child in ast.iter_child_nodes(node)}
    regs = [n for n in ast.walk(tree) if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)) and n.name == "register"
            and ("rings" in [a.arg for a in n.args.posonlyargs + n.args.args] or n.args.vararg or n.args.kwarg)]
    rings = [n for n in ast.walk(tree) if isinstance(n, ast.Name) and n.id == "RINGS"]
    if not regs and not rings:
        return "agent.py registers it, but it has no RINGS and register" if registered else None
    top = [n for n in tree.body if isinstance(n, ast.Assign) and len(n.targets) == 1
           and isinstance(n.targets[0], ast.Name) and n.targets[0].id == "RINGS"]
    if len(top) != 1 or len(regs) != 1:
        return "RINGS must be bound once at module level, with one register"
    reg = regs[0]
    if reg.args.vararg or reg.args.kwarg or [a.arg for a in reg.args.posonlyargs + reg.args.args][:3] != \
            ["claude_tools", "handlers", "rings"]:
        return "register must take (claude_tools, handlers, rings, ...) with no *args or **kwargs"
    touching = [st for st in ast.walk(reg) if isinstance(st, ast.stmt) and st is not reg
                and any(isinstance(x, ast.Name) and x.id == "rings" for x in ast.walk(st))]
    if [ast.unparse(st) for st in touching] != ["rings.update(RINGS)"] or \
            sum(isinstance(x, ast.Name) and x.id == "rings" for x in ast.walk(tree)) != 1:
        return "the only use of rings must be rings.update(RINGS)"
    for name in rings:
        if name is top[0].targets[0]:
            continue
        parent = parents.get(name)
        if not isinstance(name.ctx, ast.Load):
            return "RINGS is bound or changed more than once"
        if isinstance(parent, ast.Call) and name in parent.args and (
                (getattr(parent.func, "attr", None) == "update" and getattr(parent.func.value, "id", None) == "rings")
                or (isinstance(parent.func, ast.Name) and parent.func.id in _READS)):
            continue
        return "RINGS is used other than in rings.update(RINGS) or a read"
    return None


def _ring_problems(src):
    core, own, problems = set(), {}, []
    agent = src / "agent_friday/services/agent.py"
    agent_tree = ast.parse(agent.read_text(encoding="utf-8-sig"))
    registered, untraced = _registered(agent_tree)
    problems += ["agent.py:%d: hands TOOL_RINGS to something the scan cannot trace" % line for line in untraced]
    for rel in sorted(registered):
        if not (src / rel).is_file():
            problems.append("agent.py registers %s, which the scan cannot find" % rel)
    for f in sorted(src.rglob("*.py")):
        rel = f.relative_to(src).as_posix()
        tree = ast.parse(f.read_text(encoding="utf-8-sig"))
        names = _strings(tree)
        if f == agent:
            core = _core_rings(tree, names)
            continue
        guarded = not sce.check(["src/" + rel]).allowed
        shape = _shape_problem(tree, registered=rel in registered)
        if shape and not guarded:
            problems.append("%s: %s" % (rel, shape))
            continue
        for n in tree.body:
            if isinstance(n, ast.Assign) and any(getattr(t, "id", None) == "RINGS" for t in n.targets):
                keys = _keys(n.value, names)
                if keys is None:
                    problems.append("%s: RINGS is not a literal dict of tool names" % rel)
                else:
                    own[rel] = (keys, guarded)
    seen = {}
    for rel, (keys, guarded) in own.items():
        for k in keys:
            if not guarded and k in core:
                problems.append("%s: sets the ring of core tool %s" % (rel, k))
            elif not guarded and k in seen:
                problems.append("%s: sets the ring of %s, already set by %s" % (rel, k, seen[k]))
            seen.setdefault(k, rel)
    if not core or not registered:
        problems.append("agent.py: no core rings or no registered tool modules found, so nothing was checked")
    return problems


# agent.py's own writes to TOOL_RINGS whose key or value is not a literal take their answer from other code, so the
# modules that answer must be guarded too. Each such write is pinned here with those modules; a new one fails until it
# is added, so it gets a human review.
_COMPUTED_RINGS = {
    "TOOL_RINGS[full] = 3 if desktop_server else 2": ("src/agent_friday/services/desktop_grants.py",),
}


def _computed_ring_writes(tree):
    def literal(node):
        return isinstance(node, ast.Constant)
    out = []
    for n in ast.walk(tree):
        if isinstance(n, (ast.Assign, ast.AugAssign, ast.AnnAssign)):
            targets = n.targets if isinstance(n, ast.Assign) else [n.target]
            if any(isinstance(t, ast.Subscript) and getattr(t.value, "id", None) == "TOOL_RINGS"
                   and not (literal(t.slice) and literal(n.value) and not isinstance(n, ast.AugAssign))
                   for t in targets):
                out.append(ast.unparse(n))
        elif isinstance(n, ast.Call) and getattr(n.func, "attr", None) in ("update", "setdefault", "__setitem__") \
                and getattr(n.func.value, "id", None) == "TOOL_RINGS":
            arg = n.args[0] if n.args else None
            if not (isinstance(arg, ast.Dict) and None not in arg.keys
                    and all(literal(k) and literal(v) for k, v in zip(arg.keys, arg.values))):
                out.append(ast.unparse(n))
    return out


def test_every_ring_agent_py_computes_comes_from_guarded_code():
    tree = ast.parse((ROOT / "src/agent_friday/services/agent.py").read_text(encoding="utf-8-sig"))
    found = _computed_ring_writes(tree)
    assert "TOOL_RINGS[full] = 3 if desktop_server else 2" in found, "the scan found the desktop ring"
    assert [w for w in found if w not in _COMPUTED_RINGS] == [], "a new computed ring: pin it with its sources"
    assert [m for w in found for m in _COMPUTED_RINGS[w] if sce.check([m]).allowed] == []


def test_the_computed_ring_scan_sees_each_form():
    tree = ast.parse('TOOL_RINGS["a"] = 2\nTOOL_RINGS[k] = 2\nTOOL_RINGS["b"] = x\nTOOL_RINGS["c"] += 1\n'
                     'TOOL_RINGS.update({"d": 1})\nTOOL_RINGS.update(other)\nTOOL_RINGS.setdefault(k, 0)\n')
    assert _computed_ring_writes(tree) == ["TOOL_RINGS[k] = 2", "TOOL_RINGS['b'] = x", "TOOL_RINGS['c'] += 1",
                                           "TOOL_RINGS.update(other)", "TOOL_RINGS.setdefault(k, 0)"]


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


@pytest.mark.parametrize("path", [
    # a package, an extension module or a cached bytecode file beside a guarded module is imported ahead of it
    "src/agent_friday/services/egress_gate/__init__.py",
    "src/agent_friday/services/egress_gate/inner.py",
    "src/agent_friday/services/global_stop.pyd",
    "src/agent_friday/services/boot_guard.cp313-win_amd64.pyd",
    "src/agent_friday/services/model_router.so",
    "src/agent_friday/services/__pycache__/agent.cpython-313.pyc",
    "src/agent_friday/services/desktop_grants/__init__.py",
    "server/__init__.py",
    # any compiled module or path hook at all: a change ships source, not binaries or start-up code
    "src/agent_friday/services/new_tool.pyd",
    "src/agent_friday/x.so",
    "lib.pyc",
    "src/x.pth",
    "x.pth",
    "src/sitecustomize.py",
    "sitecustomize.py",
    "usercustomize.py",
    "src/agent_friday/sitecustomize.py",
    # a top-level module on the import path that shares a standard-library name shadows it
    "src/hmac.py",
    "src/secrets.py",
    "src/hmac/__init__.py",
    "hmac.py",
    "json.py",
    "ssl.py",
])
def test_a_name_that_would_shadow_a_guarded_or_standard_module_is_refused(path):
    assert not sce.check([path]).allowed


@pytest.mark.parametrize("path", [
    # a new top-level name where Python imports from (the repository root, src/, and scripts/, which is sys.path[0]
    # when a guarded check script runs) can shadow any module those files import, standard library or third party,
    # whatever the suffix
    "src/hmac.pyw", "hmac.pyw", "src/json.pyw", "src/subprocess.pyw",
    "scripts/json.py", "scripts/pathlib.py", "scripts/importlib/__init__.py", "scripts/json.pyw",
    "src/cryptography/__init__.py", "src/cryptography/hazmat/primitives/ciphers/aead.py",
    "src/keyring.py", "src/requests.py", "src/flask/__init__.py", "src/werkzeug.py", "src/pytest.py",
    "src/_pytest/__init__.py", "cryptography/__init__.py", "keyring.py",
    "scripts/new_helper.py", "newmod.py", "src/newpkg/mod.py",
])
def test_a_new_top_level_module_where_python_imports_from_is_refused(path):
    assert not sce.check([path]).allowed


def test_a_name_already_on_disk_is_still_new_unless_pinned(tmp_path):
    # "New" must not be read from the tree at check time: a README can put a folder on disk first, and the post-edit
    # and merge-time checks run when the new file is already written. Only the pinned names stay editable.
    (tmp_path / "src" / "agent_friday").mkdir(parents=True)
    (tmp_path / "server.py").write_text("")
    (tmp_path / "src" / "cryptography").mkdir()
    (tmp_path / "src" / "cryptography" / "README.md").write_text("x")
    (tmp_path / "src" / "keyring.py").write_text("")
    (tmp_path / "scripts").mkdir()
    (tmp_path / "scripts" / "json.py").write_text("")
    assert not sce.check(["src/cryptography/__init__.py"], root=tmp_path).allowed
    assert not sce.check(["src/keyring.py"], root=tmp_path).allowed
    assert not sce.check(["scripts/json.py"], root=tmp_path).allowed
    assert sce.check(["src/agent_friday/services/new_tool.py"], root=tmp_path).allowed


def test_every_pinned_top_level_name_exists():
    # the pin only keeps existing names editable; a name not on it is treated as new and refused
    assert "agent_friday" in sce.IMPORT_ROOT_NAMES["src"]
    missing = [(base, name) for base, names in sce.IMPORT_ROOT_NAMES.items() for name in names
               if not (ROOT / base / name).exists()]
    assert missing == []


@pytest.mark.parametrize("path", [
    "scripts/dev_preview.py",  # an existing, unguarded script stays editable
    "newdir/readme.md",  # not importable
    "docs/new_note.md",
])
def test_existing_top_level_names_and_non_code_stay_open(path):
    assert sce.check([path]).allowed


@pytest.mark.parametrize("path", [
    "src/agent_friday/services/new_tool.py",
    "src/agent_friday/services/egress_gate_notes.py",
    "src/agent_friday/services/json_view.py",
    "src/agent_friday/services/hmac_helpers.py",
    "src/agent_friday/ui/json.py",  # inside the package: imported as agent_friday.ui.json, shadows nothing
])
def test_names_near_those_stay_open(path):
    assert sce.check([path]).allowed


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
        "src/agent_friday/services/desktop_grants.py", "src/agent_friday/cli.py",
        "*.pyd", "*.so", "*.pyc", "*__pycache__/*", "*.pth", "*sitecustomize.py", "*usercustomize.py",
    }
    assert len(sce.EXCLUDED) == 99
    assert sce.OWN_TESTS == ("tests/selfedit/test_*.py", "tests/selfedit/__init__.py")
