"""Unit tests for the Google Antigravity CLI (`agy`) runtime."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

from coral.agent.builtin.antigravity import (
    AntigravityRuntime,
    _extract_antigravity_session_id,
)
from coral.agent.manager import _session_exists
from coral.agent.registry import (
    canonical_runtime_name,
    default_command_for_runtime,
    default_model_for_runtime,
    get_runtime,
)
from coral.agent.runtime import AgentRuntime
from coral.cli.agents import _RUNTIME_PING_CMD, _try_ping
from coral.grader.daemon import _append_eval_logs_hint
from coral.sandbox.protocol import AgentSandboxSpec
from coral.sandbox.srt import _runtime_home_paths
from coral.web.logs import parse_log_file
from coral.workspace.worktree import setup_antigravity_settings, setup_git_exclude


class _FakePopen:
    captured: list[dict[str, Any]] = []

    def __init__(self, cmd: list[str], **kwargs: Any) -> None:
        type(self).captured.append({"cmd": list(cmd), "kwargs": dict(kwargs)})
        self.pid = 4242
        self.returncode: int | None = 0
        self.stdout = None
        self.stderr = None

    def poll(self) -> int | None:
        return self.returncode


@pytest.fixture(autouse=True)
def _reset_fake_popen() -> None:
    _FakePopen.captured = []


def _make_worktree(tmp_path: Path, agent_id: str = "agent-1") -> Path:
    wt = tmp_path / agent_id
    wt.mkdir()
    (wt / ".coral_agent_id").write_text(agent_id, encoding="utf-8")
    return wt


# ---------------------------------------------------------------------------
# Registry and runtime conventions
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("name", ["antigravity", "agy", "google-antigravity"])
def test_registry_resolves_runtime_and_aliases(name: str) -> None:
    runtime = get_runtime(name)
    assert isinstance(runtime, AntigravityRuntime)
    assert isinstance(runtime, AgentRuntime)


def test_registry_defaults() -> None:
    assert default_model_for_runtime("antigravity") == "auto"
    assert default_model_for_runtime("agy") == "auto"
    assert default_command_for_runtime("antigravity") == "agy"
    assert default_command_for_runtime("agy") == "agy"


def test_runtime_conventions() -> None:
    runtime = AntigravityRuntime()
    assert runtime.instruction_filename == "AGENTS.md"
    assert runtime.shared_dir_name == ".agents"


# ---------------------------------------------------------------------------
# Session extraction
# ---------------------------------------------------------------------------


def test_extract_session_id_from_result_event(tmp_path: Path) -> None:
    log = tmp_path / "agent.log"
    log.write_text(
        '{"type":"coral","subtype":"prompt","session_id":"stale"}\n'
        '{"event":"init","conversation_id":"cid-1","init":{"cwd":"/tmp"}}\n'
        '{"event":"result","result":{"conversation_id":"cid-2","status":"SUCCESS"}}\n',
        encoding="utf-8",
    )
    assert _extract_antigravity_session_id(log) == "cid-2"


def test_extract_session_id_from_init_or_step_update(tmp_path: Path) -> None:
    log = tmp_path / "agent.log"
    log.write_text(
        '{"event":"init","conversation_id":"cid-init"}\n'
        '{"event":"step_update","step_update":{"conversation_id":"cid-step","state":"ACTIVE"}}\n',
        encoding="utf-8",
    )
    assert _extract_antigravity_session_id(log) == "cid-step"


def test_extract_session_id_ignores_error_result_and_coral_prompt(tmp_path: Path) -> None:
    log = tmp_path / "agent.log"
    log.write_text(
        '{"type":"coral","subtype":"prompt","session_id":"bad-id"}\n'
        '{"event":"result","result":{"conversation_id":"bad-id","status":"ERROR","error":"conversation \\"bad-id\\" not found"}}\n',
        encoding="utf-8",
    )
    assert _extract_antigravity_session_id(log) is None


def test_extract_session_id_skips_malformed_and_missing(tmp_path: Path) -> None:
    assert _extract_antigravity_session_id(tmp_path / "missing.log") is None
    log = tmp_path / "agent.log"
    log.write_text('not-json\n{"event":"init","conversation_id":"cid-7"}\nbad\n', encoding="utf-8")
    assert _extract_antigravity_session_id(log) == "cid-7"


# ---------------------------------------------------------------------------
# Exit classification
# ---------------------------------------------------------------------------


def test_classify_exit_clean_on_success_result(tmp_path: Path) -> None:
    log = tmp_path / "agent.log"
    log.write_text(
        '{"event":"result","result":{"conversation_id":"c1","status":"SUCCESS","response":"ok"}}\n',
        encoding="utf-8",
    )
    runtime = AntigravityRuntime()
    assert runtime.classify_exit(log, exit_code=0, uptime_seconds=3.0) == "clean"
    assert runtime.classify_exit(log, exit_code=1, uptime_seconds=300.0) == "no_result"


def test_classify_exit_no_result_when_marker_missing_or_error(tmp_path: Path) -> None:
    runtime = AntigravityRuntime()
    log = tmp_path / "agent.log"
    log.write_text('{"event":"init","conversation_id":"c1"}\n', encoding="utf-8")
    assert runtime.classify_exit(log, exit_code=0, uptime_seconds=500.0) == "no_result"

    log.write_text(
        '{"event":"result","result":{"status":"ERROR","error":"invalid model"}}\n',
        encoding="utf-8",
    )
    assert runtime.classify_exit(log, exit_code=1, uptime_seconds=500.0) == "no_result"


def test_classify_exit_session_error_on_missing_conversation(tmp_path: Path) -> None:
    log = tmp_path / "agent.log"
    log.write_text(
        '{"event":"result","result":{"conversation_id":"missing","status":"ERROR","error":"conversation \\"missing\\" not found"}}\n',
        encoding="utf-8",
    )
    runtime = AntigravityRuntime()
    assert runtime.classify_exit(log, exit_code=1, uptime_seconds=1.0) == "session_error"


# ---------------------------------------------------------------------------
# Spawn argv, options, sandbox, and env
# ---------------------------------------------------------------------------


def test_start_builds_baseline_argv(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setattr(subprocess, "Popen", _FakePopen)
    wt = _make_worktree(tmp_path)

    handle = AntigravityRuntime().start(
        worktree_path=wt,
        coral_md_path=wt / "AGENTS.md",
        model="auto",
        log_dir=tmp_path / "logs",
        prompt="hello world",
    )

    assert handle.agent_id == "agent-1"
    call = _FakePopen.captured[0]
    assert call["cmd"] == [
        "agy",
        "-p",
        "hello world",
        "--output-format",
        "stream-json",
        "--dangerously-skip-permissions",
    ]
    assert call["kwargs"]["cwd"] == str(wt)


def test_start_includes_model_resume_and_worktree_settings(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setattr(subprocess, "Popen", _FakePopen)
    wt = _make_worktree(tmp_path)
    settings_file = wt / ".agents" / "settings.json"
    settings_file.parent.mkdir(parents=True)
    settings_file.write_text('{"permissions":{"deny":["command(git)"]}}\n', encoding="utf-8")

    AntigravityRuntime().start(
        worktree_path=wt,
        coral_md_path=wt / "AGENTS.md",
        model="gemini-4-neon-xhigh",
        log_dir=tmp_path / "logs",
        resume_session_id="conv-123",
    )

    cmd = _FakePopen.captured[0]["cmd"]
    assert cmd[cmd.index("-p") + 1].startswith("Session resumed")
    assert cmd[cmd.index("--model") + 1] == "gemini-4-neon-xhigh"
    assert cmd[cmd.index("--settings") + 1] == str(settings_file)
    assert cmd[cmd.index("--conversation") + 1] == "conv-123"


def test_start_honors_runtime_options_and_ignores_unknown(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setattr(subprocess, "Popen", _FakePopen)
    wt = _make_worktree(tmp_path)

    with caplog.at_level("WARNING"):
        AntigravityRuntime().start(
            worktree_path=wt,
            coral_md_path=wt / "AGENTS.md",
            log_dir=tmp_path / "logs",
            prompt="run",
            runtime_options={
                "command": "/usr/local/bin/agy",
                "effort": "high",
                "mode": "auto",
                "agent": "reviewer",
                "add_dirs": ["/extra/a", "/extra/b"],
                "sandbox": True,
                "no_server": True,
                "disable_slash_commands": True,
                "print_timeout": "15m",
                "settings": "/tmp/custom.json",
                "mounts": {"a": "b"},
                "role_file": "role.md",
                "bogus_flag": True,
            },
        )

    cmd = _FakePopen.captured[0]["cmd"]
    assert cmd[0] == "/usr/local/bin/agy"
    assert cmd[cmd.index("--effort") + 1] == "high"
    assert cmd[cmd.index("--mode") + 1] == "auto"
    assert cmd[cmd.index("--agent") + 1] == "reviewer"
    assert cmd[cmd.index("--print-timeout") + 1] == "15m"
    assert cmd[cmd.index("--settings") + 1] == "/tmp/custom.json"
    assert "--sandbox" in cmd
    assert "--no-server" in cmd
    assert "--disable-slash-commands" in cmd
    assert [cmd[i + 1] for i, v in enumerate(cmd) if v == "--add-dir"] == ["/extra/a", "/extra/b"]
    warnings = [r.message for r in caplog.records]
    assert any("bogus_flag" in m for m in warnings)
    assert not any("mounts" in m or "role_file" in m for m in warnings)


def test_start_supports_model_reasoning_effort_alias(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setattr(subprocess, "Popen", _FakePopen)
    wt = _make_worktree(tmp_path)

    AntigravityRuntime().start(
        worktree_path=wt,
        coral_md_path=wt / "AGENTS.md",
        log_dir=tmp_path / "logs",
        prompt="run",
        runtime_options={"model_reasoning_effort": "xhigh"},
    )

    cmd = _FakePopen.captured[0]["cmd"]
    assert cmd[cmd.index("--effort") + 1] == "xhigh"


def test_start_applies_sandbox_user_venv_and_utf8_log(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setattr(subprocess, "Popen", _FakePopen)
    monkeypatch.setattr(sys, "platform", "win32")
    wt = _make_worktree(tmp_path)
    sandbox = AgentSandboxSpec(
        command_prefix=["srt", "--settings", "/tmp/srt.json", "--"],
        env={"SANDBOX_FLAG": "1"},
    )

    handle = AntigravityRuntime().start(
        worktree_path=wt,
        coral_md_path=wt / "AGENTS.md",
        log_dir=tmp_path / "logs",
        prompt="run",
        sandbox=sandbox,
        run_as_user={"uid": 1000, "gid": 1000, "home": "/home/agent", "name": "agent"},
    )

    call = _FakePopen.captured[0]
    assert call["cmd"][:5] == ["srt", "--settings", "/tmp/srt.json", "--", "agy"]
    assert call["kwargs"]["user"] == 1000
    assert call["kwargs"]["group"] == 1000
    env = call["kwargs"]["env"]
    assert env["SANDBOX_FLAG"] == "1"
    assert env["HOME"] == "/home/agent"
    assert env["PATH"].split(os.pathsep)[0] == str(wt / ".venv" / "Scripts")
    assert handle._log_file is not None
    assert handle._log_file.encoding.lower().replace("-", "") == "utf8"  # type: ignore[attr-defined]
    assert handle._log_file.errors == "replace"  # type: ignore[attr-defined]


# ---------------------------------------------------------------------------
# Workspace settings, git exclude, srt sandbox, grader hints, and doctor ping
# ---------------------------------------------------------------------------


def test_setup_antigravity_settings_writes_deny_rules(tmp_path: Path) -> None:
    wt = tmp_path / "wt"
    wt.mkdir()
    coral_dir = tmp_path / ".coral"
    (coral_dir / "private").mkdir(parents=True)

    setup_antigravity_settings(
        wt,
        coral_dir=coral_dir,
        research=True,
        gateway_url="http://localhost:4000",
        gateway_api_key="sk-test",
    )
    data = json.loads((wt / ".agents" / "settings.json").read_text(encoding="utf-8"))
    deny = data["permissions"]["deny"]
    assert "command(git)" in deny
    assert f"read_file({(coral_dir / 'private').resolve()})" in deny
    assert "read_url(*)" not in deny

    setup_antigravity_settings(wt, coral_dir=coral_dir, research=False)
    data = json.loads((wt / ".agents" / "settings.json").read_text(encoding="utf-8"))
    assert {"read_url(*)", "execute_url(*)", "download_url(*)"} <= set(data["permissions"]["deny"])


def test_integration_hooks_cover_antigravity(tmp_path: Path) -> None:
    subprocess.run(["git", "init", "-q"], cwd=tmp_path, check=True)
    setup_git_exclude(tmp_path)
    exclude = (tmp_path / ".git" / "info" / "exclude").read_text(encoding="utf-8")
    assert ".agents/" in exclude

    hint = _append_eval_logs_hint("", "abc123", "antigravity")
    assert ".agents/eval_logs/abc123/" in hint

    assert str(Path.home() / ".gemini") in _runtime_home_paths(".agents")

    ping = _RUNTIME_PING_CMD["antigravity"]
    assert ping("agy", "auto") == ["agy", "-p", "Reply with just the word: ok"]
    assert ping("agy", "gemini-4-neon-xhigh") == [
        "agy",
        "-p",
        "Reply with just the word: ok",
        "--model",
        "gemini-4-neon-xhigh",
    ]


def test_try_ping_resolves_antigravity_aliases(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: list[list[str]] = []

    def fake_run(argv: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[str]:
        seen.append(argv)
        return subprocess.CompletedProcess(argv, 0, stdout="ok\n", stderr="")

    monkeypatch.setattr(subprocess, "run", fake_run)
    assert canonical_runtime_name("agy") == "antigravity"
    ok, detail = _try_ping("agy", "agy", "auto", 30)
    assert ok is True
    assert "'ok'" in detail
    assert seen == [["agy", "-p", "Reply with just the word: ok"]]


def test_session_exists_finds_antigravity_conversations(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    assert _session_exists("conv-abc") is False

    conv_db = tmp_path / ".gemini" / "antigravity-cli" / "conversations" / "conv-abc.db"
    conv_db.parent.mkdir(parents=True)
    conv_db.write_bytes(b"")
    assert _session_exists("conv-abc") is True


def test_web_log_parser_reads_antigravity_stream_json(tmp_path: Path) -> None:
    log = tmp_path / "agent-1.0.log"
    log.write_text(
        '{"event":"init","conversation_id":"c1","init":{"model":"gemini-4-hydrogen-low","tools":["run_command"]}}\n'
        '{"event":"step_update","step_update":{"step_index":1,"state":"ACTIVE","step_type":"agent_response","text_delta":"Hel"}}\n'
        '{"event":"step_update","step_update":{"step_index":1,"state":"DONE","step_type":"agent_response","text_delta":"lo","usage":{"input_tokens":100,"output_tokens":10,"cache_read_tokens":50}}}\n'
        '{"event":"step_update","step_update":{"step_index":2,"state":"DONE","step_type":"tool","tool_name":"run_command","tool_info":{"name":"run_command","parameters":{"CommandLine":"coral eval -m test"},"output":"ok"}}}\n'
        '{"event":"result","result":{"conversation_id":"c1","status":"SUCCESS","response":"Hello","duration_seconds":2.5,"num_turns":1,"usage":{"input_tokens":100,"output_tokens":10}}}\n',
        encoding="utf-8",
    )
    turns, _offset, meta = parse_log_file(log)
    entries = [e for t in turns for e in t.entries]
    assert [e.type for e in entries] == ["system", "text", "tool_call", "tool_result", "result"]
    assert entries[1].content == "Hello"
    assert entries[2].details["input_summary"] == "coral eval -m test"
    assert meta is not None
    assert meta.session_id == "c1"
    assert meta.duration_ms == 2500
    assert meta.num_turns == 1
