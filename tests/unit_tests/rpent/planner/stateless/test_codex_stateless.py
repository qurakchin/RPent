# Copyright 2026 The RPent Authors.
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     https://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

"""Unit tests for stateless Codex planner config and ephemeral turn driver."""

from __future__ import annotations

import asyncio
import base64
import logging
import threading
from collections.abc import AsyncIterator, Callable
from dataclasses import dataclass
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import openai_codex
import pytest
from openai_codex import JsonRpcError, TransportClosedError

import rpent.planner.stateless.codex_driver as codex_driver
from rpent.dashboard.events import NullDashboardEventSink
from rpent.planner.base import PlannerResult
from rpent.planner.codex import CodexPlanner
from rpent.planner.stateless.codex_driver import (
    build_stateless_codex_config,
    run_stateless_codex,
)
from rpent.planner.stateless.policy_tools import StatelessCodePolicyTools
from rpent.tools import Toolkit, ToolResult, common
from rpent.tools import tool as declare_tool
from rpent.tools.toolkit import current_tool_operation

PNG_BYTES = b"\x89PNG\r\n\x1a\nfake-codex-png"
SYSTEM_PROMPT = "You are a stateless Codex robot planner."
TASK_PROMPT = "Stack the blue block."


@dataclass
class _FakeStepRecord:
    step_idx: int
    blob: dict[str, Any]
    artifacts: tuple[str, ...] = ("cam_wrist.png",)

    def to_blob(self) -> dict[str, Any]:
        return dict(self.blob)


class _FakeEnvState:
    def __init__(self, *, include_image: bool = True) -> None:
        self._records: list[_FakeStepRecord] = []
        self._images: dict[tuple[int, str], bytes] = {}
        self.push_observation({"step": 0, "arm": "idle"}, include_image)

    def push_observation(
        self, blob: dict[str, Any], include_image: bool = True
    ) -> None:
        step_idx = len(self._records)
        artifacts = ("cam_wrist.png",) if include_image else ()
        self._records.append(
            _FakeStepRecord(step_idx=step_idx, blob=blob, artifacts=artifacts)
        )
        if include_image:
            self._images[(step_idx, "cam_wrist.png")] = PNG_BYTES

    def get_task(self) -> Any:
        return None

    def latest_record(self) -> _FakeStepRecord | None:
        return self._records[-1] if self._records else None

    def load_bytes(self, name: str, *, step: int) -> bytes:
        key = (step, name)
        if key not in self._images:
            raise FileNotFoundError(name)
        return self._images[key]


class _FakeRobotToolkit(Toolkit):
    def __init__(self, state: _FakeEnvState | None = None) -> None:
        super().__init__(
            dashboard_events=NullDashboardEventSink(),
            memory=SimpleNamespace(),
            state=state,
        )

    def _register_common_tools(self) -> None:
        self.add_tool(common.CommonTools.finish.with_handler(self.finish))
        observe_decl = declare_tool(name="observe", readonly=True)(self.observe)
        self.add_tool(observe_decl.with_handler(self.observe))

    def observe(self) -> ToolResult:
        return ToolResult(data={"arm": "ready"})

    def finish(self, status: str, summary: str) -> ToolResult:
        return ToolResult(data={"_finish": True, "status": status, "summary": summary})


class _OperatorRobotToolkit(_FakeRobotToolkit):
    """A robot that gates motion and finish on operator answers."""

    def _register_common_tools(self) -> None:
        super()._register_common_tools()
        self.add_tool(
            declare_tool(name="request_operator_verdict")(self.request_operator_verdict)
        )

    def request_operator_verdict(self, reason: str) -> ToolResult:
        return ToolResult(data={"verdict": "success", "reason": reason})


class _FakeCodeSession:
    def __init__(
        self,
        policy_tools: StatelessCodePolicyTools,
        state: _FakeEnvState,
    ) -> None:
        self._policy_tools = policy_tools
        self._state = state
        self.cell = 0
        self.namespace_epoch = 0

    def execute(self, code: str, *, timeout_s: float) -> dict[str, Any]:
        del timeout_s
        self.cell += 1
        stdout = ""
        if "robo.observe()" in code:
            self._policy_tools._dispatch("observe", {})
            self._state.push_observation({"step": self.cell, "arm": "moved"})
            stdout = f"observed step {self.cell}\n"
        elif "robo.finish(" in code:
            self._policy_tools._dispatch(
                "finish", {"status": "success", "summary": "block stacked"}
            )
            stdout = "finished\n"
        else:
            stdout = f"cell {self.cell} ok\n"
        return {
            "cell": self.cell,
            "namespace_epoch": self.namespace_epoch,
            "stdout": stdout,
            "stderr": "",
            "exception": None,
            "interrupted": False,
            "timed_out": False,
            "namespace_reset": False,
        }

    def cancel(self) -> None:
        return None

    def close(self) -> None:
        return None

    def resume(self) -> None:
        return None


class _StoppableCodeSession(_FakeCodeSession):
    """A session that honours the real contract of an interrupted CodeSession."""

    def __init__(
        self,
        policy_tools: StatelessCodePolicyTools,
        state: _FakeEnvState,
    ) -> None:
        super().__init__(policy_tools, state)
        self.stopped = True
        self.resumed = 0

    def execute(self, code: str, *, timeout_s: float) -> dict[str, Any]:
        if self.stopped:
            raise RuntimeError("Code session was interrupted; resume it first")
        return super().execute(code, timeout_s=timeout_s)

    def resume(self) -> None:
        self.stopped = False
        self.resumed += 1


def _make_stateless_toolkit(
    tmp_path: Path, *, include_image: bool = True
) -> tuple[StatelessCodePolicyTools, _FakeEnvState]:
    state = _FakeEnvState(include_image=include_image)
    robot = _FakeRobotToolkit(state=state)
    policy_tools = StatelessCodePolicyTools(
        robot,
        output_dir=tmp_path,
        include_images=include_image,
    )
    fake_session = _FakeCodeSession(policy_tools, state)
    policy_tools._session = fake_session  # type: ignore[assignment]
    return policy_tools, state


def _make_stopped_toolkit(
    tmp_path: Path,
) -> tuple[StatelessCodePolicyTools, _StoppableCodeSession]:
    """Build a toolkit in the state an external robot stop leaves behind."""
    state = _FakeEnvState(include_image=False)
    robot = _FakeRobotToolkit(state=state)
    policy_tools = StatelessCodePolicyTools(
        robot,
        output_dir=tmp_path,
        include_images=False,
    )
    session = _StoppableCodeSession(policy_tools, state)
    policy_tools._session = session  # type: ignore[assignment]
    policy_tools._stop = "external"
    return policy_tools, session


def _make_operator_toolkit(tmp_path: Path) -> StatelessCodePolicyTools:
    state = _FakeEnvState(include_image=False)
    robot = _OperatorRobotToolkit(state=state)
    policy_tools = StatelessCodePolicyTools(
        robot,
        output_dir=tmp_path,
        include_images=False,
    )
    policy_tools._session = _FakeCodeSession(policy_tools, state)  # type: ignore[assignment]
    return policy_tools


class _FakeMcpServer:
    instances: list[_FakeMcpServer] = []

    def __init__(self, toolkit: Any) -> None:
        self.toolkit = toolkit
        self.started = False
        self.stopped = False
        self.instances.append(self)

    def start(self) -> str:
        self.started = True
        return "http://127.0.0.1:0/mcp/"

    def stop(self) -> None:
        self.stopped = True


class _ScriptedTurn:
    def __init__(
        self,
        stream_factory: Callable[[], AsyncIterator[dict[str, Any]]],
        *,
        interrupt_error: Exception | None = None,
        interrupt_delay_s: float | None = None,
    ) -> None:
        self._stream_factory = stream_factory
        self._interrupt_error = interrupt_error
        self._interrupt_delay_s = interrupt_delay_s
        self.interrupt_calls = 0

    def stream(self) -> AsyncIterator[dict[str, Any]]:
        return self._stream_factory()

    async def interrupt(self) -> None:
        self.interrupt_calls += 1
        if self._interrupt_delay_s is not None:
            await asyncio.sleep(self._interrupt_delay_s)
        if self._interrupt_error is not None:
            raise self._interrupt_error


class _ScriptedThread:
    def __init__(
        self,
        handler: Callable[[list[Any], dict[str, Any]], _ScriptedTurn],
    ) -> None:
        self._handler = handler
        self.turns: list[tuple[list[Any], dict[str, Any], _ScriptedTurn]] = []

    async def turn(self, inputs: list[Any], **options: Any) -> _ScriptedTurn:
        scripted = self._handler(inputs, options)
        self.turns.append((inputs, options, scripted))
        return scripted


def _unscripted_turn(
    turn_num: int, inputs: list[Any], turn_opts: dict[str, Any]
) -> _ScriptedTurn:
    """Fail any turn a test did not script, so no test depends on another."""
    del turn_num, inputs, turn_opts
    pytest.fail("no turn handler was scripted for this test")


class _ScriptedCodex:
    instances: list[_ScriptedCodex] = []
    turn_handler: Callable[[int, list[Any], dict[str, Any]], _ScriptedTurn] = (
        staticmethod(_unscripted_turn)
    )
    thread_starts: list[dict[str, Any]] = []
    turn_counter: int = 0

    def __init__(self, config: Any) -> None:
        self.config = config
        self.closed = False
        self.instances.append(self)

    async def thread_start(self, **options: Any) -> _ScriptedThread:
        self.thread_starts.append(options)

        def _make_turn(inputs: list[Any], turn_opts: dict[str, Any]) -> _ScriptedTurn:
            type(self).turn_counter += 1
            return type(self).turn_handler(type(self).turn_counter, inputs, turn_opts)

        return _ScriptedThread(_make_turn)

    async def close(self) -> None:
        self.closed = True


@pytest.fixture(autouse=True)
def _reset_fakes(monkeypatch: pytest.MonkeyPatch) -> None:
    _FakeMcpServer.instances.clear()
    _ScriptedCodex.instances.clear()
    _ScriptedCodex.thread_starts.clear()
    _ScriptedCodex.turn_counter = 0
    monkeypatch.setattr(_ScriptedCodex, "turn_handler", staticmethod(_unscripted_turn))
    monkeypatch.setattr("rpent.tools.toolkit.substitute", lambda value: value)
    monkeypatch.setattr(codex_driver, "HttpMcpServer", _FakeMcpServer)
    monkeypatch.setattr(codex_driver.openai_codex, "AsyncCodex", _ScriptedCodex)
    monkeypatch.setattr(codex_driver, "_RETRY_BACKOFFS_S", (0.0, 0.0))


def _token_usage_event(
    *, inp: int, cached: int = 0, out: int = 10, reasoning: int = 0
) -> dict[str, Any]:
    return {
        "method": "thread/tokenUsage/updated",
        "payload": {
            "token_usage": {
                "total": {
                    "input_tokens": inp,
                    "cached_input_tokens": cached,
                    "output_tokens": out,
                    "reasoning_output_tokens": reasoning,
                }
            }
        },
    }


def _mcp_python_completed_event(code: str) -> dict[str, Any]:
    return {
        "method": "item/completed",
        "payload": {
            "item": {
                "type": "mcpToolCall",
                "tool": "mcp__rpent__python",
                "arguments": {"code": code},
                "status": "completed",
                "result": {"content": [{"type": "text", "text": "{}"}]},
            }
        },
    }


def _turn_completed_event(status: str = "completed") -> dict[str, Any]:
    return {
        "method": "turn/completed",
        "payload": {"turn": {"status": status}},
    }


def test_build_stateless_codex_config_overrides(tmp_path: Path) -> None:
    """Verify timeout scaling, MCP python restriction, disabled features, no catalog."""
    cfg_short = build_stateless_codex_config(
        mcp_url="http://127.0.0.1:9999/mcp/",
        base_url="https://example.invalid/v1",
        api_key="secret-key",
        cwd=str(tmp_path),
        code_timeout_s=30.0,
    )
    overrides_short = set(cfg_short.config_overrides)

    # Minimum tool timeout is 180s when code_timeout_s + 60 < 180.
    assert "mcp_servers.rpent.tool_timeout_sec=180" in overrides_short
    assert 'mcp_servers.rpent.enabled_tools=["python"]' in overrides_short
    assert 'mcp_servers.rpent.default_tools_approval_mode="approve"' in overrides_short
    assert "mcp_servers.rpent.required=true" in overrides_short

    # Disabled client-side features and host skill discovery.
    assert "features.skip_host_skill_discovery=true" in overrides_short
    for feature in (
        "shell_tool",
        "unified_exec",
        "apps",
        "plugins",
        "multi_agent",
        "hooks",
        "browser_use",
        "computer_use",
        "image_generation",
        "code_mode",
        "skill_search",
        "view_image",
    ):
        assert f"features.{feature}=false" in overrides_short
    assert 'web_search="disabled"' in overrides_short
    assert "memories.use_memories=false" in overrides_short
    assert "memories.generate_memories=false" in overrides_short

    # No model_catalog_json pinning.
    assert not any("model_catalog_json" in item for item in cfg_short.config_overrides)

    # Larger code_timeout_s scales tool_timeout_sec as int(code_timeout_s) + 60.
    cfg_long = build_stateless_codex_config(
        mcp_url="http://127.0.0.1:9999/mcp/",
        base_url=None,
        api_key=None,
        cwd=str(tmp_path),
        code_timeout_s=240.0,
    )
    assert "mcp_servers.rpent.tool_timeout_sec=300" in cfg_long.config_overrides


def test_codex_stateless_ephemeral_threads_images_interrupt_and_usage(
    tmp_path: Path,
) -> None:
    """Verify ephemeral thread_start, Text+Image inputs, interrupt, finish & usage."""
    policy_tools, _ = _make_stateless_toolkit(tmp_path, include_image=True)
    recorded_inputs: list[list[Any]] = []
    recorded_turns: list[_ScriptedTurn] = []

    def handle_turn(
        turn_num: int, inputs: list[Any], turn_opts: dict[str, Any]
    ) -> _ScriptedTurn:
        del turn_opts
        recorded_inputs.append(list(inputs))
        if turn_num == 1:
            code = "robo.observe()"

            async def stream_turn_1() -> AsyncIterator[dict[str, Any]]:
                policy_tools.execute_tool("python", {"code": code})
                yield _token_usage_event(inp=100, cached=20, out=15, reasoning=5)
                yield _mcp_python_completed_event(code)
                yield _turn_completed_event("interrupted")

            turn = _ScriptedTurn(stream_turn_1)
        else:
            code = "robo.finish(status='success', summary='done')"

            async def stream_turn_2() -> AsyncIterator[dict[str, Any]]:
                policy_tools.execute_tool("python", {"code": code})
                yield _token_usage_event(inp=140, cached=30, out=25, reasoning=7)
                yield _mcp_python_completed_event(code)
                yield _turn_completed_event("completed")

            # Also verify "no active turn to interrupt" JsonRpcError is ignored.
            turn = _ScriptedTurn(
                stream_turn_2,
                interrupt_error=JsonRpcError(-32600, "no active turn to interrupt"),
            )
        recorded_turns.append(turn)
        return turn

    _ScriptedCodex.turn_handler = staticmethod(handle_turn)

    planner = CodexPlanner(
        output_dir=str(tmp_path),
        repo_root=tmp_path,
        dashboard_events=NullDashboardEventSink(),
        model="fake-codex",
        stateless=True,
        no_images=False,
    )
    result = planner.solve(
        system_prompt=SYSTEM_PROMPT,
        user_message=TASK_PROMPT,
        toolkit=policy_tools,
        max_turns=5,
    )

    assert result.stop_reason == "completed"
    assert result.error is None
    assert result.finish_result == {
        "_finish": True,
        "status": "success",
        "summary": "block stacked",
    }

    # Every turn opens an ephemeral thread with separated base_instructions.
    assert len(_ScriptedCodex.thread_starts) == 2
    for opts in _ScriptedCodex.thread_starts:
        assert opts["ephemeral"] is True
        assert opts["base_instructions"] == SYSTEM_PROMPT
        assert opts["developer_instructions"] == ""

    # Each turn receives TextInput + base64 PNG ImageInput.
    expected_url = (
        f"data:image/png;base64,{base64.b64encode(PNG_BYTES).decode('ascii')}"
    )
    for turn_inputs in recorded_inputs:
        assert len(turn_inputs) == 2
        assert isinstance(turn_inputs[0], openai_codex.TextInput)
        assert isinstance(turn_inputs[1], openai_codex.ImageInput)
        assert turn_inputs[1].url == expected_url

    # Turn 2 prompt includes Turn 1's execution history.
    assert "## Execution History" in recorded_inputs[1][0].text
    assert "robo.observe()" in recorded_inputs[1][0].text
    assert "observed step 1" in recorded_inputs[1][0].text

    # interrupt() called once per python mcpToolCall completion.
    assert [t.interrupt_calls for t in recorded_turns] == [1, 1]

    # Cumulative token usage summed across ephemeral threads.
    assert result.stats["usage_observed"] is True
    assert result.stats["total_input_tokens"] == 240
    assert result.stats["total_cached_input_tokens"] == 50
    assert result.stats["total_output_tokens"] == 40
    assert result.stats["total_reasoning_output_tokens"] == 12
    assert result.stats["turns_used"] == 2


def test_codex_stateless_no_images_omits_image_inputs(tmp_path: Path) -> None:
    """When no_images=True, turn_inputs contains only TextInput."""
    policy_tools, _ = _make_stateless_toolkit(tmp_path, include_image=True)
    recorded_inputs: list[list[Any]] = []

    def handle_turn(
        turn_num: int, inputs: list[Any], turn_opts: dict[str, Any]
    ) -> _ScriptedTurn:
        del turn_num, turn_opts
        recorded_inputs.append(list(inputs))
        code = "robo.finish(status='success', summary='done')"

        async def stream() -> AsyncIterator[dict[str, Any]]:
            policy_tools.execute_tool("python", {"code": code})
            yield _mcp_python_completed_event(code)
            yield _turn_completed_event("interrupted")

        return _ScriptedTurn(stream)

    _ScriptedCodex.turn_handler = staticmethod(handle_turn)

    planner = CodexPlanner(
        output_dir=str(tmp_path),
        repo_root=tmp_path,
        dashboard_events=NullDashboardEventSink(),
        model="fake-codex",
        stateless=True,
        no_images=True,
    )
    result = planner.solve(
        system_prompt=SYSTEM_PROMPT,
        user_message=TASK_PROMPT,
        toolkit=policy_tools,
        max_turns=3,
    )

    assert result.stop_reason == "completed"
    assert len(recorded_inputs) == 1
    assert len(recorded_inputs[0]) == 1
    assert isinstance(recorded_inputs[0][0], openai_codex.TextInput)


def test_codex_stateless_transient_pre_cell_error_retries_and_recreates_codex(
    tmp_path: Path,
) -> None:
    """Transient TransportClosedError with cells_in_turn==0 retries up to 2 times."""
    policy_tools, _ = _make_stateless_toolkit(tmp_path, include_image=False)

    def handle_turn(
        turn_num: int, inputs: list[Any], turn_opts: dict[str, Any]
    ) -> _ScriptedTurn:
        del inputs, turn_opts
        if turn_num <= 2:

            async def fail_stream() -> AsyncIterator[dict[str, Any]]:
                raise TransportClosedError(f"transport dropped #{turn_num}")
                yield {}  # pragma: no cover

            return _ScriptedTurn(fail_stream)

        code = "robo.finish(status='success', summary='recovered')"

        async def ok_stream() -> AsyncIterator[dict[str, Any]]:
            policy_tools.execute_tool("python", {"code": code})
            yield _token_usage_event(inp=50, out=10)
            yield _mcp_python_completed_event(code)
            yield _turn_completed_event("interrupted")

        return _ScriptedTurn(ok_stream)

    _ScriptedCodex.turn_handler = staticmethod(handle_turn)

    planner = CodexPlanner(
        output_dir=str(tmp_path),
        repo_root=tmp_path,
        dashboard_events=NullDashboardEventSink(),
        model="fake-codex",
        stateless=True,
        no_images=True,
    )
    result = planner.solve(
        system_prompt=SYSTEM_PROMPT,
        user_message=TASK_PROMPT,
        toolkit=policy_tools,
        max_turns=3,
    )

    assert result.stop_reason == "completed"
    assert result.error is None
    assert result.finish_result is not None
    # Two failed attempts closed & recreated AsyncCodex, third succeeded.
    assert len(_ScriptedCodex.instances) == 3
    assert _ScriptedCodex.instances[0].closed is True
    assert _ScriptedCodex.instances[1].closed is True
    assert _ScriptedCodex.instances[2].closed is True
    assert result.stats["turns_used"] == 1


@pytest.mark.asyncio
async def test_codex_stateless_no_code_notes_and_retry_limit(
    tmp_path: Path,
) -> None:
    """No-code assistant text is recorded in HistoryStore and stops at retry limit."""
    policy_tools, _ = _make_stateless_toolkit(tmp_path, include_image=False)
    seen_prompts: list[str] = []

    def handle_turn(
        turn_num: int, inputs: list[Any], turn_opts: dict[str, Any]
    ) -> _ScriptedTurn:
        del turn_opts
        seen_prompts.append(inputs[0].text)

        async def plain_text_stream() -> AsyncIterator[dict[str, Any]]:
            yield {
                "method": "item/completed",
                "payload": {
                    "item": {
                        "type": "agentMessage",
                        "text": f"planning step {turn_num} without python",
                    }
                },
            }
            yield _turn_completed_event("completed")

        return _ScriptedTurn(plain_text_stream)

    _ScriptedCodex.turn_handler = staticmethod(handle_turn)

    result = await run_stateless_codex(
        system_prompt=SYSTEM_PROMPT,
        user_message=TASK_PROMPT,
        toolkit=policy_tools,
        max_turns=10,
        output_dir=tmp_path,
        dashboard_events=NullDashboardEventSink(),
        thread_options={"cwd": str(tmp_path), "model": "fake-codex"},
        turn_options={"cwd": str(tmp_path), "model": "fake-codex"},
        no_images=True,
        max_no_code_retries=2,
    )

    # max_no_code_retries=2 -> stops on the 3rd consecutive no-code turn, with a
    # terminal reason that a successful finish never uses.
    assert result.stop_reason == "no_code_budget"
    # A budget stop must be distinguishable from a successful run downstream.
    assert result.stop_info == {"reason": "no_code_budget", "category": "budget"}
    assert result.finish_result is None
    # turns_used counts admitted RPent tool calls, not turns.
    assert result.stats["turns_used"] == 0
    assert len(seen_prompts) == 3
    assert "### Turn 1 — Assistant Note" in seen_prompts[1]
    assert "planning step 1 without python" in seen_prompts[1]
    assert "### Turn 2 — Assistant Note" in seen_prompts[2]
    assert "planning step 2 without python" in seen_prompts[2]


@pytest.mark.asyncio
async def test_codex_stateless_rejects_bare_toolkit(tmp_path: Path) -> None:
    """A toolkit that is not already a StatelessCodePolicyTools is rejected."""
    robot = _FakeRobotToolkit(state=_FakeEnvState(include_image=False))

    with pytest.raises(TypeError, match="StatelessCodePolicyTools"):
        await run_stateless_codex(
            system_prompt=SYSTEM_PROMPT,
            user_message=TASK_PROMPT,
            toolkit=robot,
            max_turns=1,
            output_dir=tmp_path,
            dashboard_events=NullDashboardEventSink(),
            thread_options={"cwd": str(tmp_path), "model": "fake-codex"},
            turn_options={"cwd": str(tmp_path), "model": "fake-codex"},
            no_images=True,
        )

    assert _FakeMcpServer.instances == []


@pytest.mark.asyncio
async def test_codex_stateless_rejects_unreachable_operator_tools(
    tmp_path: Path,
) -> None:
    """Operator tools are hidden from stateless codex, so the run must not start."""
    policy_tools = _make_operator_toolkit(tmp_path)

    with pytest.raises(ValueError, match="request_operator_verdict"):
        await run_stateless_codex(
            system_prompt=SYSTEM_PROMPT,
            user_message=TASK_PROMPT,
            toolkit=policy_tools,
            max_turns=1,
            output_dir=tmp_path,
            dashboard_events=NullDashboardEventSink(),
            thread_options={"cwd": str(tmp_path), "model": "fake-codex"},
            turn_options={"cwd": str(tmp_path), "model": "fake-codex"},
            no_images=True,
        )

    assert _FakeMcpServer.instances == []
    assert _ScriptedCodex.instances == []


def test_codex_planner_rejects_unreachable_operator_tools(tmp_path: Path) -> None:
    """The planner entry point refuses the same toolkit before opening a turn."""
    policy_tools = _make_operator_toolkit(tmp_path)
    planner = CodexPlanner(
        output_dir=str(tmp_path),
        repo_root=tmp_path,
        dashboard_events=NullDashboardEventSink(),
        model="fake-codex",
        stateless=True,
        no_images=True,
    )

    with pytest.raises(ValueError, match="operator tools"):
        planner.solve(
            system_prompt=SYSTEM_PROMPT,
            user_message=TASK_PROMPT,
            toolkit=policy_tools,
            max_turns=2,
        )

    assert _ScriptedCodex.instances == []


@pytest.mark.asyncio
async def test_codex_stateless_stream_drop_after_cell_continues_next_turn(
    tmp_path: Path,
) -> None:
    """A stream that dies after the cell ran ends the turn, not the run."""
    policy_tools, _ = _make_stateless_toolkit(tmp_path, include_image=False)

    def handle_turn(
        turn_num: int, inputs: list[Any], turn_opts: dict[str, Any]
    ) -> _ScriptedTurn:
        del inputs, turn_opts
        if turn_num == 1:

            async def dropped_stream() -> AsyncIterator[dict[str, Any]]:
                policy_tools.execute_tool("python", {"code": "robo.observe()"})
                yield _mcp_python_completed_event("robo.observe()")
                raise TransportClosedError("transport dropped after the cell")
                yield {}  # pragma: no cover

            return _ScriptedTurn(dropped_stream)

        code = "robo.finish(status='success', summary='done')"

        async def finish_stream() -> AsyncIterator[dict[str, Any]]:
            policy_tools.execute_tool("python", {"code": code})
            yield _mcp_python_completed_event(code)
            yield _turn_completed_event("interrupted")

        return _ScriptedTurn(finish_stream)

    _ScriptedCodex.turn_handler = staticmethod(handle_turn)

    result = await run_stateless_codex(
        system_prompt=SYSTEM_PROMPT,
        user_message=TASK_PROMPT,
        toolkit=policy_tools,
        max_turns=5,
        output_dir=tmp_path,
        dashboard_events=NullDashboardEventSink(),
        thread_options={"cwd": str(tmp_path), "model": "fake-codex"},
        turn_options={"cwd": str(tmp_path), "model": "fake-codex"},
        no_images=True,
    )

    assert result.stop_reason == "completed"
    assert result.error is None
    assert result.finish_result is not None
    assert result.stats["turns_used"] == 2


@pytest.mark.asyncio
async def test_codex_stateless_installs_tool_budget(tmp_path: Path) -> None:
    """--max-turns bounds RPent tool calls in codex stateless runs too."""
    policy_tools, _ = _make_stateless_toolkit(tmp_path, include_image=False)

    def handle_turn(
        turn_num: int, inputs: list[Any], turn_opts: dict[str, Any]
    ) -> _ScriptedTurn:
        del turn_num, inputs, turn_opts
        code = "robo.finish(status='success', summary='done')"

        async def stream() -> AsyncIterator[dict[str, Any]]:
            policy_tools.execute_tool("python", {"code": code})
            yield _mcp_python_completed_event(code)
            yield _turn_completed_event("interrupted")

        return _ScriptedTurn(stream)

    _ScriptedCodex.turn_handler = staticmethod(handle_turn)

    result = await run_stateless_codex(
        system_prompt=SYSTEM_PROMPT,
        user_message=TASK_PROMPT,
        toolkit=policy_tools,
        max_turns=1,
        output_dir=tmp_path,
        dashboard_events=NullDashboardEventSink(),
        thread_options={"cwd": str(tmp_path), "model": "fake-codex"},
        turn_options={"cwd": str(tmp_path), "model": "fake-codex"},
        no_images=True,
    )

    assert result.stop_reason == "completed"
    assert policy_tools.tool_calls_used == 1
    assert policy_tools.tool_limit_reached is True


def test_codex_stateless_rejects_dashboard_interaction(tmp_path: Path) -> None:
    """Stateless codex has no interaction port and must refuse one up front."""
    policy_tools, _ = _make_stateless_toolkit(tmp_path, include_image=False)
    planner = CodexPlanner(
        output_dir=str(tmp_path),
        repo_root=tmp_path,
        dashboard_events=NullDashboardEventSink(),
        model="fake-codex",
        stateless=True,
    )

    with pytest.raises(ValueError, match="no interaction port"):
        planner.solve(
            system_prompt=SYSTEM_PROMPT,
            user_message=TASK_PROMPT,
            toolkit=policy_tools,
            max_turns=2,
            dashboard_interaction=SimpleNamespace(),
        )


def test_codex_stateless_unacknowledged_interrupt_does_not_end_the_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A missing interrupt acknowledgement must not be reported as a run timeout."""
    policy_tools, _ = _make_stateless_toolkit(tmp_path, include_image=False)
    monkeypatch.setattr(codex_driver, "_INTERRUPT_TIMEOUT_S", 0.01)

    def handle_turn(
        turn_num: int, inputs: list[Any], turn_opts: dict[str, Any]
    ) -> _ScriptedTurn:
        del turn_num, inputs, turn_opts
        code = "robo.finish(status='success', summary='done')"

        async def stream() -> AsyncIterator[dict[str, Any]]:
            policy_tools.execute_tool("python", {"code": code})
            yield _mcp_python_completed_event(code)
            yield _turn_completed_event("interrupted")

        return _ScriptedTurn(stream, interrupt_delay_s=5.0)

    _ScriptedCodex.turn_handler = staticmethod(handle_turn)

    planner = CodexPlanner(
        output_dir=str(tmp_path),
        repo_root=tmp_path,
        dashboard_events=NullDashboardEventSink(),
        model="fake-codex",
        stateless=True,
        no_images=True,
    )
    result = planner.solve(
        system_prompt=SYSTEM_PROMPT,
        user_message=TASK_PROMPT,
        toolkit=policy_tools,
        max_turns=3,
    )

    assert result.stop_reason == "completed"
    assert result.error is None
    assert result.finish_result is not None


def test_disabled_host_skills_override_survives_symlink_cycle(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A self-referential skill directory terminates the host skill scan."""
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("CODEX_HOME", str(tmp_path / "codex"))
    skills = tmp_path / "project" / ".agents" / "skills" / "alpha"
    skills.mkdir(parents=True)
    (skills / "SKILL.md").write_text("---\nname: alpha\n---\n", encoding="utf-8")
    (skills / "loop").symlink_to(skills, target_is_directory=True)

    cfg = build_stateless_codex_config(
        mcp_url="http://127.0.0.1:9999/mcp/",
        base_url=None,
        api_key=None,
        cwd=str(tmp_path / "project"),
    )

    override = next(
        item for item in cfg.config_overrides if item.startswith("skills.config=")
    )
    assert "alpha" in override
    assert "enabled = false" in override


def test_codex_stateless_turn_error_after_cell_continues_next_turn(
    tmp_path: Path,
) -> None:
    """A turn that failed after its cell ran is complete; the run keeps going."""
    policy_tools, _ = _make_stateless_toolkit(tmp_path, include_image=False)

    def handle_turn(
        turn_num: int, inputs: list[Any], turn_opts: dict[str, Any]
    ) -> _ScriptedTurn:
        del inputs, turn_opts
        if turn_num == 1:
            code = "x = 1"

            async def failed_stream() -> AsyncIterator[dict[str, Any]]:
                policy_tools.execute_tool("python", {"code": code})
                yield _mcp_python_completed_event(code)
                yield {
                    "method": "turn/completed",
                    "payload": {
                        "turn": {
                            "status": "failed",
                            "error": {"message": "turn failed after the cell"},
                        }
                    },
                }

            return _ScriptedTurn(failed_stream)

        code = "robo.finish(status='success', summary='done')"

        async def finish_stream() -> AsyncIterator[dict[str, Any]]:
            policy_tools.execute_tool("python", {"code": code})
            yield _mcp_python_completed_event(code)
            yield _turn_completed_event("interrupted")

        return _ScriptedTurn(finish_stream)

    _ScriptedCodex.turn_handler = staticmethod(handle_turn)

    planner = CodexPlanner(
        output_dir=str(tmp_path),
        repo_root=tmp_path,
        dashboard_events=NullDashboardEventSink(),
        model="fake-codex",
        stateless=True,
        no_images=True,
    )
    result = planner.solve(
        system_prompt=SYSTEM_PROMPT,
        user_message=TASK_PROMPT,
        toolkit=policy_tools,
        max_turns=4,
    )

    assert result.stop_reason == "completed"
    assert result.error is None
    assert result.finish_result is not None
    assert result.stats["turns_used"] == 2


def test_codex_stateless_resumes_an_external_stop_before_each_turn(
    tmp_path: Path,
) -> None:
    """An external robot stop must not wedge every later stateless turn."""
    policy_tools, session = _make_stopped_toolkit(tmp_path)

    def handle_turn(
        turn_num: int, inputs: list[Any], turn_opts: dict[str, Any]
    ) -> _ScriptedTurn:
        del turn_num, inputs, turn_opts
        code = "robo.finish(status='success', summary='done')"

        async def stream() -> AsyncIterator[dict[str, Any]]:
            policy_tools.execute_tool("python", {"code": code})
            yield _mcp_python_completed_event(code)
            yield _turn_completed_event("interrupted")

        return _ScriptedTurn(stream)

    _ScriptedCodex.turn_handler = staticmethod(handle_turn)

    planner = CodexPlanner(
        output_dir=str(tmp_path),
        repo_root=tmp_path,
        dashboard_events=NullDashboardEventSink(),
        model="fake-codex",
        stateless=True,
        no_images=True,
    )
    result = planner.solve(
        system_prompt=SYSTEM_PROMPT,
        user_message=TASK_PROMPT,
        toolkit=policy_tools,
        max_turns=3,
    )

    assert session.resumed == 1
    assert result.stop_reason == "completed"
    assert result.error is None
    assert result.finish_result is not None


class _WarningRecorder(logging.Handler):
    """Collect warning messages emitted on one logger."""

    def __init__(self) -> None:
        super().__init__(level=logging.WARNING)
        self.messages: list[str] = []

    def emit(self, record: logging.LogRecord) -> None:
        self.messages.append(record.getMessage())


@pytest.mark.asyncio
async def test_codex_stateless_warns_once_without_context_window(
    tmp_path: Path,
) -> None:
    """The unbounded-prompt warning is logged once, not once per turn."""
    policy_tools, _ = _make_stateless_toolkit(tmp_path, include_image=False)

    def handle_turn(
        turn_num: int, inputs: list[Any], turn_opts: dict[str, Any]
    ) -> _ScriptedTurn:
        del inputs, turn_opts
        if turn_num == 1:
            code = "robo.observe()"

            async def observe_stream() -> AsyncIterator[dict[str, Any]]:
                policy_tools.execute_tool("python", {"code": code})
                yield _mcp_python_completed_event(code)
                yield _turn_completed_event("interrupted")

            return _ScriptedTurn(observe_stream)

        code = "robo.finish(status='success', summary='done')"

        async def finish_stream() -> AsyncIterator[dict[str, Any]]:
            policy_tools.execute_tool("python", {"code": code})
            yield _mcp_python_completed_event(code)
            yield _turn_completed_event("interrupted")

        return _ScriptedTurn(finish_stream)

    _ScriptedCodex.turn_handler = staticmethod(handle_turn)

    recorder = _WarningRecorder()
    codex_driver.logger.addHandler(recorder)
    try:
        result = await run_stateless_codex(
            system_prompt=SYSTEM_PROMPT,
            user_message=TASK_PROMPT,
            toolkit=policy_tools,
            max_turns=4,
            output_dir=tmp_path,
            dashboard_events=NullDashboardEventSink(),
            thread_options={"cwd": str(tmp_path), "model": "fake-codex"},
            turn_options={"cwd": str(tmp_path), "model": "fake-codex"},
            no_images=True,
        )
    finally:
        codex_driver.logger.removeHandler(recorder)

    assert result.stop_reason == "completed"
    assert result.stats["turns_used"] == 2
    warnings = [
        message for message in recorder.messages if "--context-window" in message
    ]
    assert len(warnings) == 1


@pytest.mark.asyncio
async def test_codex_stateless_failed_cancellation_keeps_the_planner_result(
    tmp_path: Path,
) -> None:
    """A robot cancellation that failed ends the run with evidence, not a raise."""
    policy_tools, _ = _make_stopped_toolkit(tmp_path)
    policy_tools._cancel_error = RuntimeError("robot refused to stop")

    _ScriptedCodex.turn_handler = staticmethod(
        lambda turn_num, inputs, turn_opts: pytest.fail("no turn may start")
    )

    result = await run_stateless_codex(
        system_prompt=SYSTEM_PROMPT,
        user_message=TASK_PROMPT,
        toolkit=policy_tools,
        max_turns=3,
        output_dir=tmp_path,
        dashboard_events=NullDashboardEventSink(),
        thread_options={"cwd": str(tmp_path), "model": "fake-codex"},
        turn_options={"cwd": str(tmp_path), "model": "fake-codex"},
        no_images=True,
    )

    assert result.stop_reason == "planner_error"
    assert result.error is not None
    assert "Robot cancellation failed" in result.error
    # No turn started, so no RPent tool call was admitted.
    assert result.stats["turns_used"] == 0
    assert _ScriptedCodex.instances == []


@pytest.mark.asyncio
async def test_codex_stateless_resume_drain_cannot_outlast_the_deadline(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A robot call the drain still waits for cannot hang the run past its deadline."""
    policy_tools, _ = _make_stateless_toolkit(tmp_path, include_image=False)
    drained = threading.Event()

    def blocked_wait(timeout: float | None = None) -> None:
        # The drain can never finish here, so it has to give up at the bound
        # the driver passes instead of waiting for a release that never comes.
        assert timeout is not None
        drained.set()
        raise TimeoutError("tool calls are still active or pending")

    monkeypatch.setattr(policy_tools, "wait_for_calls", blocked_wait)
    monkeypatch.setattr(
        _ScriptedCodex,
        "turn_handler",
        staticmethod(
            lambda turn_num, inputs, turn_opts: pytest.fail("no turn may start")
        ),
    )

    result = await run_stateless_codex(
        system_prompt=SYSTEM_PROMPT,
        user_message=TASK_PROMPT,
        toolkit=policy_tools,
        max_turns=3,
        output_dir=tmp_path,
        dashboard_events=NullDashboardEventSink(),
        thread_options={"cwd": str(tmp_path), "model": "fake-codex"},
        turn_options={"cwd": str(tmp_path), "model": "fake-codex"},
        no_images=True,
        timeout_s=0.2,
    )

    assert result.stop_reason == "timeout"
    assert result.error is not None
    assert "timed out" in result.error
    # The run reports its deadline instead of waiting out the blocked drain,
    # and the drain has already ended by the time the driver returns.
    assert drained.is_set()
    assert result.stats["elapsed_s"] < 0.8


@pytest.mark.asyncio
async def test_codex_stateless_finish_survives_a_deadline_while_draining(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A turn that finished before its stream stalled is not a run timeout."""
    policy_tools, _ = _make_stateless_toolkit(tmp_path, include_image=False)
    monkeypatch.setattr(codex_driver, "_INTERRUPT_TIMEOUT_S", 0.01)

    def handle_turn(
        turn_num: int, inputs: list[Any], turn_opts: dict[str, Any]
    ) -> _ScriptedTurn:
        del turn_num, inputs, turn_opts
        code = "robo.finish(status='success', summary='done')"

        async def stalled_stream() -> AsyncIterator[dict[str, Any]]:
            policy_tools.execute_tool("python", {"code": code})
            yield _mcp_python_completed_event(code)
            await asyncio.sleep(5)
            yield _turn_completed_event("interrupted")  # pragma: no cover

        return _ScriptedTurn(stalled_stream, interrupt_delay_s=5.0)

    _ScriptedCodex.turn_handler = staticmethod(handle_turn)

    result = await run_stateless_codex(
        system_prompt=SYSTEM_PROMPT,
        user_message=TASK_PROMPT,
        toolkit=policy_tools,
        max_turns=2,
        output_dir=tmp_path,
        dashboard_events=NullDashboardEventSink(),
        thread_options={"cwd": str(tmp_path), "model": "fake-codex"},
        turn_options={"cwd": str(tmp_path), "model": "fake-codex"},
        no_images=True,
        timeout_s=0.3,
    )

    assert result.stop_reason == "completed"
    assert result.error is None
    assert result.finish_result is not None


def _hold_an_admitted_call(
    policy_tools: StatelessCodePolicyTools,
    admitted: threading.Event,
    cancelled: threading.Event,
    hold_s: float,
) -> None:
    """Keep one real scheduler call admitted until the toolkit cancels it."""
    with policy_tools.tool_operation(readonly=True):
        operation = current_tool_operation()
        assert operation is not None
        admitted.set()
        if operation.cancel_event.wait(hold_s):
            cancelled.set()


def _held_call_turn(
    holder: threading.Thread, admitted: threading.Event
) -> Callable[[int, list[Any], dict[str, Any]], _ScriptedTurn]:
    """Script one turn that leaves a tool call admitted behind it."""

    def handle_turn(
        turn_num: int, inputs: list[Any], turn_opts: dict[str, Any]
    ) -> _ScriptedTurn:
        del inputs, turn_opts
        if turn_num != 1:
            pytest.fail("the run must stop at its deadline before a second turn")
        holder.start()

        async def held_stream() -> AsyncIterator[dict[str, Any]]:
            await asyncio.to_thread(admitted.wait, 2.0)
            yield _turn_completed_event("completed")

        return _ScriptedTurn(held_stream)

    return handle_turn


def test_codex_stateless_drains_an_admitted_call_before_solve_returns(
    tmp_path: Path,
) -> None:
    """A call still admitted at the deadline must not cost the planner result."""
    policy_tools, _ = _make_stateless_toolkit(tmp_path, include_image=False)
    admitted = threading.Event()
    cancelled = threading.Event()
    holder = threading.Thread(
        target=_hold_an_admitted_call,
        args=(policy_tools, admitted, cancelled, 2.0),
        name="held-tool-call",
        daemon=True,
    )
    _ScriptedCodex.turn_handler = staticmethod(_held_call_turn(holder, admitted))

    planner = CodexPlanner(
        output_dir=str(tmp_path),
        repo_root=tmp_path,
        dashboard_events=NullDashboardEventSink(),
        model="fake-codex",
        stateless=True,
        no_images=True,
        timeout_s=0.3,
    )
    result = planner.solve(
        system_prompt=SYSTEM_PROMPT,
        user_message=TASK_PROMPT,
        toolkit=policy_tools,
        max_turns=3,
    )

    holder.join(timeout=5.0)
    # The driver cancelled the admitted call instead of leaving it for the
    # caller, so solve could clear the budget and return its own result.
    assert cancelled.is_set()
    assert isinstance(result, PlannerResult)
    assert result.stop_reason == "timeout"
    assert result.error is not None
    assert "timed out" in result.error


def test_codex_stateless_failed_cleanup_keeps_the_planner_result(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A cancellation that fails must leave evidence instead of raising."""
    policy_tools, _ = _make_stateless_toolkit(tmp_path, include_image=False)
    admitted = threading.Event()
    cancelled = threading.Event()
    holder = threading.Thread(
        target=_hold_an_admitted_call,
        args=(policy_tools, admitted, cancelled, 1.0),
        name="held-tool-call",
        daemon=True,
    )
    _ScriptedCodex.turn_handler = staticmethod(_held_call_turn(holder, admitted))

    def refuse_cancel() -> None:
        raise RuntimeError("code session refused to cancel")

    monkeypatch.setattr(policy_tools._session, "cancel", refuse_cancel)

    planner = CodexPlanner(
        output_dir=str(tmp_path),
        repo_root=tmp_path,
        dashboard_events=NullDashboardEventSink(),
        model="fake-codex",
        stateless=True,
        no_images=True,
        timeout_s=0.3,
    )
    result = planner.solve(
        system_prompt=SYSTEM_PROMPT,
        user_message=TASK_PROMPT,
        toolkit=policy_tools,
        max_turns=3,
    )

    holder.join(timeout=5.0)
    # The cancellation failed before it reached the scheduler, so the call is
    # still admitted; the result survives that instead of being replaced.
    assert not cancelled.is_set()
    assert isinstance(result, PlannerResult)
    assert result.stop_reason == "timeout"
    assert result.error is not None
    assert "code session refused to cancel" in result.error
