# ABOUTME: Verifies CORAL can launch omp (oh-my-pi) subprocesses as agent runtimes.
# ABOUTME: Covers registration, command construction, resume, sandboxing, and session extraction.
from __future__ import annotations

import subprocess
from pathlib import Path

from coral.agent.builtin.omp import OmpRuntime, _extract_omp_session_id
from coral.agent.registry import default_command_for_runtime, default_model_for_runtime, get_runtime
from coral.sandbox.protocol import AgentSandboxSpec
from coral.workspace.worktree import setup_git_exclude


class FakeProcess:
    def __init__(self) -> None:
        self.pid = 4321
        # Report an already-exited process so AgentHandle.__del__ never
        # signals whatever real process owns this pid on the host.
        self.returncode: int | None = 0
        self.stdout = None
        self.stderr = None

    def poll(self) -> int | None:
        return self.returncode


def _start(monkeypatch, tmp_path: Path, **kwargs) -> tuple[list[str], dict, Path]:
    calls = []

    def fake_popen(cmd, **popen_kwargs):
        calls.append((cmd, popen_kwargs))
        return FakeProcess()

    monkeypatch.setattr("subprocess.Popen", fake_popen)
    worktree = tmp_path / "worktree"
    worktree.mkdir()
    (worktree / ".coral_agent_id").write_text("agent-1")
    OmpRuntime().start(worktree_path=worktree, coral_md_path=worktree / "AGENTS.md", **kwargs)
    cmd, popen_kwargs = calls[0]
    return cmd, popen_kwargs, worktree


def test_omp_runtime_is_registered() -> None:
    assert isinstance(get_runtime("omp"), OmpRuntime)
    assert isinstance(get_runtime("oh-my-pi"), OmpRuntime)
    assert default_model_for_runtime("omp") == "sonnet"
    assert default_command_for_runtime("omp") == "omp"


def test_extract_omp_session_id_returns_last_session_event(tmp_path: Path) -> None:
    log = tmp_path / "agent.log"
    log.write_text(
        '{"type":"coral","subtype":"prompt","session_id":"stale-coral-entry"}\n'
        '{"type":"session","id":"01a22a25-0000-7000-8000-000000000001"}\n'
        '{"type":"message_end","message":{"role":"assistant"}}\n'
        "not json\n"
        '{"type":"session","id":"01a22a25-0000-7000-8000-000000000002"}\n'
    )

    assert _extract_omp_session_id(log) == "01a22a25-0000-7000-8000-000000000002"
    assert _extract_omp_session_id(tmp_path / "missing.log") is None


def test_omp_runtime_start_builds_noninteractive_command(monkeypatch, tmp_path: Path) -> None:
    cmd, kwargs, worktree = _start(
        monkeypatch,
        tmp_path,
        model="opus",
        runtime_options={"model_reasoning_effort": "high", "profile": "coral"},
        prompt="Begin.",
    )

    assert cmd == [
        "omp",
        "--print",
        "--mode",
        "json",
        "--model",
        "opus",
        "--approval-mode",
        "yolo",
        "--no-tools",
        "--tools",
        "read,bash,edit,write,grep,find,glob,web_search",
        "--session-dir",
        str(worktree / ".omp" / "sessions"),
        "--thinking",
        "high",
        "--profile",
        "coral",
        "Begin.",
    ]
    assert kwargs["cwd"] == str(worktree)
    assert kwargs["start_new_session"] is True


def test_omp_runtime_start_honors_command_tools_and_extra_args(monkeypatch, tmp_path: Path) -> None:
    cmd, _, _ = _start(
        monkeypatch,
        tmp_path,
        runtime_options={
            "command": "/opt/bin/omp",
            "tools": ["read", "bash"],
            "extra_args": ["--max-cost", 20],
        },
        prompt="Begin.",
    )

    assert cmd[0] == "/opt/bin/omp"
    assert cmd[cmd.index("--tools") + 1] == "read,bash"
    assert cmd[-3:] == ["--max-cost", "20", "Begin."]


def test_omp_runtime_start_resumes_specific_session(monkeypatch, tmp_path: Path) -> None:
    cmd, _, _ = _start(
        monkeypatch,
        tmp_path,
        resume_session_id="01a22a25-0000-7000-8000-000000000002",
        prompt="Continue.",
    )

    assert cmd[cmd.index("--resume") + 1] == "01a22a25-0000-7000-8000-000000000002"
    assert cmd[-1] == "Continue."


def test_omp_runtime_start_runs_inside_sandbox(monkeypatch, tmp_path: Path) -> None:
    cmd, kwargs, _ = _start(
        monkeypatch,
        tmp_path,
        prompt="Begin.",
        sandbox=AgentSandboxSpec(
            command_prefix=["srt", "--settings", "settings.json", "--"],
            env={"SSL_CERT_FILE": "/tmp/ca.pem"},
        ),
    )

    assert cmd[:5] == ["srt", "--settings", "settings.json", "--", "omp"]
    assert kwargs["env"]["SSL_CERT_FILE"] == "/tmp/ca.pem"


def test_omp_shared_dir_is_git_excluded(tmp_path: Path) -> None:
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)

    setup_git_exclude(tmp_path)

    exclude = (tmp_path / ".git" / "info" / "exclude").read_text().splitlines()
    assert OmpRuntime().shared_dir_name + "/" in exclude
