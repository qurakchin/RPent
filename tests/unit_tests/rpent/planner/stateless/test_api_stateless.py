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

"""Unit tests for stateless API planner loop and StatelessCompaction."""

from __future__ import annotations

import asyncio
import json
import threading
from collections.abc import AsyncIterator
from dataclasses import dataclass
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from pydantic_ai import (
    BinaryContent,
    ModelRequest,
    SystemPromptPart,
    UserPromptPart,
)
from pydantic_ai.models.function import AgentInfo, DeltaToolCall, FunctionModel

from rpent.dashboard.events import NullDashboardEventSink
from rpent.planner.api_loop import ApiAgentLoop
from rpent.planner.base import PlannerCancellation
from rpent.planner.stateless.policy_tools import StatelessCodePolicyTools
from rpent.tools import Toolkit, ToolResult, common
from rpent.tools import tool as declare_tool

PNG_BYTES = b"\x89PNG\r\n\x1a\nfake-png-data"
SYSTEM_PROMPT = "You are a stateless robot planner."
TASK_PROMPT = "Pick up the red cube."


@dataclass
class _FakeStepRecord:
    step_idx: int
    blob: dict[str, Any]
    artifacts: tuple[str, ...] = ("cam_front.png",)

    def to_blob(self) -> dict[str, Any]:
        return dict(self.blob)


class _FakeEnvState:
    """Minimal read-only state compatible with ObservationCollector and ApiAgentLoop."""

    def __init__(self, *, include_image: bool = True) -> None:
        self._records: list[_FakeStepRecord] = []
        self._images: dict[tuple[int, str], bytes] = {}
        self.push_observation({"step": 0, "gripper": "open"}, include_image)

    def push_observation(
        self, blob: dict[str, Any], include_image: bool = True
    ) -> None:
        step_idx = len(self._records)
        artifacts = ("cam_front.png",) if include_image else ()
        self._records.append(
            _FakeStepRecord(step_idx=step_idx, blob=blob, artifacts=artifacts)
        )
        if include_image:
            self._images[(step_idx, "cam_front.png")] = PNG_BYTES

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
        self.calls: list[tuple[str, dict[str, Any]]] = []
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
        return ToolResult(data={"position": [0.1, 0.2, 0.3]})

    def finish(self, status: str, summary: str) -> ToolResult:
        return ToolResult(data={"_finish": True, "status": status, "summary": summary})

    def execute_tool(self, name: str, input_dict: dict[str, Any]) -> ToolResult:
        self.calls.append((name, input_dict))
        return super().execute_tool(name, input_dict)


class _FakeCodeSession:
    """In-process fake CodeSession avoiding subprocesses and nono on macOS."""

    def __init__(
        self,
        policy_tools: StatelessCodePolicyTools,
        state: _FakeEnvState,
    ) -> None:
        self._policy_tools = policy_tools
        self._state = state
        self.cell = 0
        self.namespace_epoch = 0
        self.executed_code: list[str] = []

    def execute(self, code: str, *, timeout_s: float) -> dict[str, Any]:
        del timeout_s
        self.cell += 1
        self.executed_code.append(code)
        if "robo.observe()" in code:
            self._policy_tools._dispatch("observe", {})
            self._state.push_observation(
                {"step": self.cell, "gripper": "moved", "cell": self.cell}
            )
            stdout = f"observed cell {self.cell}\n"
        elif "robo.finish(" in code:
            self._policy_tools._dispatch(
                "finish", {"status": "success", "summary": "picked up red cube"}
            )
            stdout = "finishing task\n"
        else:
            stdout = f"ran cell {self.cell}\n"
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


def _make_stateless_toolkit(
    tmp_path: Path, *, include_image: bool = True
) -> tuple[StatelessCodePolicyTools, _FakeEnvState, _FakeCodeSession]:
    state = _FakeEnvState(include_image=include_image)
    robot = _FakeRobotToolkit(state=state)
    policy_tools = StatelessCodePolicyTools(
        robot,
        output_dir=tmp_path,
        include_images=include_image,
    )
    fake_session = _FakeCodeSession(policy_tools, state)
    policy_tools._session = fake_session  # type: ignore[assignment]
    return policy_tools, state, fake_session


class _OperatorRobotToolkit(_FakeRobotToolkit):
    """A robot that gates motion and finish on an operator answer."""

    def _register_common_tools(self) -> None:
        super()._register_common_tools()
        self.add_tool(
            declare_tool(name="request_operator_verdict")(self.request_operator_verdict)
        )

    def request_operator_verdict(self, reason: str) -> ToolResult:
        return ToolResult(data={"verdict": "success", "reason": reason})


def _make_operator_toolkit(
    tmp_path: Path,
) -> tuple[StatelessCodePolicyTools, _OperatorRobotToolkit, _FakeCodeSession]:
    state = _FakeEnvState(include_image=False)
    robot = _OperatorRobotToolkit(state=state)
    policy_tools = StatelessCodePolicyTools(
        robot,
        output_dir=tmp_path,
        include_images=False,
    )
    fake_session = _FakeCodeSession(policy_tools, state)
    policy_tools._session = fake_session  # type: ignore[assignment]
    return policy_tools, robot, fake_session


@pytest.fixture(autouse=True)
def _local_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("rpent.tools.toolkit.substitute", lambda value: value)
    monkeypatch.setattr("rpent.planner.api_loop.substitute", lambda value: value)
    monkeypatch.setenv("PYDANTIC_AI_NO_BANNER", "1")


class _StoppableCodeSession(_FakeCodeSession):
    """A session that honours the real contract of an interrupted CodeSession."""

    def __init__(
        self,
        policy_tools: StatelessCodePolicyTools,
        state: _FakeEnvState,
    ) -> None:
        super().__init__(policy_tools, state)
        self.stopped = False
        self.resumed = 0

    def execute(self, code: str, *, timeout_s: float) -> dict[str, Any]:
        if self.stopped:
            raise RuntimeError("Code session was interrupted; resume it first")
        return super().execute(code, timeout_s=timeout_s)

    def cancel(self) -> None:
        self.stopped = True

    def resume(self) -> None:
        self.stopped = False
        self.resumed += 1


class _InterruptingRobotToolkit(_FakeRobotToolkit):
    """A robot whose first observation reports an external stop."""

    def __init__(self, state: _FakeEnvState) -> None:
        super().__init__(state=state)
        self.interrupts = 0

    def observe(self) -> ToolResult:
        self.interrupts += 1
        if self.interrupts == 1:
            return ToolResult(data={"interrupted": True})
        return super().observe()


def _make_interrupted_toolkit(
    tmp_path: Path,
) -> tuple[StatelessCodePolicyTools, _StoppableCodeSession]:
    """Build a toolkit whose first cell leaves the state of an external stop."""
    state = _FakeEnvState(include_image=False)
    robot = _InterruptingRobotToolkit(state)
    policy_tools = StatelessCodePolicyTools(
        robot,
        output_dir=tmp_path,
        include_images=False,
    )
    session = _StoppableCodeSession(policy_tools, state)
    policy_tools._session = session  # type: ignore[assignment]
    return policy_tools, session


def _python_delta(code: str) -> dict[int, DeltaToolCall]:
    return {0: DeltaToolCall(name="python", json_args=json.dumps({"code": code}))}


def _extract_user_text_and_images(
    request: ModelRequest,
) -> tuple[str, list[BinaryContent]]:
    user_parts = [p for p in request.parts if isinstance(p, UserPromptPart)]
    assert len(user_parts) == 1
    content = user_parts[0].content
    if isinstance(content, str):
        return content, []
    texts: list[str] = []
    images: list[BinaryContent] = []
    for item in content:
        if isinstance(item, str):
            texts.append(item)
        elif isinstance(item, BinaryContent):
            images.append(item)
    return "\n".join(texts), images


def test_stateless_multi_turn_request_shape_tools_and_images(tmp_path: Path) -> None:
    """Verify single-request shape, parallel_tool_calls=False, tools, and history."""
    policy_tools, _, fake_session = _make_stateless_toolkit(tmp_path)
    seen_requests: list[tuple[list[Any], AgentInfo]] = []

    async def respond(
        messages: list[Any], info: AgentInfo
    ) -> AsyncIterator[dict[int, DeltaToolCall]]:
        seen_requests.append((list(messages), info))
        if len(seen_requests) == 1:
            yield _python_delta("robo.observe()\nprint('turn1')")
        else:
            yield _python_delta("robo.finish(status='success', summary='done')")

    planner = ApiAgentLoop(
        model=FunctionModel(stream_function=respond),
        dashboard_events=NullDashboardEventSink(),
        stateless=True,
        no_images=False,
    )
    result = planner.solve(
        system_prompt=SYSTEM_PROMPT,
        user_message=TASK_PROMPT,
        toolkit=policy_tools,
        max_turns=6,
    )

    assert len(seen_requests) == 2
    assert result.finish_result == {
        "_finish": True,
        "status": "success",
        "summary": "picked up red cube",
    }
    assert len(fake_session.executed_code) == 2

    for messages, info in seen_requests:
        # Exactly one ModelRequest with [SystemPromptPart, UserPromptPart].
        assert len(messages) == 1
        req = messages[0]
        assert isinstance(req, ModelRequest)
        assert len(req.parts) == 2
        assert isinstance(req.parts[0], SystemPromptPart)
        assert req.parts[0].content == SYSTEM_PROMPT
        assert isinstance(req.parts[1], UserPromptPart)

        # Parallel tool calls must be disabled and read_image must not be registered.
        assert info.model_settings is not None
        assert info.model_settings.get("parallel_tool_calls") is False
        tool_names = [tool_def.name for tool_def in info.function_tools]
        assert "python" in tool_names
        assert "read_image" not in tool_names

    # Turn 1 has task + observation + image, no Execution History yet.
    turn1_text, turn1_images = _extract_user_text_and_images(seen_requests[0][0][0])
    assert "## Task" in turn1_text
    assert TASK_PROMPT in turn1_text
    assert "## Execution History" not in turn1_text
    assert "## Current Observation (Turn 1)" in turn1_text
    assert len(turn1_images) == 1
    assert turn1_images[0].data == PNG_BYTES
    assert turn1_images[0].media_type == "image/png"

    # Turn 2 contains Turn 1's code & stdout in Execution History + fresh observation.
    turn2_text, turn2_images = _extract_user_text_and_images(seen_requests[1][0][0])
    assert "## Execution History" in turn2_text
    assert "robo.observe()" in turn2_text
    assert "observed cell 1" in turn2_text
    assert "## Current Observation (Turn 2)" in turn2_text
    assert '"gripper": "moved"' in turn2_text
    assert len(turn2_images) == 1
    assert turn2_images[0].data == PNG_BYTES


def test_stateless_no_images_omits_binary_content(tmp_path: Path) -> None:
    """When no_images=True, UserPromptPart omits BinaryContent images."""
    policy_tools, _, _ = _make_stateless_toolkit(tmp_path, include_image=True)
    seen_requests: list[ModelRequest] = []

    async def respond(
        messages: list[Any], info: AgentInfo
    ) -> AsyncIterator[dict[int, DeltaToolCall]]:
        del info
        seen_requests.append(messages[0])
        yield _python_delta("robo.finish(status='success', summary='done')")

    planner = ApiAgentLoop(
        model=FunctionModel(stream_function=respond),
        dashboard_events=NullDashboardEventSink(),
        stateless=True,
        no_images=True,
    )
    result = planner.solve(
        system_prompt=SYSTEM_PROMPT,
        user_message=TASK_PROMPT,
        toolkit=policy_tools,
        max_turns=4,
    )

    assert result.finish_result is not None
    assert len(seen_requests) == 1
    text, images = _extract_user_text_and_images(seen_requests[0])
    assert "## Current Observation (Turn 1)" in text
    assert images == []


def test_stateless_early_stop_zero_extra_llm_calls_after_finish(
    tmp_path: Path,
) -> None:
    """When python() triggers finish, ApiAgentLoop stops with 0 extra LLM calls."""
    policy_tools, _, _ = _make_stateless_toolkit(tmp_path)
    llm_calls = 0

    async def respond(
        messages: list[Any], info: AgentInfo
    ) -> AsyncIterator[dict[int, DeltaToolCall]]:
        del messages, info
        nonlocal llm_calls
        llm_calls += 1
        yield _python_delta("robo.finish(status='success', summary='done')")

    planner = ApiAgentLoop(
        model=FunctionModel(stream_function=respond),
        dashboard_events=NullDashboardEventSink(),
        stateless=True,
    )
    result = planner.solve(
        system_prompt=SYSTEM_PROMPT,
        user_message=TASK_PROMPT,
        toolkit=policy_tools,
        max_turns=10,
    )

    assert llm_calls == 1
    assert result.finish_result == {
        "_finish": True,
        "status": "success",
        "summary": "picked up red cube",
    }
    assert result.error is None
    assert result.stop_reason == "finish"


def test_stateless_no_code_retry_records_notes_and_stops_when_exhausted(
    tmp_path: Path,
) -> None:
    """Plain-text responses record assistant notes and retry up to 3 times."""
    policy_tools, _, _ = _make_stateless_toolkit(tmp_path)
    seen_texts: list[str] = []

    async def respond(messages: list[Any], info: AgentInfo) -> AsyncIterator[str]:
        del info
        text, _ = _extract_user_text_and_images(messages[0])
        seen_texts.append(text)
        yield f"thinking without code #{len(seen_texts)}"

    planner = ApiAgentLoop(
        model=FunctionModel(stream_function=respond),
        dashboard_events=NullDashboardEventSink(),
        stateless=True,
    )
    result = planner.solve(
        system_prompt=SYSTEM_PROMPT,
        user_message=TASK_PROMPT,
        toolkit=policy_tools,
        max_turns=10,
    )

    # Initial attempt + 3 retries = 4 total model requests.
    assert len(seen_texts) == 4
    assert result.finish_result is None
    assert result.error is None
    assert result.stop_reason == "no_code_budget"
    # A budget stop must be distinguishable from a successful run downstream.
    assert result.stop_info == {"reason": "no_code_budget", "category": "budget"}
    # Subsequent turns include earlier assistant notes in Execution History.
    assert "### Turn 1 — Assistant Note" in seen_texts[1]
    assert "thinking without code #1" in seen_texts[1]
    assert "### Turn 3 — Assistant Note" in seen_texts[3]
    assert "thinking without code #3" in seen_texts[3]
    # Each rebuilt request still carries the no-code instruction.
    for text in seen_texts[1:]:
        assert "No Python cell was executed" in text


def test_stateless_history_budget_falls_back_to_the_model_window(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Without ``--context-window`` the resolved model window still bounds history."""
    policy_tools, _, _ = _make_stateless_toolkit(tmp_path, include_image=False)
    seen_texts: list[str] = []
    monkeypatch.setattr(
        "rpent.planner.api_loop.resolve_context_window", lambda model: 40
    )

    async def respond(
        messages: list[Any], info: AgentInfo
    ) -> AsyncIterator[dict[int, DeltaToolCall]]:
        del info
        text, _ = _extract_user_text_and_images(messages[0])
        seen_texts.append(text)
        if len(seen_texts) < 3:
            yield _python_delta("robo.observe()\nprint('turn')")
        else:
            yield _python_delta("robo.finish(status='success', summary='done')")

    planner = ApiAgentLoop(
        model=FunctionModel(stream_function=respond),
        dashboard_events=NullDashboardEventSink(),
        stateless=True,
        no_images=True,
    )
    result = planner.solve(
        system_prompt=SYSTEM_PROMPT,
        user_message=TASK_PROMPT,
        toolkit=policy_tools,
        max_turns=6,
    )

    assert result.finish_result is not None
    assert len(seen_texts) == 3
    assert "omitted for context budget" in seen_texts[2]


def test_stateless_rejects_non_stateless_toolkit(tmp_path: Path) -> None:
    """ApiAgentLoop(stateless=True) rejects non-StatelessCodePolicyTools toolkits."""
    del tmp_path
    plain_toolkit = _FakeRobotToolkit(state=_FakeEnvState())

    async def respond(messages: list[Any], info: AgentInfo) -> AsyncIterator[str]:
        del messages, info
        yield "hi"

    planner = ApiAgentLoop(
        model=FunctionModel(stream_function=respond),
        dashboard_events=NullDashboardEventSink(),
        stateless=True,
    )
    with pytest.raises(TypeError, match="StatelessCodePolicyTools"):
        planner.solve(
            system_prompt=SYSTEM_PROMPT,
            user_message=TASK_PROMPT,
            toolkit=plain_toolkit,
            max_turns=3,
        )


def test_stateless_cancellation_stops_cleanly(tmp_path: Path) -> None:
    """Cancellation via PlannerCancellation interrupts cleanly and detaches hooks."""
    policy_tools, _, _ = _make_stateless_toolkit(tmp_path)
    cancellation = PlannerCancellation()
    calls = 0

    async def slow_respond(messages: list[Any], info: AgentInfo) -> AsyncIterator[str]:
        del messages, info
        nonlocal calls
        calls += 1
        cancellation.cancel()
        await asyncio.sleep(5)
        yield "unreachable"

    planner = ApiAgentLoop(
        model=FunctionModel(stream_function=slow_respond),
        dashboard_events=NullDashboardEventSink(),
        stateless=True,
    )
    with pytest.raises(asyncio.CancelledError):
        planner.solve(
            system_prompt=SYSTEM_PROMPT,
            user_message=TASK_PROMPT,
            toolkit=policy_tools,
            max_turns=5,
            cancellation=cancellation,
        )

    assert calls == 1
    assert policy_tools._on_cell_record is None


def test_stateless_records_top_level_tool_calls_in_rebuilt_history(
    tmp_path: Path,
) -> None:
    """A top-level operator call and its answer must survive into the next turn."""
    policy_tools, robot, _ = _make_operator_toolkit(tmp_path)
    seen_texts: list[str] = []

    async def respond(
        messages: list[Any], info: AgentInfo
    ) -> AsyncIterator[dict[int, DeltaToolCall]]:
        del info
        text, _ = _extract_user_text_and_images(messages[0])
        seen_texts.append(text)
        if len(seen_texts) == 1:
            yield {
                0: DeltaToolCall(
                    name="request_operator_verdict",
                    json_args=json.dumps({"reason": "scene restored"}),
                )
            }
        else:
            yield _python_delta("robo.finish(status='success', summary='done')")

    planner = ApiAgentLoop(
        model=FunctionModel(stream_function=respond),
        dashboard_events=NullDashboardEventSink(),
        stateless=True,
        no_images=True,
    )
    result = planner.solve(
        system_prompt=SYSTEM_PROMPT,
        user_message=TASK_PROMPT,
        toolkit=policy_tools,
        max_turns=6,
    )

    assert result.finish_result is not None
    assert ("request_operator_verdict", {"reason": "scene restored"}) in robot.calls
    assert len(seen_texts) == 2
    turn2 = seen_texts[1]
    assert "### Turn 1 — Tool Call `request_operator_verdict`" in turn2
    assert '"reason": "scene restored"' in turn2
    assert '"verdict": "success"' in turn2


def test_stateless_records_rejected_tool_calls_in_rebuilt_history(
    tmp_path: Path,
) -> None:
    """A call the SDK refused must reach the next turn with its reason."""
    policy_tools, _, fake_session = _make_stateless_toolkit(
        tmp_path, include_image=False
    )
    seen_texts: list[str] = []

    async def respond(
        messages: list[Any], info: AgentInfo
    ) -> AsyncIterator[dict[int, DeltaToolCall]]:
        del info
        text, _ = _extract_user_text_and_images(messages[0])
        seen_texts.append(text)
        if len(seen_texts) == 1:
            yield {0: DeltaToolCall(name="python", json_args=json.dumps({"code": 5}))}
        else:
            yield _python_delta("robo.finish(status='success', summary='done')")

    planner = ApiAgentLoop(
        model=FunctionModel(stream_function=respond),
        dashboard_events=NullDashboardEventSink(),
        stateless=True,
        no_images=True,
    )
    result = planner.solve(
        system_prompt=SYSTEM_PROMPT,
        user_message=TASK_PROMPT,
        toolkit=policy_tools,
        max_turns=6,
    )

    assert result.finish_result is not None
    # The rejected call never reached the Python session.
    assert fake_session.executed_code == [
        "robo.finish(status='success', summary='done')"
    ]
    assert len(seen_texts) == 2
    turn2 = seen_texts[1]
    assert "### Turn 1 — Tool Call `python`" in turn2
    assert "**rejected:**" in turn2
    assert "Invalid arguments for python" in turn2
    assert '"code": 5' in turn2


def test_stateless_records_a_refused_extra_cell_in_rebuilt_history(
    tmp_path: Path,
) -> None:
    """An extra python call the harness refused must reach the next turn."""
    policy_tools, _, fake_session = _make_stateless_toolkit(
        tmp_path, include_image=False
    )
    seen_texts: list[str] = []

    async def respond(
        messages: list[Any], info: AgentInfo
    ) -> AsyncIterator[dict[int, DeltaToolCall]]:
        del info
        text, _ = _extract_user_text_and_images(messages[0])
        seen_texts.append(text)
        if len(seen_texts) == 1:
            yield _python_delta("robo.observe()")
            yield {
                1: DeltaToolCall(
                    name="python", json_args=json.dumps({"code": "print('extra')"})
                )
            }
        else:
            yield _python_delta("robo.finish(status='success', summary='done')")

    planner = ApiAgentLoop(
        model=FunctionModel(stream_function=respond),
        dashboard_events=NullDashboardEventSink(),
        stateless=True,
        no_images=True,
    )
    result = planner.solve(
        system_prompt=SYSTEM_PROMPT,
        user_message=TASK_PROMPT,
        toolkit=policy_tools,
        max_turns=6,
    )

    assert result.finish_result is not None
    # The refused call never reached the Python session.
    assert fake_session.executed_code == [
        "robo.observe()",
        "robo.finish(status='success', summary='done')",
    ]
    assert len(seen_texts) == 2
    turn2 = seen_texts[1]
    assert "### Turn 1 — Tool Call `python`" in turn2
    assert "**rejected:**" in turn2
    assert "Only one python cell is allowed per turn" in turn2
    assert '"code": "cell_limit"' in turn2
    assert "print('extra')" in turn2


def test_stateless_turn_drain_runs_off_the_loop_and_gives_up_at_the_deadline(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A turn drain that cannot finish ends the run at its deadline, as a run timeout."""
    policy_tools, _, _ = _make_stateless_toolkit(tmp_path, include_image=False)
    loop_thread = threading.get_ident()
    drains: list[tuple[int, float | None]] = []

    def blocked_wait(timeout: float | None = None) -> None:
        drains.append((threading.get_ident(), timeout))
        if timeout is None:
            # The api loop's run-start resume has nothing in flight to drain.
            return
        raise TimeoutError("tool calls are still active or pending")

    monkeypatch.setattr(policy_tools, "wait_for_calls", blocked_wait)

    async def respond(messages: list[Any], info: AgentInfo) -> AsyncIterator[str]:
        del messages, info
        pytest.fail("no model request may start")
        yield ""

    planner = ApiAgentLoop(
        model=FunctionModel(stream_function=respond),
        dashboard_events=NullDashboardEventSink(),
        stateless=True,
        no_images=True,
        timeout_s=1.0,
    )
    result = planner.solve(
        system_prompt=SYSTEM_PROMPT,
        user_message=TASK_PROMPT,
        toolkit=policy_tools,
        max_turns=3,
    )

    assert result.stop_reason == "timeout"
    assert result.stop_info is None
    assert result.error is not None
    assert "tool calls are still active or pending" in result.error
    assert "planner timed out after 1s" in result.error
    # The turn boundary is the second drain, after the run-start resume.
    assert len(drains) == 2
    turn_thread, turn_timeout = drains[1]
    assert turn_thread != loop_thread
    assert turn_timeout is not None
    assert turn_timeout <= 1.0


@pytest.mark.parametrize("source", ["run_start_drain", "model_request"])
def test_stateless_non_drain_timeout_stays_a_planner_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, source: str
) -> None:
    """Only the turn-boundary drain timeout ends a stateless run as a timeout."""
    policy_tools, _, _ = _make_stateless_toolkit(tmp_path, include_image=False)

    def blocked_wait(timeout: float | None = None) -> None:
        del timeout
        raise TimeoutError("tool calls are still active or pending")

    if source == "run_start_drain":
        monkeypatch.setattr(policy_tools, "wait_for_calls", blocked_wait)

    async def respond(messages: list[Any], info: AgentInfo) -> AsyncIterator[str]:
        del messages, info
        if source == "model_request":
            raise TimeoutError("model request timed out")
        pytest.fail("no model request may start")
        yield ""

    planner = ApiAgentLoop(
        model=FunctionModel(stream_function=respond),
        dashboard_events=NullDashboardEventSink(),
        stateless=True,
        no_images=True,
        timeout_s=1.0,
    )
    result = planner.solve(
        system_prompt=SYSTEM_PROMPT,
        user_message=TASK_PROMPT,
        toolkit=policy_tools,
        max_turns=3,
    )

    assert result.stop_reason == "planner_error"
    assert result.stop_info is not None
    assert result.stop_info["category"] == "error"
    assert result.error is not None
    assert "TimeoutError" in result.error


def test_stateless_resumes_an_external_stop_before_each_turn(tmp_path: Path) -> None:
    """An external robot stop must not wedge every later stateless turn."""
    policy_tools, session = _make_interrupted_toolkit(tmp_path)
    seen_texts: list[str] = []

    async def respond(
        messages: list[Any], info: AgentInfo
    ) -> AsyncIterator[dict[int, DeltaToolCall]]:
        del info
        text, _ = _extract_user_text_and_images(messages[0])
        seen_texts.append(text)
        if len(seen_texts) == 1:
            yield _python_delta("robo.observe()")
        else:
            yield _python_delta("robo.finish(status='success', summary='done')")

    planner = ApiAgentLoop(
        model=FunctionModel(stream_function=respond),
        dashboard_events=NullDashboardEventSink(),
        stateless=True,
        no_images=True,
    )
    result = planner.solve(
        system_prompt=SYSTEM_PROMPT,
        user_message=TASK_PROMPT,
        toolkit=policy_tools,
        max_turns=6,
    )

    assert session.resumed == 1
    assert result.error is None
    assert result.finish_result is not None
    assert len(session.executed_code) == 2
