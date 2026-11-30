# ABOUTME: Checks every built-in runtime's start() accepts every keyword the manager passes.
# ABOUTME: AgentRuntime is runtime_checkable, which only checks method names, not signatures.
from __future__ import annotations

import inspect

import pytest

from coral.agent.registry import get_runtime, known_runtimes
from coral.agent.runtime import AgentRuntime

_PROTOCOL_PARAMS = [
    name for name in inspect.signature(AgentRuntime.start).parameters if name != "self"
]


@pytest.mark.parametrize("runtime_name", known_runtimes())
def test_builtin_runtime_start_accepts_protocol_parameters(runtime_name: str) -> None:
    params = inspect.signature(get_runtime(runtime_name).start).parameters

    missing = [name for name in _PROTOCOL_PARAMS if name not in params]

    assert not missing, f"{runtime_name}.start() is missing protocol parameters: {missing}"
