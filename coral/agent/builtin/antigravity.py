"""Google Antigravity CLI (``agy``) subprocess lifecycle."""

from __future__ import annotations

import json
import logging
import os
import subprocess
import sys
import threading
from collections import deque
from pathlib import Path
from typing import IO, Any

from coral.agent.process import open_agent_stderr_for_log_dir
from coral.agent.runtime import (
    AgentHandle,
    apply_run_as_user,
    apply_sandbox,
    apply_sandbox_env,
    write_coral_log_entry,
)
from coral.sandbox.protocol import AgentSandboxSpec
from coral.venv_paths import venv_bin_dir
from coral.workspace.repo import _clean_env

logger = logging.getLogger(__name__)

_ANTIGRAVITY_RUNTIME_OPTION_KEYS = {
    "command",
    "effort",
    "model_reasoning_effort",
    "mode",
    "agent",
    "add_dirs",
    "sandbox",
    "no_server",
    "settings",
    "disable_slash_commands",
    "print_timeout",
    # Manager-consumed keys passed through runtime_options.
    "mounts",
    "role_file",
}


def _extract_antigravity_session_id(log_path: Path) -> str | None:
    """Extract conversation_id from an Antigravity stream-json log.

    Scans from the end, skipping CORAL's synthetic prompt line and ERROR result
    events so a missing-conversation failure falls back to a fresh session.
    """
    try:
        lines = log_path.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError as e:
        logger.debug(f"Failed to read Antigravity log {log_path}: {e}")
        return None

    for raw in reversed(lines):
        line = raw.strip()
        if not line:
            continue
        try:
            data = json.loads(line)
        except json.JSONDecodeError:
            continue
        if not isinstance(data, dict) or data.get("type") == "coral":
            continue

        event = data.get("event")
        if event == "result":
            res = data.get("result")
            if isinstance(res, dict) and str(res.get("status") or "").upper() != "ERROR":
                cid = res.get("conversation_id")
                if isinstance(cid, str) and cid:
                    return cid
            continue
        if event == "step_update":
            step = data.get("step_update")
            if isinstance(step, dict):
                cid = step.get("conversation_id")
                if isinstance(cid, str) and cid:
                    return cid
        cid = data.get("conversation_id") or data.get("session_id")
        if isinstance(cid, str) and cid:
            return cid
    return None


def _parse_terminal_result(log_path: Path) -> dict[str, Any] | None:
    """Return the final ``result`` payload from an Antigravity stream-json log."""
    if not log_path.exists():
        return None
    try:
        tail: deque[str] = deque(maxlen=64)
        with open(log_path, encoding="utf-8", errors="replace") as f:
            for line in f:
                tail.append(line)
    except OSError:
        return None

    for raw in reversed(tail):
        line = raw.strip()
        if not line:
            continue
        try:
            data = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(data, dict) and data.get("event") == "result":
            res = data.get("result")
            if isinstance(res, dict):
                return res
    return None


class AntigravityRuntime:
    """Spawn and manage Google Antigravity CLI (``agy``) agent subprocesses."""

    @property
    def instruction_filename(self) -> str:
        return "AGENTS.md"

    @property
    def shared_dir_name(self) -> str:
        return ".agents"

    def extract_session_id(self, log_path: Path) -> str | None:
        return _extract_antigravity_session_id(log_path)

    def classify_exit(
        self,
        log_path: Path,
        exit_code: int | None,
        uptime_seconds: float | None,
        min_clean_runtime_seconds: int = 60,
    ) -> str:
        """Classify an Antigravity exit from its terminal stream-json result."""
        result = _parse_terminal_result(log_path)
        if result is not None:
            status = str(result.get("status") or "").upper()
            error = str(result.get("error") or "").lower()
            if exit_code == 0 and status == "SUCCESS":
                return "clean"
            if "conversation" in error and "not found" in error:
                return "session_error"
        return "no_result"

    def start(
        self,
        worktree_path: Path,
        coral_md_path: Path,
        model: str = "auto",
        runtime_options: dict[str, Any] | None = None,
        max_turns: int = 0,
        log_dir: Path | None = None,
        verbose: bool = False,
        resume_session_id: str | None = None,
        prompt: str | None = None,
        prompt_source: str | None = None,
        task_name: str | None = None,
        task_description: str | None = None,
        # Antigravity authenticates via `agy login` (Google Account / Cloud
        # project) and does not route through OpenAI/Anthropic base-URL env
        # vars. Accept gateway kwargs to keep the uniform runtime signature.
        gateway_url: str | None = None,
        gateway_api_key: str | None = None,
        run_as_user: dict[str, Any] | None = None,
        sandbox: AgentSandboxSpec | None = None,
    ) -> AgentHandle:
        """Start an Antigravity CLI agent in the given worktree."""
        agent_id_file = worktree_path / ".coral_agent_id"
        agent_id = (
            agent_id_file.read_text(encoding="utf-8").strip()
            if agent_id_file.exists()
            else "unknown"
        )

        if log_dir is None:
            log_dir = worktree_path / ".agents" / "logs"
        log_dir.mkdir(parents=True, exist_ok=True)

        log_idx = len(list(log_dir.glob(f"{agent_id}*.log")))
        log_path = log_dir / f"{agent_id}.{log_idx}.log"

        if prompt is None:
            if resume_session_id:
                prompt = "Session resumed. Continue evolving your solutions where you left off. There is no user in the loop — make decisions, run evals, accumulate knowledge, and iterate without waiting for input."
                logger.info(f"Resuming agent {agent_id} session {resume_session_id}")
            else:
                prompt = "Begin working on your task and iterating on the seed solution. There is no user in the loop — make decisions, run evals, accumulate knowledge, and iterate without waiting for input."

        opts = runtime_options or {}
        for key in opts:
            if key not in _ANTIGRAVITY_RUNTIME_OPTION_KEYS:
                logger.warning(f"Ignoring unsupported antigravity runtime option: {key}")

        binary = str(opts.get("command") or "agy")
        cmd: list[str] = [
            binary,
            "-p",
            prompt,
            "--output-format",
            "stream-json",
            "--dangerously-skip-permissions",
        ]

        if model and model != "auto":
            cmd.extend(["--model", model])

        effort = opts.get("effort")
        if effort is None:
            effort = opts.get("model_reasoning_effort")
        if effort:
            cmd.extend(["--effort", str(effort)])

        if opts.get("mode"):
            cmd.extend(["--mode", str(opts["mode"])])

        if opts.get("agent"):
            cmd.extend(["--agent", str(opts["agent"])])

        if opts.get("print_timeout"):
            cmd.extend(["--print-timeout", str(opts["print_timeout"])])

        if opts.get("sandbox"):
            cmd.append("--sandbox")

        if opts.get("no_server"):
            cmd.append("--no-server")

        if opts.get("disable_slash_commands"):
            cmd.append("--disable-slash-commands")

        settings = opts.get("settings")
        if settings:
            cmd.extend(["--settings", str(settings)])
        else:
            default_settings = worktree_path / ".agents" / "settings.json"
            if default_settings.is_file():
                cmd.extend(["--settings", str(default_settings)])

        for extra_dir in opts.get("add_dirs") or []:
            cmd.extend(["--add-dir", str(extra_dir)])

        if resume_session_id:
            cmd.extend(["--conversation", resume_session_id])

        cmd = apply_sandbox(cmd, sandbox)

        logger.info(f"Starting Antigravity agent {agent_id} in {worktree_path}")
        logger.info(f"Command: {' '.join(cmd)}")

        agent_env = _clean_env()
        worktree_venv = str(worktree_path / ".venv")
        agent_env["UV_PROJECT_ENVIRONMENT"] = worktree_venv
        agent_env["VIRTUAL_ENV"] = worktree_venv
        venv_bin = str(venv_bin_dir(worktree_path / ".venv"))
        agent_env["PATH"] = venv_bin + os.pathsep + agent_env.get("PATH", "")

        apply_sandbox_env(agent_env, sandbox)
        user_kwargs = apply_run_as_user(agent_env, run_as_user)

        log_file = open(log_path, "w", buffering=1, encoding="utf-8", errors="replace")

        err_path: Path | None = None
        err_file: Any = None
        stderr_target: Any = subprocess.STDOUT
        opened = open_agent_stderr_for_log_dir(log_dir, agent_id)
        if opened is not None:
            err_path, err_file = opened
            stderr_target = err_file

        write_coral_log_entry(
            log_file,
            prompt=prompt,
            source=prompt_source or ("restart" if resume_session_id else "start"),
            agent_id=agent_id,
            session_id=resume_session_id,
            task_name=task_name,
            task_description=task_description,
        )

        if verbose:
            process: subprocess.Popen[bytes] = subprocess.Popen(
                cmd,
                cwd=str(worktree_path),
                stdout=subprocess.PIPE,
                stderr=stderr_target,
                start_new_session=True,
                env=agent_env,
                **user_kwargs,
            )

            def _tee_output(proc: subprocess.Popen[bytes], log_f: IO[str], agent: str) -> None:
                try:
                    if proc.stdout is None:
                        return
                    for line in iter(proc.stdout.readline, b""):
                        decoded = line.decode("utf-8", errors="replace")
                        sys.stdout.write(f"[{agent}] {decoded}")
                        sys.stdout.flush()
                        log_f.write(decoded)
                        log_f.flush()
                except Exception as e:
                    logger.error(f"Tee thread error: {e}")
                finally:
                    log_f.close()
                    if proc.stdout:
                        try:
                            proc.stdout.close()
                        except Exception:
                            pass

            threading.Thread(
                target=_tee_output,
                args=(process, log_file, agent_id),
                daemon=True,
            ).start()
            log_file_ref: IO[str] | None = None
        else:
            process = subprocess.Popen(
                cmd,
                cwd=str(worktree_path),
                stdout=log_file,
                stderr=stderr_target,
                start_new_session=True,
                env=agent_env,
                **user_kwargs,
            )
            log_file_ref = log_file

        logger.info(f"Antigravity agent {agent_id} started with PID {process.pid}")

        return AgentHandle(
            agent_id=agent_id,
            process=process,
            worktree_path=worktree_path,
            log_path=log_path,
            session_id=resume_session_id,
            _log_file=log_file_ref,
            err_file=err_file,
            err_path=err_path,
        )
