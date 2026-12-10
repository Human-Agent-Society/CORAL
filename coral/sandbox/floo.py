"""Hosted sandbox provider: Floo sandboxes (``floo``).

Floo (https://getfloo.com) runs isolated code-execution sandboxes through
its API, published as the ``floo-sandbox`` Python SDK on PyPI. Unlike the
built-in ``srt`` provider, which contains the agent on the manager's own
machine, this provider runs each agent's runtime command in a remote Floo
sandbox:

- :meth:`FlooSandbox.prepare_agent` returns a launch spec whose
  ``command_prefix`` is this module itself, run as
  ``python -m coral.sandbox.floo --worktree <path> --``. Per the protocol
  contract for remote backends (see :mod:`coral.sandbox.protocol`), that
  local shim is what makes a remote sandbox behave like a local process.
- The shim creates one Floo sandbox per agent launch, syncs the agent's
  worktree into it (``/workspace``, excluding ``.git``), runs the runtime
  command there with :meth:`floo_sandbox.Sandbox.exec`, relays its stdout
  and stderr, syncs changed files back to the worktree, and propagates
  the command's exit code. The sandbox is terminated when the command
  ends, so a restart/resume gets a fresh sandbox built from the current
  worktree — the worktree on the manager stays the source of truth.

Configuration is the Floo counterpart of the other providers' patterns:
the API key comes from the ``FLOO_KEY`` environment variable (the SDK's
native ``FLOO_API_KEY`` is accepted as a fallback, and ``FLOO_KEY`` is
bridged to it for the SDK). ``agents.sandbox.network`` maps onto the
sandbox's outbound policy: ``"open"`` leaves outbound traffic
unrestricted, ``"allowlist"`` passes ``agents.sandbox.allowed_domains``
to the sandbox as its outbound domain allowlist.

The SDK is an optional dependency (``uv sync --extra floo`` or
``pip install floo-sandbox``); this module imports it lazily, so merely
listing or validating providers never requires it — the check belongs in
:meth:`FlooSandbox.validate`, exactly as the protocol prescribes.
"""

from __future__ import annotations

import importlib.util
import logging
import os
import sys
from pathlib import Path
from typing import TYPE_CHECKING

from coral.config import AgentConfig, SandboxConfig
from coral.sandbox.protocol import AgentSandboxContext, AgentSandboxSpec

if TYPE_CHECKING:
    import floo_sandbox

logger = logging.getLogger(__name__)

_INSTALL_HINT = "pip install floo-sandbox (or: uv sync --extra floo)"

# The Floo app every CORAL sandbox is created on (created on first use).
_FLOO_APP_NAME = "coral"

# Remote directory the agent's worktree is synced into and run from.
_REMOTE_WORKDIR = "/workspace"

# Per-launch sandbox lifetime. A launch is one runtime command; restarts
# build a fresh sandbox from the worktree, so this only bounds a single
# agent session, not the whole run.
_SANDBOX_TIMEOUT_SECONDS = 6 * 3600


class FlooSandbox:
    """Floo-backed :class:`coral.sandbox.protocol.SandboxProvider`."""

    def __init__(self, cfg: SandboxConfig) -> None:
        self.cfg = cfg

    def validate(self, agents: AgentConfig) -> None:
        """Fail fast on a missing SDK, a missing API key, or a config
        conflict — before any run state is created."""
        if agents.isolate_user:
            raise RuntimeError(
                "agents.sandbox.provider='floo' cannot be combined with "
                "agents.isolate_user (set implicitly by run.session=docker). "
                "The Floo shim must read the agent worktree host-side to sync "
                "it into the sandbox — use one or the other."
            )
        if importlib.util.find_spec("floo_sandbox") is None:
            raise RuntimeError(
                "agents.sandbox.provider='floo' but the floo-sandbox SDK is "
                f"not installed. Install it with: {_INSTALL_HINT}"
            )
        if not _api_key():
            raise RuntimeError(
                "agents.sandbox.provider='floo' but no Floo API key is set. "
                "Set FLOO_KEY (or FLOO_API_KEY) in the manager's environment "
                "to a Floo API key from https://getfloo.com."
            )

    def start(self) -> None:
        """No run-level resources: sandboxes are created per agent launch
        by the shim and terminated when that launch's command ends."""

    def stop(self) -> None:
        """Nothing to tear down — see :meth:`start`."""

    def prepare_agent(self, ctx: AgentSandboxContext) -> AgentSandboxSpec:
        """Return the shim launch spec for one agent.

        The API key travels in the spec's ``env`` (never the prefix —
        argv is visible in ``ps``), alongside the network policy the shim
        applies when it creates the sandbox.
        """
        env = {
            "CORAL_FLOO_NETWORK": self.cfg.network,
            "CORAL_FLOO_ALLOWED_DOMAINS": ",".join(self.cfg.allowed_domains),
        }
        key = _api_key()
        if key:
            env["FLOO_KEY"] = key
        return AgentSandboxSpec(
            command_prefix=[
                sys.executable,
                "-m",
                "coral.sandbox.floo",
                "--worktree",
                str(ctx.worktree_path),
                "--",
            ],
            env=env,
        )


def _api_key() -> str | None:
    """The configured Floo API key: ``FLOO_KEY`` first, then the SDK's
    native ``FLOO_API_KEY``."""
    return os.environ.get("FLOO_KEY") or os.environ.get("FLOO_API_KEY") or None


def _network_kwargs() -> dict[str, object]:
    """Map the shim's network env (set by :meth:`FlooSandbox.prepare_agent`)
    onto ``Sandbox.create`` outbound-policy arguments."""
    if os.environ.get("CORAL_FLOO_NETWORK") == "allowlist":
        domains = [
            d.strip()
            for d in os.environ.get("CORAL_FLOO_ALLOWED_DOMAINS", "").split(",")
            if d.strip()
        ]
        return {"outbound_domain_allowlist": domains}
    return {}


def _sync_up(sandbox: floo_sandbox.Sandbox, worktree: Path) -> None:
    """Copy the worktree into the sandbox, one file at a time.

    ``.git`` is skipped: in a worktree it is a host-side pointer file, and
    version control stays the manager's job (checkpoints are taken from
    the synced-back worktree, as with any other provider).
    """
    for path in sorted(worktree.rglob("*")):
        rel = path.relative_to(worktree)
        if ".git" in rel.parts or not path.is_file() or path.is_symlink():
            continue
        sandbox.filesystem.write_bytes(path.read_bytes(), f"{_REMOTE_WORKDIR}/{rel.as_posix()}")


def _sync_down(sandbox: floo_sandbox.Sandbox, worktree: Path) -> None:
    """Copy the sandbox's ``/workspace`` back into the worktree."""
    pending = [_REMOTE_WORKDIR]
    while pending:
        remote_dir = pending.pop()
        for info in sandbox.filesystem.list_files(remote_dir):
            if info.is_dir():
                pending.append(info.path)
            elif info.is_file():
                rel = Path(info.path).relative_to(_REMOTE_WORKDIR)
                sandbox.filesystem.copy_to_local(info.path, worktree / rel)


def _run_shim(worktree: Path, command: list[str]) -> int:
    """Create a Floo sandbox, run ``command`` in it, return its exit code."""
    key = _api_key()
    if key and not os.environ.get("FLOO_API_KEY"):
        # The SDK reads FLOO_API_KEY; bridge CORAL's FLOO_KEY spelling.
        os.environ["FLOO_API_KEY"] = key

    import floo_sandbox

    app = floo_sandbox.App.lookup(_FLOO_APP_NAME, create_if_missing=True)
    sandbox = floo_sandbox.Sandbox.create(
        app=app,
        timeout=_SANDBOX_TIMEOUT_SECONDS,
        **_network_kwargs(),  # type: ignore[arg-type]
    )
    try:
        _sync_up(sandbox, worktree)
        process = sandbox.exec(*command, workdir=_REMOTE_WORKDIR)
        sys.stdout.write(process.stdout.read())
        sys.stdout.flush()
        stderr = process.stderr.read()
        if stderr:
            sys.stderr.write(stderr)
            sys.stderr.flush()
        return process.wait()
    finally:
        try:
            _sync_down(sandbox, worktree)
        except Exception:  # noqa: BLE001 — never mask the command's exit code
            logger.exception("Floo sandbox: syncing the worktree back failed")
        sandbox.terminate()


def main(argv: list[str] | None = None) -> int:
    """Shim entrypoint: ``python -m coral.sandbox.floo --worktree P -- CMD...``."""
    args = list(sys.argv[1:] if argv is None else argv)
    if "--" not in args:
        print("usage: python -m coral.sandbox.floo --worktree PATH -- COMMAND...", file=sys.stderr)
        return 2
    sep = args.index("--")
    shim_args, command = args[:sep], args[sep + 1 :]
    worktree: Path | None = None
    i = 0
    while i < len(shim_args):
        if shim_args[i] == "--worktree" and i + 1 < len(shim_args):
            worktree = Path(shim_args[i + 1])
            i += 2
        else:
            print(f"unknown shim argument: {shim_args[i]}", file=sys.stderr)
            return 2
    if worktree is None or not command:
        print("usage: python -m coral.sandbox.floo --worktree PATH -- COMMAND...", file=sys.stderr)
        return 2
    return _run_shim(worktree, command)


if __name__ == "__main__":
    raise SystemExit(main())
