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
import re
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

import rpent.planner.api_loop as api_loop_module
from rpent.dashboard.events import NullDashboardEventSink
from rpent.planner.api_loop import ApiAgentLoop
from rpent.planner.base import PlannerCancellation
from rpent.planner.model_settings import ModelRequestOverrides
from rpent.planner.stateless.compaction import _NO_CODE_RETRY_PROMPT
from rpent.planner.stateless.history import FULL_FEEDBACK_LAYOUT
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
) -> tuple[
    StatelessCodePolicyTools, _FakeEnvState, _FakeCodeSession, _FakeRobotToolkit
]:
    state = _FakeEnvState(include_image=include_image)
    robot = _FakeRobotToolkit(state=state)
    policy_tools = StatelessCodePolicyTools(
        robot,
        output_dir=tmp_path,
        include_images=include_image,
    )
    fake_session = _FakeCodeSession(policy_tools, state)
    policy_tools._session = fake_session  # type: ignore[assignment]
    return policy_tools, state, fake_session, robot


@pytest.fixture(autouse=True)
def _local_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("rpent.tools.toolkit.substitute", lambda value: value)
    monkeypatch.setattr("rpent.planner.api_loop.substitute", lambda value: value)
    monkeypatch.setenv("PYDANTIC_AI_NO_BANNER", "1")


def _python_delta(code: str) -> dict[int, DeltaToolCall]:
    return {0: DeltaToolCall(name="python", json_args=json.dumps({"code": code}))}


def _extract_user_parts(request: ModelRequest) -> list[Any]:
    user_parts = [p for p in request.parts if isinstance(p, UserPromptPart)]
    assert len(user_parts) == 1
    content = user_parts[0].content
    if isinstance(content, str):
        return [content]
    return list(content)


def _extract_user_text_and_images(
    request: ModelRequest,
) -> tuple[str, list[BinaryContent]]:
    parts = _extract_user_parts(request)
    texts = [item for item in parts if isinstance(item, str)]
    images = [item for item in parts if isinstance(item, BinaryContent)]
    return "\n".join(texts), images


def _parse_current_context(prompt_text: str) -> dict[str, Any]:
    marker = "CURRENT_CONTEXT (latest state, limits and budget):\n"
    assert marker in prompt_text
    after = prompt_text.split(marker, 1)[1]
    json_line = after.split("\n\nINSTRUCTION:\n", 1)[0].strip()
    return json.loads(json_line)


def test_stateless_multi_turn_request_shape_tools_and_images(tmp_path: Path) -> None:
    """Verify full_feedback.history_first.v1 format, image labels, persistence, and history."""
    policy_tools, _, fake_session, _ = _make_stateless_toolkit(tmp_path)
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

        # Parallel tool calls disabled, python tool forced, read_image absent.
        assert info.model_settings is not None
        assert info.model_settings.get("parallel_tool_calls") is False
        assert info.model_settings.get("tool_choice") == ["python"]
        assert info.allow_text_output is False
        tool_names = [tool_def.name for tool_def in info.function_tools]
        assert "python" in tool_names
        assert "read_image" not in tool_names

    # Turn 1: FULL_FEEDBACK header, TurnImage.label immediately before BinaryContent.
    turn1_parts = _extract_user_parts(seen_requests[0][0][0])
    assert len(turn1_parts) == 3
    turn1_prompt = turn1_parts[0]
    assert isinstance(turn1_prompt, str)
    assert turn1_prompt.startswith(f"FULL_FEEDBACK {FULL_FEEDBACK_LAYOUT}\n")
    assert f"TASK:\n{TASK_PROMPT}\n" in turn1_prompt
    assert "cell_000001" not in turn1_prompt
    turn1_ctx = _parse_current_context(turn1_prompt)
    assert turn1_ctx["turn"] == 1
    assert turn1_ctx["observation"]["gripper"] == "open"
    assert turn1_ctx["attached_images"] == ["Current camera: cam_front"]
    assert turn1_parts[1] == "Current camera: cam_front"
    assert isinstance(turn1_parts[2], BinaryContent)
    assert turn1_parts[2].data == PNG_BYTES
    assert turn1_parts[2].media_type == "image/png"

    # Turn 2: includes Turn 1 CellRecord + ACT receipt + fresh observation + labeled image.
    turn2_parts = _extract_user_parts(seen_requests[1][0][0])
    assert len(turn2_parts) == 3
    turn2_prompt = turn2_parts[0]
    assert isinstance(turn2_prompt, str)
    assert "cell_000001" in turn2_prompt
    assert "robo.observe()" in turn2_prompt
    assert '"primitive": "observe"' in turn2_prompt
    assert "[0.1, 0.2, 0.3]" in turn2_prompt
    turn2_ctx = _parse_current_context(turn2_prompt)
    assert turn2_ctx["turn"] == 2
    assert turn2_ctx["observation"]["gripper"] == "moved"
    assert turn2_parts[1] == "Current camera: cam_front"
    assert isinstance(turn2_parts[2], BinaryContent)
    assert turn2_parts[2].data == PNG_BYTES

    # Input images and accepted submissions persisted under output_dir.
    saved_images = sorted((tmp_path / "input-images").glob("*.png"))
    assert len(saved_images) == 2
    assert saved_images[0].name.startswith("turn_0001_00_")
    assert saved_images[1].name.startswith("turn_0002_00_")
    assert all(path.read_bytes() == PNG_BYTES for path in saved_images)

    sub_dir = tmp_path / "submissions"
    assert (sub_dir / "turn_0001.py").read_text(encoding="utf-8") == (
        "robo.observe()\nprint('turn1')"
    )
    assert (sub_dir / "turn_0002.py").read_text(encoding="utf-8") == (
        "robo.finish(status='success', summary='done')"
    )
    receipt = json.loads((sub_dir / "turn_0001.json").read_text(encoding="utf-8"))
    assert receipt["receipt"]["accepted"] is True
    assert receipt["receipt"]["planner_turn"] == 1


def test_stateless_no_images_omits_binary_content(tmp_path: Path) -> None:
    """When no_images=True, UserPromptPart omits BinaryContent and skips input-images/."""
    policy_tools, _, _, _ = _make_stateless_toolkit(tmp_path, include_image=True)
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
    assert text.startswith(f"FULL_FEEDBACK {FULL_FEEDBACK_LAYOUT}\n")
    ctx = _parse_current_context(text)
    assert ctx["turn"] == 1
    assert "attached_images" not in ctx
    assert images == []
    assert not (tmp_path / "input-images").exists()


def test_stateless_early_stop_zero_extra_llm_calls_after_finish(
    tmp_path: Path,
) -> None:
    """When python() triggers finish, ApiAgentLoop stops with 0 extra LLM calls."""
    policy_tools, _, _, _ = _make_stateless_toolkit(tmp_path)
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


def test_stateless_no_code_retry_records_notes_and_injects_retry_prompt(
    tmp_path: Path,
) -> None:
    """Plain-text responses record JSONL assistant notes and inject _NO_CODE_RETRY_PROMPT."""
    policy_tools, _, _, _ = _make_stateless_toolkit(tmp_path, include_image=False)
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
        no_images=True,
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

    # Turn 1 has no retry instruction; turns 2..4 carry _NO_CODE_RETRY_PROMPT.
    assert _NO_CODE_RETRY_PROMPT not in seen_texts[0]
    for retry_prompt in seen_texts[1:]:
        assert f"INSTRUCTION:\n{_NO_CODE_RETRY_PROMPT}" in retry_prompt

    # Subsequent turns include earlier assistant notes in JSONL history.
    assert (
        '"assistant_note": {"text": "thinking without code #1", "turn": 1}'
        in (seen_texts[1])
    )
    assert (
        '"assistant_note": {"text": "thinking without code #3", "turn": 3}'
        in (seen_texts[3])
    )


def test_stateless_syntax_repair_loop_no_execution_no_budget_and_persists_submission(
    tmp_path: Path,
) -> None:
    """Invalid Python syntax is repaired in-turn with zero execution and no budget loss."""
    policy_tools, _, fake_session, robot = _make_stateless_toolkit(
        tmp_path, include_image=False
    )
    seen_prompts: list[str] = []

    async def respond(
        messages: list[Any], info: AgentInfo
    ) -> AsyncIterator[dict[int, DeltaToolCall]]:
        del info
        text, _ = _extract_user_text_and_images(messages[0])
        seen_prompts.append(text)
        if len(seen_prompts) == 1:
            yield _python_delta("def broken(:\n    pass")
        else:
            yield _python_delta("robo.finish(status='success', summary='repaired')")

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
        max_turns=5,
    )

    assert len(seen_prompts) == 2
    assert result.finish_result is not None
    assert result.error is None

    # Repair stays within Turn 1 and does not consume cell budget.
    ctx1 = _parse_current_context(seen_prompts[0])
    ctx2 = _parse_current_context(seen_prompts[1])
    assert ctx1["turn"] == 1
    assert ctx2["turn"] == 1
    assert ctx2["budget"]["task_cells_executed"] == 0
    assert "INSTRUCTION:\n" in seen_prompts[1]
    assert "SyntaxError" in seen_prompts[1]
    assert "repair attempt 1/3" in seen_prompts[1]

    # Worker and robot only executed the repaired valid submission.
    assert fake_session.executed_code == [
        "robo.finish(status='success', summary='repaired')"
    ]
    assert [name for name, _ in robot.calls] == ["finish"]
    assert result.stats["turns_used"] == 1

    # Valid submission persisted under submissions/.
    sub_py = tmp_path / "submissions" / "turn_0001.py"
    sub_json = tmp_path / "submissions" / "turn_0001.json"
    assert sub_py.read_text(encoding="utf-8") == (
        "robo.finish(status='success', summary='repaired')"
    )
    payload = json.loads(sub_json.read_text(encoding="utf-8"))
    assert payload["receipt"]["accepted"] is True
    assert payload["arguments"] == {
        "code": "robo.finish(status='success', summary='repaired')"
    }


def test_stateless_multi_tool_call_rejected_with_zero_side_effects(
    tmp_path: Path,
) -> None:
    """Multiple tool calls in a single response are rejected with zero side effects."""
    policy_tools, _, fake_session, robot = _make_stateless_toolkit(
        tmp_path, include_image=False
    )
    seen_prompts: list[str] = []

    async def respond(
        messages: list[Any], info: AgentInfo
    ) -> AsyncIterator[dict[int, DeltaToolCall]]:
        del info
        text, _ = _extract_user_text_and_images(messages[0])
        seen_prompts.append(text)
        if len(seen_prompts) == 1:
            yield {
                0: DeltaToolCall(
                    name="python",
                    json_args=json.dumps({"code": "robo.observe()"}),
                ),
                1: DeltaToolCall(
                    name="python",
                    json_args=json.dumps({"code": "robo.observe()"}),
                ),
            }
        else:
            yield _python_delta("robo.finish(status='success', summary='single call')")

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
        max_turns=5,
    )

    assert len(seen_prompts) == 2
    assert result.finish_result is not None
    assert "Expected exactly one 'python' tool call per turn" in seen_prompts[1]
    assert "No action was executed" in seen_prompts[1]
    # Zero side effects from the rejected multi-tool response.
    assert fake_session.executed_code == [
        "robo.finish(status='success', summary='single call')"
    ]
    assert [name for name, _ in robot.calls] == ["finish"]


def test_stateless_model_overrides_applied(tmp_path: Path) -> None:
    """model_overrides (temperature, extra_body, omit_reasoning_effort, tool_choice) take effect."""
    policy_tools, _, _, _ = _make_stateless_toolkit(tmp_path, include_image=False)
    seen_infos: list[AgentInfo] = []

    async def respond(
        messages: list[Any], info: AgentInfo
    ) -> AsyncIterator[dict[int, DeltaToolCall]]:
        del messages
        seen_infos.append(info)
        yield _python_delta("robo.finish(status='success', summary='overrides ok')")

    overrides = ModelRequestOverrides(
        temperature=0.25,
        extra_body={"custom_flag": True},
        omit_reasoning_effort=True,
        tool_choice="auto",
    )
    planner = ApiAgentLoop(
        model=FunctionModel(stream_function=respond),
        dashboard_events=NullDashboardEventSink(),
        reasoning_effort="high",
        stateless=True,
        no_images=True,
        model_overrides=overrides,
    )
    result = planner.solve(
        system_prompt=SYSTEM_PROMPT,
        user_message=TASK_PROMPT,
        toolkit=policy_tools,
        max_turns=3,
    )

    assert result.finish_result is not None
    assert len(seen_infos) == 1
    info = seen_infos[0]
    assert info.model_settings is not None
    assert info.model_settings.get("temperature") == 0.25
    assert info.model_settings.get("extra_body") == {"custom_flag": True}
    assert info.model_settings.get("tool_choice") == "auto"
    assert info.allow_text_output is True
    assert "thinking" not in info.model_settings
    assert "openai_reasoning_effort" not in info.model_settings


def test_stateless_transient_api_error_retries_pre_cell_and_tracks_retries_used(
    tmp_path: Path,
) -> None:
    """Transient pre-cell API errors retry on the same turn and record retries_used."""
    policy_tools, _, fake_session, _ = _make_stateless_toolkit(
        tmp_path, include_image=False
    )
    seen_turns: list[int] = []
    attempts = 0

    async def respond(
        messages: list[Any], info: AgentInfo
    ) -> AsyncIterator[dict[int, DeltaToolCall]]:
        del info
        nonlocal attempts
        attempts += 1
        text, _ = _extract_user_text_and_images(messages[0])
        seen_turns.append(_parse_current_context(text)["turn"])
        if attempts <= 2:
            raise ConnectionResetError(f"503 Service Unavailable (attempt {attempts})")
        yield _python_delta("robo.finish(status='success', summary='recovered')")

    planner = ApiAgentLoop(
        model=FunctionModel(stream_function=respond),
        dashboard_events=NullDashboardEventSink(),
        stateless=True,
        no_images=True,
        retry_backoffs_s=(0.0, 0.0),
    )
    result = planner.solve(
        system_prompt=SYSTEM_PROMPT,
        user_message=TASK_PROMPT,
        toolkit=policy_tools,
        max_turns=4,
    )

    assert attempts == 3
    assert seen_turns == [1, 1, 1]
    assert result.finish_result is not None
    assert result.error is None
    assert result.stop_reason == "finish"
    assert result.stats["retries_used"] == 2
    assert len(fake_session.executed_code) == 1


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
    policy_tools, _, _, _ = _make_stateless_toolkit(tmp_path)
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


def test_no_code_retry_prompt_mentions_robo_finish_not_bare_finish() -> None:
    """_NO_CODE_RETRY_PROMPT instructs robo.finish(...) rather than bare finish()."""
    assert "robo.finish(" in _NO_CODE_RETRY_PROMPT
    assert re.search(r"(?<!\.)\bfinish\(", _NO_CODE_RETRY_PROMPT) is None


@pytest.mark.parametrize(
    "kwargs",
    [
        {"input_queue": object()},
        {"dashboard_interaction": object()},
    ],
)
def test_stateless_rejects_interactive_input_queue_and_dashboard_interaction(
    tmp_path: Path, kwargs: dict[str, Any]
) -> None:
    """stateless=True raises ValueError when input_queue or dashboard_interaction is given."""
    policy_tools, _, _, _ = _make_stateless_toolkit(tmp_path, include_image=False)

    async def respond(messages: list[Any], info: AgentInfo) -> AsyncIterator[str]:
        del messages, info
        yield "unreachable"

    planner = ApiAgentLoop(
        model=FunctionModel(stream_function=respond),
        dashboard_events=NullDashboardEventSink(),
        stateless=True,
    )
    with pytest.raises(
        ValueError,
        match=r"--policy-mode stateless does not support interactive "
        r"input_queue or dashboard_interaction",
    ):
        planner.solve(
            system_prompt=SYSTEM_PROMPT,
            user_message=TASK_PROMPT,
            toolkit=policy_tools,
            max_turns=3,
            **kwargs,
        )


def test_stateless_omits_report_context_usage_and_sets_finite_request_limit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """stateless=True omits ReportContextUsage capability and sets finite UsageLimits.request_limit."""
    policy_tools, _, _, _ = _make_stateless_toolkit(tmp_path, include_image=False)
    captured_capabilities: list[Any] = []
    real_agent = api_loop_module.Agent

    def _spy_agent(*args: Any, **kwargs: Any) -> Any:
        captured_capabilities.extend(kwargs.get("capabilities") or ())
        return real_agent(*args, **kwargs)

    monkeypatch.setattr(api_loop_module, "Agent", _spy_agent)

    async def respond(
        messages: list[Any], info: AgentInfo
    ) -> AsyncIterator[dict[int, DeltaToolCall]]:
        del messages, info
        yield _python_delta("robo.finish(status='success', summary='done')")

    planner = ApiAgentLoop(
        model=FunctionModel(stream_function=respond),
        dashboard_events=NullDashboardEventSink(),
        stateless=True,
        no_images=True,
    )
    max_turns = 5
    result = planner.solve(
        system_prompt=SYSTEM_PROMPT,
        user_message=TASK_PROMPT,
        toolkit=policy_tools,
        max_turns=max_turns,
    )

    assert result.finish_result is not None
    assert not any(
        isinstance(cap, api_loop_module.ReportContextUsage)
        for cap in captured_capabilities
    )
    sessions = [
        cap
        for cap in captured_capabilities
        if isinstance(cap, api_loop_module._Session)
    ]
    assert len(sessions) == 1
    request_limit = sessions[0].limits.request_limit
    assert isinstance(request_limit, int)
    assert request_limit == max(max_turns * 6 + 10, 20)
