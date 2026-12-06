"""Invariants for the on-demand Jankurai report (.github/workflows/jankurai.yml).

The job is report-only and manual: it must never block a merge, never hold a
secret, never run on its own, and every third-party Action must be pinned to
a full commit SHA. These checks read the YAML; they run nothing.
"""
from pathlib import Path
import re

import yaml

WF = Path(__file__).resolve().parents[2] / ".github" / "workflows" / "jankurai.yml"


def _load():
    assert WF.exists(), f"missing {WF}"
    text = WF.read_text(encoding="utf-8")
    data = yaml.safe_load(text)
    # PyYAML reads the bare key `on` as True.
    triggers = data.get("on", data.get(True))
    return text, data, triggers


def test_runs_only_on_demand():
    # Dispatch 2026-12-06 06:55: on-demand only. No pull_request, push or
    # schedule trigger, so it costs no minutes unless someone runs it.
    _, _, triggers = _load()
    assert triggers == {"workflow_dispatch": None}


def test_least_privilege_and_no_secrets():
    text, data, _ = _load()
    assert data["permissions"] == {"contents": "read"}
    assert "secrets." not in text
    assert "GITHUB_TOKEN" not in text
    for job in data["jobs"].values():
        assert job.get("permissions", {"contents": "read"}) == {"contents": "read"}


def test_never_blocks():
    _, data, _ = _load()
    for job in data["jobs"].values():
        assert job.get("continue-on-error") is True
        assert job.get("timeout-minutes", 999) <= 20
        for step in job["steps"]:
            if "jankurai-action" in step.get("uses", ""):
                assert step["with"]["mode"] == "advisory"
                assert str(step["with"]["fail-under"]) == "0"


def test_every_action_pinned_by_full_sha_and_checkout_drops_credentials():
    _, data, _ = _load()
    for job in data["jobs"].values():
        for step in job["steps"]:
            uses = step.get("uses")
            if not uses:
                continue
            assert re.fullmatch(r"[\w.-]+/[\w.-]+@[0-9a-f]{40}", uses), uses
            if uses.startswith("actions/checkout@"):
                assert step["with"]["persist-credentials"] is False


def test_report_is_uploaded_even_when_audit_fails():
    _, data, _ = _load()
    steps = [s for j in data["jobs"].values() for s in j["steps"]]
    up = [s for s in steps if s.get("uses", "").startswith("actions/upload-artifact@")]
    assert up and up[0].get("if") == "always()"
