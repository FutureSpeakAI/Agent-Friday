"""A seat's host-side caches are bounded by the Arbiter, not by llama.cpp's defaults.

llama-server keeps a host-RAM prompt cache (`--cache-ram`, default 8192 MiB)
and, for hybrid and sliding-window models, per-slot context checkpoints
(`--ctx-checkpoints`, default 32). On Bonsai 2 27B each checkpoint is the
whole recurrent state, about 150 MiB, and a saved conversation of 25k tokens
is about 1 GiB. Left at the defaults, the seat's private commit climbs by up
to 8 GiB with use; at 6144 MiB Bonsai 2.5 grew from 10.1 to 14.7 GB overnight.
Every seat command carries explicit bounds, 1024 MiB of prompt cache on any
host; a model record may still declare its own.

A seat with every layer on the card loads its weights instead of mapping them
(`--load-mode none`): mapped, the file's pages stayed in its working set. A
seat that keeps layers or experts on the processor keeps the default, and a
loading mode the record names is left alone. The brain's window is 65,536.
"""
from __future__ import annotations

import subprocess

import pytest

from agent_friday.services import model_store
from agent_friday.services import residency_arbiter as ra


def _spawn_cmd(monkeypatch, tmp_path, record, n_cpu_moe=None):
    cmds = []

    class DeadProc:
        returncode = 1

        def __init__(self, cmd, **kw):
            cmds.append(list(cmd))

        def poll(self):
            return 1

        def terminate(self):
            pass

    monkeypatch.setattr(subprocess, "Popen", DeadProc)
    monkeypatch.setattr(ra, "runtime_dir", lambda: tmp_path)
    monkeypatch.setattr(model_store, "get", lambda mid: dict(record))
    be = ra.LlamaServerBackend(binary=tmp_path / "llama-server.exe")
    with pytest.raises(ra.TransitionError):
        be._spawn_once(tmp_path / "llama-server.exe", "bonsai2:27b", 131072,
                       gguf_path=tmp_path / "base.gguf", port=8199, n_cpu_moe=n_cpu_moe)
    return cmds[0]


def _flag(cmd, name):
    return [cmd[i + 1] for i, a in enumerate(cmd) if a == name]


def test_the_prompt_cache_is_bounded(monkeypatch, tmp_path):
    cmd = _spawn_cmd(monkeypatch, tmp_path, {})
    assert _flag(cmd, "--cache-ram") == ["1024"]


def test_context_checkpoints_are_bounded(monkeypatch, tmp_path):
    cmd = _spawn_cmd(monkeypatch, tmp_path, {})
    assert _flag(cmd, "--ctx-checkpoints") == ["4"]


def test_a_declared_bound_replaces_the_default(monkeypatch, tmp_path):
    cmd = _spawn_cmd(monkeypatch, tmp_path, {"serve_args": [
        "--cache-ram", "0", "--ctx-checkpoints", "2"]})
    assert _flag(cmd, "--cache-ram") == ["0"]
    assert _flag(cmd, "--ctx-checkpoints") == ["2"]


def test_a_seat_wholly_on_the_card_loads_its_weights(monkeypatch, tmp_path):
    cmd = _spawn_cmd(monkeypatch, tmp_path, {})
    assert _flag(cmd, "--load-mode") == ["none"]


def test_a_seat_that_keeps_layers_or_experts_on_the_processor_keeps_the_default(monkeypatch, tmp_path):
    for record, moe in (({"serve_args": ["-ngl", "20"]}, None), ({}, 12),
                        ({"serve_args": ["-ngl", "0"]}, None)):
        cmd = _spawn_cmd(monkeypatch, tmp_path, record, n_cpu_moe=moe)
        assert "--load-mode" not in cmd, (record, moe)


def test_a_loading_mode_the_record_names_is_left_alone(monkeypatch, tmp_path):
    for declared in (["--load-mode", "mmap"], ["--no-mmap"], ["--mlock"]):
        cmd = _spawn_cmd(monkeypatch, tmp_path, {"serve_args": declared})
        assert _flag(cmd, "--load-mode") == ([] if declared[0] != "--load-mode" else ["mmap"]), declared


def test_the_brain_and_tool_seats_are_served_at_65536():
    from agent_friday.services import residency_policy as rp
    assert rp.TOOL_SEAT_NUM_CTX == 65536
