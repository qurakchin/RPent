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
    ModelResponse,
    RetryPromptPart,
    SystemPromptPart,
    ToolCallPart,
    UserPromptPart,
)
from pydantic_ai.models import ModelRequestContext, ModelRequestParameters
from pydantic_ai.models.function import AgentInfo, DeltaToolCall, FunctionModel

import rpent.planner.api_loop as api_loop_module
from rpent.dashboard.events import NullDashboardEventSink
from rpent.planner.api_loop import ApiAgentLoop
from rpent.planner.base import PlannerCancellation
from rpent.planner.model_settings import ModelRequestOverrides
from rpent.planner.stateless.compaction import (
    _NO_CODE_RETRY_PROMPT,
    StatelessCompaction,
)
from rpent.planner.stateless.history import FULL_FEEDBACK_LAYOUT
from rpent.planner.stateless.observation import (
    ObservationCollector,
    ObservationSnapshot,
)
from rpent.planner.stateless.policy_tools import StatelessCodePolicyTools
from rpent.planner.stateless.retry import RetryBudget, RetryStats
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
        read_pose_decl = declare_tool(name="read_pose", readonly=True)(self.read_pose)
        self.add_tool(read_pose_decl.with_handler(self.read_pose))

    def read_pose(self) -> ToolResult:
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
        if "robo.observe()" in code or "robo.read_pose()" in code:
            count = code.count("robo.observe()") + code.count("robo.read_pose()")
            for _ in range(count):
                self._policy_tools._dispatch("read_pose", {})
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
    assert turn1_ctx["attached_images"] == [
        "Current camera: cam_front (pixel_xy=[column,row])"
    ]
    assert turn1_parts[1] == "Current camera: cam_front (pixel_xy=[column,row])"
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
    assert '"primitive": "read_pose"' in turn2_prompt
    assert "[0.1, 0.2, 0.3]" in turn2_prompt
    turn2_ctx = _parse_current_context(turn2_prompt)
    assert turn2_ctx["turn"] == 2
    assert turn2_ctx["observation"]["gripper"] == "moved"
    assert turn2_parts[1] == "Current camera: cam_front (pixel_xy=[column,row])"
    assert isinstance(turn2_parts[2], BinaryContent)
    assert turn2_parts[2].data == PNG_BYTES

    # Input images, submissions, system prompt, turns, and report persisted under stateless/.
    stateless_dir = tmp_path / "stateless"
    assert (stateless_dir / "system_prompt.txt").read_text(
        encoding="utf-8"
    ) == SYSTEM_PROMPT

    saved_images = sorted((stateless_dir / "input-images").glob("*.png"))
    assert len(saved_images) == 2
    assert saved_images[0].name.startswith("turn_0001_00_")
    assert saved_images[1].name.startswith("turn_0002_00_")
    assert all(path.read_bytes() == PNG_BYTES for path in saved_images)

    sub_dir = stateless_dir / "submissions"
    assert (sub_dir / "turn_0001.py").read_text(encoding="utf-8") == (
        "robo.observe()\nprint('turn1')"
    )
    assert (sub_dir / "turn_0002.py").read_text(encoding="utf-8") == (
        "robo.finish(status='success', summary='done')"
    )
    receipt = json.loads((sub_dir / "turn_0001.json").read_text(encoding="utf-8"))
    assert receipt["receipt"]["accepted"] is True
    assert receipt["receipt"]["planner_turn"] == 1

    turn1_artifact = json.loads(
        (stateless_dir / "turn_0001.json").read_text(encoding="utf-8")
    )
    assert turn1_artifact["turn"] == 1
    assert turn1_artifact["cells_in_turn"] == 1
    assert len(turn1_artifact["images"]) == 1
    assert len(turn1_artifact["submission_attempts"]) == 1
    assert turn1_artifact["submission_attempts"][0]["accepted"] is True

    report = json.loads((stateless_dir / "report.json").read_text(encoding="utf-8"))
    assert report["backend"] == "api"
    assert report["model"] == "function::respond"
    assert report["stop_reason"] == "finish"
    assert report["stats"]["cells_executed"] == 2
    assert report["stats"]["tool_calls"] == 2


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
    assert not (tmp_path / "stateless" / "input-images").exists()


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
    """Invalid Python syntax is repaired in-turn with broken code + RetryPromptPart, then next turn restores single-copy."""
    policy_tools, _, fake_session, robot = _make_stateless_toolkit(
        tmp_path, include_image=False
    )
    seen_messages: list[list[Any]] = []

    async def respond(
        messages: list[Any], info: AgentInfo
    ) -> AsyncIterator[dict[int, DeltaToolCall]]:
        del info
        seen_messages.append(list(messages))
        if len(seen_messages) == 1:
            yield _python_delta("def broken(:\n    pass")
        elif len(seen_messages) == 2:
            yield _python_delta("robo.observe()")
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

    assert len(seen_messages) == 3
    assert result.finish_result is not None
    assert result.error is None
    assert result.stop_reason == "finish"

    # Attempt 1 (Turn 1): single-copy ModelRequest.
    assert len(seen_messages[0]) == 1
    prompt1, _ = _extract_user_text_and_images(seen_messages[0][0])
    ctx1 = _parse_current_context(prompt1)
    assert ctx1["turn"] == 1

    # Attempt 2 (Turn 1 repair): preserves base prompt + ModelResponse(broken code) + RetryPromptPart.
    repair_msgs = seen_messages[1]
    assert len(repair_msgs) == 3
    prompt2, _ = _extract_user_text_and_images(repair_msgs[0])
    ctx2 = _parse_current_context(prompt2)
    assert ctx2["turn"] == 1
    assert ctx2["budget"]["task_cells_executed"] == 0
    assert isinstance(repair_msgs[1], ModelResponse)
    broken_calls = [p for p in repair_msgs[1].parts if isinstance(p, ToolCallPart)]
    assert len(broken_calls) == 1
    assert "def broken(:" in str(broken_calls[0].args)
    assert isinstance(repair_msgs[2], ModelRequest)
    retry_parts = [p for p in repair_msgs[2].parts if isinstance(p, RetryPromptPart)]
    assert len(retry_parts) == 1
    assert "SyntaxError" in str(retry_parts[0].content)
    assert "repair attempt 1/3" in str(retry_parts[0].content)

    # Turn 2: restored to single-copy ModelRequest containing cell_000001.
    assert len(seen_messages[2]) == 1
    prompt3, _ = _extract_user_text_and_images(seen_messages[2][0])
    ctx3 = _parse_current_context(prompt3)
    assert ctx3["turn"] == 2
    assert "cell_000001" in prompt3
    assert "def broken(:" not in prompt3

    # Worker and robot only executed the repaired valid submissions.
    assert fake_session.executed_code == [
        "robo.observe()",
        "robo.finish(status='success', summary='repaired')",
    ]
    assert [name for name, _ in robot.calls] == ["read_pose", "finish"]
    assert result.stats["turns_used"] == 2
    assert result.stats["cells_executed"] == 2
    assert result.stats["tool_calls"] == 2

    # Valid submission persisted under stateless/submissions/.
    sub_py = tmp_path / "stateless" / "submissions" / "turn_0001.py"
    sub_json = tmp_path / "stateless" / "submissions" / "turn_0001.json"
    assert sub_py.read_text(encoding="utf-8") == "robo.observe()"
    payload = json.loads(sub_json.read_text(encoding="utf-8"))
    assert payload["receipt"]["accepted"] is True
    assert payload["arguments"] == {"code": "robo.observe()"}

    # Turn artifact records both the rejected attempt and the accepted attempt.
    turn1_data = json.loads(
        (tmp_path / "stateless" / "turn_0001.json").read_text(encoding="utf-8")
    )
    assert len(turn1_data["submission_attempts"]) == 2
    assert turn1_data["submission_attempts"][0]["accepted"] is False
    assert turn1_data["submission_attempts"][1]["accepted"] is True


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
    result = planner.solve(
        system_prompt=SYSTEM_PROMPT,
        user_message=TASK_PROMPT,
        toolkit=policy_tools,
        max_turns=5,
        cancellation=cancellation,
    )

    assert calls == 1
    assert policy_tools._on_cell_record is None
    assert result.stop_reason == "cancelled"
    assert result.stop_info is not None
    assert result.stop_info["category"] == "cancelled"
    assert result.stop_info["process_interrupted"] is True
    assert (tmp_path / "stateless" / "report.json").is_file()


def test_no_code_retry_prompt_mentions_robo_finish_not_bare_finish() -> None:
    """_NO_CODE_RETRY_PROMPT instructs robo.finish(...) rather than bare finish()."""
    assert "robo.finish(" in _NO_CODE_RETRY_PROMPT
    assert re.search(r"(?<!\.)\bfinish\(", _NO_CODE_RETRY_PROMPT) is None


def test_stateless_rejects_input_queue_and_allows_dashboard_interaction(
    tmp_path: Path,
) -> None:
    """stateless=True still rejects terminal input_queue, but allows dashboard_interaction."""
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
        match=r"api does not use RPent's terminal input queue",
    ):
        planner.solve(
            system_prompt=SYSTEM_PROMPT,
            user_message=TASK_PROMPT,
            toolkit=policy_tools,
            max_turns=3,
            input_queue=object(),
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


def test_stateless_wall_budget_exhausted_short_circuits_with_zero_model_requests(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """wrap_node_run short-circuits with End and zero model requests when wall budget is exhausted."""
    policy_tools, _, fake_session, _ = _make_stateless_toolkit(
        tmp_path, include_image=False
    )
    model_calls = 0

    async def respond(
        messages: list[Any], info: AgentInfo
    ) -> AsyncIterator[dict[int, DeltaToolCall]]:
        del messages, info
        nonlocal model_calls
        model_calls += 1
        yield _python_delta("robo.finish(status='success', summary='unreachable')")

    monkeypatch.setattr(
        RetryBudget,
        "compute_attempt_timeout_s",
        lambda self, *, turn=None, attempt_index=1: (
            None,
            f"episode wall budget exhausted before turn {turn} attempt {attempt_index}",
        ),
    )

    planner = ApiAgentLoop(
        model=FunctionModel(stream_function=respond),
        dashboard_events=NullDashboardEventSink(),
        stateless=True,
        no_images=True,
        timeout_s=10.0,
    )
    result = planner.solve(
        system_prompt=SYSTEM_PROMPT,
        user_message=TASK_PROMPT,
        toolkit=policy_tools,
        max_turns=4,
    )

    assert model_calls == 0
    assert fake_session.executed_code == []
    assert result.finish_result is None
    assert result.stop_reason == "wall_budget_exhausted"
    assert result.stop_info is not None
    assert result.stop_info["reason"] == "wall_budget_exhausted"
    assert result.stop_info["category"] == "timeout"
    assert result.stats["turns_used"] == 0
    assert result.stats["cells_executed"] == 0

    report = json.loads(
        (tmp_path / "stateless" / "report.json").read_text(encoding="utf-8")
    )
    assert report["stop_reason"] == "wall_budget_exhausted"


def test_stateless_retry_wall_budget_exhausted_stops_cleanly(tmp_path: Path) -> None:
    """When transient retry backoff exceeds remaining wall budget, stops with retry_wall_budget_exhausted."""
    policy_tools, _, fake_session, _ = _make_stateless_toolkit(
        tmp_path, include_image=False
    )
    attempts = 0

    async def respond(
        messages: list[Any], info: AgentInfo
    ) -> AsyncIterator[dict[int, DeltaToolCall]]:
        del messages, info
        nonlocal attempts
        attempts += 1
        raise ConnectionResetError("503 Service Unavailable")
        yield  # pragma: no cover

    planner = ApiAgentLoop(
        model=FunctionModel(stream_function=respond),
        dashboard_events=NullDashboardEventSink(),
        stateless=True,
        no_images=True,
        timeout_s=5.0,
        retry_backoffs_s=(60.0,),
    )
    result = planner.solve(
        system_prompt=SYSTEM_PROMPT,
        user_message=TASK_PROMPT,
        toolkit=policy_tools,
        max_turns=4,
    )

    assert attempts == 1
    assert fake_session.executed_code == []
    assert result.finish_result is None
    assert result.stop_reason == "retry_wall_budget_exhausted"
    assert result.error is not None
    assert "503 Service Unavailable" in result.error
    assert result.stop_info is not None
    assert result.stop_info["reason"] == "retry_wall_budget_exhausted"
    assert result.stop_info["category"] == "error"
    assert result.stop_info["allow_new_session"] is False
    assert result.stop_info["result_delivery_complete"] is False
    assert result.stop_info["error_preceded_cancel"] is True
    assert "503 Service Unavailable" in str(result.stop_info["detail"])

    turn1 = json.loads(
        (tmp_path / "stateless" / "turn_0001.json").read_text(encoding="utf-8")
    )
    assert turn1["turn"] == 1
    assert turn1["stop_reason"] == "retry_wall_budget_exhausted"
    assert turn1["code"] is None
    assert "503 Service Unavailable" in str(turn1["error"])


def test_stateless_context_budget_exceeded_short_circuits_with_zero_model_requests(
    tmp_path: Path,
) -> None:
    """wrap_node_run short-circuits with token_window_exceeded and zero model requests."""
    policy_tools, _, fake_session, _ = _make_stateless_toolkit(
        tmp_path, include_image=False
    )
    model_calls = 0

    async def respond(
        messages: list[Any], info: AgentInfo
    ) -> AsyncIterator[dict[int, DeltaToolCall]]:
        del messages, info
        nonlocal model_calls
        model_calls += 1
        yield _python_delta("robo.finish(status='success', summary='unreachable')")

    planner = ApiAgentLoop(
        model=FunctionModel(stream_function=respond),
        dashboard_events=NullDashboardEventSink(),
        stateless=True,
        no_images=True,
        context_window=10,
    )
    result = planner.solve(
        system_prompt=SYSTEM_PROMPT,
        user_message=TASK_PROMPT,
        toolkit=policy_tools,
        max_turns=4,
    )

    assert model_calls == 0
    assert fake_session.executed_code == []
    assert result.finish_result is None
    assert result.error is None
    assert result.stop_reason == "token_window_exceeded"
    assert result.stop_info is not None
    assert result.stop_info["reason"] == "token_window_exceeded"
    assert result.stop_info["category"] == "budget"
    assert "token_window_exceeded" in str(result.stop_info["detail"])

    from rpent.planner.stop import resolve_stop_info

    resolved = resolve_stop_info(
        result.stop_info,
        reason=result.stop_reason,
        error=result.error,
        finish_result=result.finish_result,
    )
    assert resolved["category"] == "budget"

    turn1 = json.loads(
        (tmp_path / "stateless" / "turn_0001.json").read_text(encoding="utf-8")
    )
    assert turn1["turn"] == 1
    assert turn1["stop_reason"] == "token_window_exceeded"
    assert turn1["code"] is None
    assert "token_window_exceeded" in str(turn1["error"])


def test_stateless_transient_retry_in_place_does_not_restart_agent_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Transient API failures retry in-place inside capabilities without restarting agent.run()."""
    policy_tools, _, fake_session, _ = _make_stateless_toolkit(
        tmp_path, include_image=False
    )
    agent_run_calls = 0
    orig_run = api_loop_module._ConversationAgent.run

    async def _spy_run(self: Any, *args: Any, **kwargs: Any) -> Any:
        nonlocal agent_run_calls
        agent_run_calls += 1
        return await orig_run(self, *args, **kwargs)

    monkeypatch.setattr(api_loop_module._ConversationAgent, "run", _spy_run)

    attempts = 0

    async def respond(
        messages: list[Any], info: AgentInfo
    ) -> AsyncIterator[dict[int, DeltaToolCall]]:
        del messages, info
        nonlocal attempts
        attempts += 1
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

    assert agent_run_calls == 1
    assert attempts == 3
    assert result.finish_result is not None
    assert result.stop_reason == "finish"
    assert result.stats["retries_used"] == 2
    assert result.stats["cells_executed"] == 1
    assert len(fake_session.executed_code) == 1


def test_stateless_wrap_model_request_retries_transient_error_in_place(
    tmp_path: Path,
) -> None:
    """StatelessCompaction.wrap_model_request retries transient failures via run_with_transient_retries."""
    policy_tools, _, _, _ = _make_stateless_toolkit(tmp_path, include_image=False)
    collector = ObservationCollector(
        policy_tools, no_images=True, policy_tools=policy_tools
    )
    retry_budget = RetryBudget(
        turn_timeout_s=30.0,
        max_retries=3,
        backoffs_s=(0.0, 0.0),
        jitter=False,
    )
    retry_stats = RetryStats()
    compaction = StatelessCompaction(
        policy_tools=policy_tools,
        observation_collector=collector,
        task_prompt=TASK_PROMPT,
        system_prompt=SYSTEM_PROMPT,
        retry_budget=retry_budget,
        retry_stats=retry_stats,
    )
    calls = 0

    async def _flaky_handler(_req_ctx: ModelRequestContext) -> ModelResponse:
        nonlocal calls
        calls += 1
        if calls <= 2:
            raise ConnectionResetError(f"503 Service Unavailable #{calls}")
        return ModelResponse(parts=[])

    req_ctx = ModelRequestContext(
        model=FunctionModel(lambda _m, _i: ModelResponse(parts=[])),
        messages=[],
        model_settings={},
        model_request_parameters=ModelRequestParameters(),
    )

    response = asyncio.run(
        compaction.wrap_model_request(
            SimpleNamespace(),  # type: ignore[arg-type]
            request_context=req_ctx,
            handler=_flaky_handler,
        )
    )

    assert isinstance(response, ModelResponse)
    assert calls == 3
    assert retry_stats.retries_used == 2
    assert len(retry_stats.attempts) == 3
    compaction.close()


def test_stateless_stats_cells_executed_and_underlying_robo_tool_calls(
    tmp_path: Path,
) -> None:
    """stats separates cells_executed from underlying robo.* tool_calls and tracks retry counters."""
    policy_tools, _, _, _ = _make_stateless_toolkit(tmp_path, include_image=False)
    turn_idx = 0

    async def respond(
        messages: list[Any], info: AgentInfo
    ) -> AsyncIterator[dict[int, DeltaToolCall]]:
        del messages, info
        nonlocal turn_idx
        turn_idx += 1
        if turn_idx == 1:
            yield _python_delta("robo.observe()\nrobo.observe()")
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
        max_turns=5,
    )

    assert result.stop_reason == "finish"
    assert result.stats["turns_used"] == 2
    assert result.stats["cells_executed"] == 2
    assert result.stats["tool_calls"] == 3
    assert result.stats["retries_used"] == 0
    assert result.stats["capacity_fast_retries"] == 0
    assert result.stats["requests"] >= 2


def test_stateless_tool_limit_short_circuits_after_max_turns(tmp_path: Path) -> None:
    """Reaching max_turns short-circuits cleanly with stop_reason='tool_limit'."""
    policy_tools, _, fake_session, _ = _make_stateless_toolkit(
        tmp_path, include_image=False
    )
    model_calls = 0

    async def respond(
        messages: list[Any], info: AgentInfo
    ) -> AsyncIterator[dict[int, DeltaToolCall]]:
        del messages, info
        nonlocal model_calls
        model_calls += 1
        yield _python_delta("robo.observe()")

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
        max_turns=2,
    )

    assert model_calls == 2
    assert len(fake_session.executed_code) == 2
    assert result.finish_result is None
    assert result.stop_reason == "tool_limit"
    assert result.stop_info is not None
    assert result.stop_info["reason"] == "tool_limit"
    assert result.stop_info["category"] == "budget"
    assert result.stats["cells_executed"] == 2
    assert result.stats["tool_calls"] == 2


def test_stateless_direct_before_model_request_fallback_and_extra_body_merge(
    tmp_path: Path,
) -> None:
    """before_model_request works standalone without wrap_node_run and merges extra_body dicts."""
    policy_tools, _, _, _ = _make_stateless_toolkit(tmp_path, include_image=True)
    collector = ObservationCollector(
        policy_tools, no_images=False, policy_tools=policy_tools
    )
    compaction = StatelessCompaction(
        policy_tools=policy_tools,
        observation_collector=collector,
        task_prompt=TASK_PROMPT,
        system_prompt=SYSTEM_PROMPT,
        model_overrides=ModelRequestOverrides(extra_body={"override_key": 2}),
        output_dir=tmp_path,
    )
    req_ctx = ModelRequestContext(
        model=FunctionModel(lambda _m, _i: ModelResponse(parts=[])),
        messages=[],
        model_settings={"extra_body": {"existing_key": 1}},  # type: ignore[arg-type]
        model_request_parameters=ModelRequestParameters(),
    )

    updated = asyncio.run(
        compaction.before_model_request(
            SimpleNamespace(),  # type: ignore[arg-type]
            req_ctx,
        )
    )

    assert compaction.turn == 1
    assert len(updated.messages) == 1
    assert updated.model_settings is not None
    assert updated.model_settings["extra_body"] == {
        "existing_key": 1,
        "override_key": 2,
    }
    saved_images = list((tmp_path / "stateless" / "input-images").glob("*.png"))
    assert len(saved_images) == 1
    compaction.close()


def test_stateless_omit_reasoning_effort_with_extra_body_reasoning_effort_succeeds(
    tmp_path: Path,
) -> None:
    """Matching extra_body.reasoning_effort succeeds end-to-end; omitted or mismatched rejects."""
    policy_tools, _, _, _ = _make_stateless_toolkit(tmp_path, include_image=False)
    seen_infos: list[AgentInfo] = []

    async def respond(
        messages: list[Any], info: AgentInfo
    ) -> AsyncIterator[dict[int, DeltaToolCall]]:
        del messages
        seen_infos.append(info)
        yield _python_delta("robo.finish(status='success', summary='reasoning ok')")

    allowed_overrides = ModelRequestOverrides(
        omit_reasoning_effort=False,
        extra_body={"reasoning_effort": "high"},
    )
    planner = ApiAgentLoop(
        model=FunctionModel(stream_function=respond),
        dashboard_events=NullDashboardEventSink(),
        reasoning_effort="high",
        stateless=True,
        no_images=True,
        model_overrides=allowed_overrides,
    )
    result = planner.solve(
        system_prompt=SYSTEM_PROMPT,
        user_message=TASK_PROMPT,
        toolkit=policy_tools,
        max_turns=3,
    )

    assert result.finish_result is not None
    assert result.stop_reason == "finish"
    assert len(seen_infos) == 1
    assert seen_infos[0].model_settings is not None
    assert seen_infos[0].model_settings.get("extra_body") == {
        "reasoning_effort": "high"
    }

    # When omit_reasoning_effort=True, extra_body.reasoning_effort conflicts and raises ValueError.
    with pytest.raises(ValueError, match="omit_reasoning_effort=true"):
        ApiAgentLoop(
            model=FunctionModel(stream_function=respond),
            dashboard_events=NullDashboardEventSink(),
            reasoning_effort="high",
            stateless=True,
            no_images=True,
            model_overrides=ModelRequestOverrides(
                omit_reasoning_effort=True,
                extra_body={"reasoning_effort": "high"},
            ),
        )

    # When extra_body.reasoning_effort differs from reasoning_effort, raises ValueError.
    with pytest.raises(ValueError, match="extra_body.reasoning_effort conflicts"):
        ApiAgentLoop(
            model=FunctionModel(stream_function=respond),
            dashboard_events=NullDashboardEventSink(),
            reasoning_effort="low",
            stateless=True,
            no_images=True,
            model_overrides=ModelRequestOverrides(
                extra_body={"reasoning_effort": "high"},
            ),
        )


def test_stateless_native_finish_short_circuits_with_zero_model_requests(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """ObservationSnapshot(native_finish=...) short-circuits with 0 model requests."""
    policy_tools, _, fake_session, _ = _make_stateless_toolkit(
        tmp_path, include_image=False
    )
    model_calls = 0

    async def respond(
        messages: list[Any], info: AgentInfo
    ) -> AsyncIterator[dict[int, DeltaToolCall]]:
        del messages, info
        nonlocal model_calls
        model_calls += 1
        yield _python_delta("robo.finish(status='success', summary='unreachable')")

    native_payload = {"_finish": True, "status": "success"}
    monkeypatch.setattr(
        ObservationCollector,
        "collect",
        lambda self: ObservationSnapshot(
            state=None,
            text="",
            native_finish=native_payload,
        ),
    )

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

    assert model_calls == 0
    assert fake_session.executed_code == []
    assert result.stop_reason == "native_task_success"
    assert result.finish_result == native_payload
    assert result.error is None
    assert result.stop_info is not None
    assert result.stop_info["reason"] == "native_task_success"
    assert result.stop_info["category"] == "finish"


def test_stateless_observation_error_short_circuits_with_host_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """ObservationSnapshot(is_error=True, error=...) short-circuits with stop_reason='host_error'."""
    policy_tools, _, fake_session, _ = _make_stateless_toolkit(
        tmp_path, include_image=False
    )
    model_calls = 0

    async def respond(
        messages: list[Any], info: AgentInfo
    ) -> AsyncIterator[dict[int, DeltaToolCall]]:
        del messages, info
        nonlocal model_calls
        model_calls += 1
        yield _python_delta("robo.finish(status='success', summary='unreachable')")

    monkeypatch.setattr(
        ObservationCollector,
        "collect",
        lambda self: ObservationSnapshot(
            state=None,
            text="",
            is_error=True,
            error="camera offline",
            execution_uncertain=True,
        ),
    )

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

    assert model_calls == 0
    assert fake_session.executed_code == []
    assert result.finish_result is None
    assert result.stop_reason == "host_error"
    assert result.error == "camera offline"
    assert result.stop_info is not None
    assert result.stop_info["reason"] == "host_error"
    assert result.stop_info["category"] == "error"
    assert result.stop_info["detail"] == "camera offline"
    assert result.stop_info["execution_certain"] is False


def test_stateless_compaction_delegates_to_apply_model_request_overrides(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """StatelessCompaction._apply_model_overrides delegates extra_body merging to apply_model_request_overrides."""
    import rpent.planner.stateless.compaction as compaction_module

    policy_tools, _, _, _ = _make_stateless_toolkit(tmp_path, include_image=False)
    collector = ObservationCollector(
        policy_tools, no_images=True, policy_tools=policy_tools
    )
    calls: list[tuple[Any, Any]] = []
    real_apply = compaction_module.apply_model_request_overrides

    def _spy_apply(settings: Any, overrides: Any) -> dict[str, Any]:
        calls.append((dict(settings), overrides))
        return real_apply(settings, overrides)

    monkeypatch.setattr(compaction_module, "apply_model_request_overrides", _spy_apply)

    overrides = ModelRequestOverrides(
        temperature=0.3,
        extra_body={"override_key": "yes"},
    )
    compaction = StatelessCompaction(
        policy_tools=policy_tools,
        observation_collector=collector,
        task_prompt=TASK_PROMPT,
        system_prompt=SYSTEM_PROMPT,
        model_overrides=overrides,
    )
    req_ctx = ModelRequestContext(
        model=FunctionModel(lambda _m, _i: ModelResponse(parts=[])),
        messages=[],
        model_settings={"extra_body": {"base_key": 1}},  # type: ignore[arg-type]
        model_request_parameters=ModelRequestParameters(),
    )

    updated = asyncio.run(
        compaction.before_model_request(
            SimpleNamespace(),  # type: ignore[arg-type]
            req_ctx,
        )
    )

    assert len(calls) == 1
    assert calls[0][1] == overrides
    assert updated.model_settings is not None
    assert updated.model_settings["temperature"] == 0.3
    assert updated.model_settings["parallel_tool_calls"] is False
    assert updated.model_settings["extra_body"] == {
        "base_key": 1,
        "override_key": "yes",
    }
    compaction.close()


def test_stateless_tool_choice_auto_adapts_system_prompt(tmp_path: Path) -> None:
    """tool_choice='auto' calls adapt_stateless_system_prompt(transport='api', python_tool_format=True)."""
    from rpent.prompt.stateless_code import adapt_stateless_system_prompt

    policy_tools, _, _, _ = _make_stateless_toolkit(tmp_path, include_image=False)
    seen_system_prompts: list[str] = []

    async def respond(
        messages: list[Any], info: AgentInfo
    ) -> AsyncIterator[dict[int, DeltaToolCall]]:
        del info
        sys_parts = [p for p in messages[0].parts if isinstance(p, SystemPromptPart)]
        assert len(sys_parts) == 1
        seen_system_prompts.append(sys_parts[0].content)
        yield _python_delta("robo.finish(status='success', summary='auto prompt ok')")

    expected_prompt = adapt_stateless_system_prompt(
        SYSTEM_PROMPT, transport="api", python_tool_format=True
    )
    assert expected_prompt != SYSTEM_PROMPT

    planner = ApiAgentLoop(
        model=FunctionModel(stream_function=respond),
        dashboard_events=NullDashboardEventSink(),
        stateless=True,
        no_images=True,
        model_overrides=ModelRequestOverrides(tool_choice="auto"),
    )
    result = planner.solve(
        system_prompt=SYSTEM_PROMPT,
        user_message=TASK_PROMPT,
        toolkit=policy_tools,
        max_turns=3,
    )

    assert result.finish_result is not None
    assert seen_system_prompts == [expected_prompt]
    saved_prompt = (tmp_path / "stateless" / "system_prompt.txt").read_text(
        encoding="utf-8"
    )
    assert saved_prompt == expected_prompt


def test_stateless_single_retry_attempt_entry_per_model_request(
    tmp_path: Path,
) -> None:
    """report.json['retry_attempts'] logs exactly one entry per model request attempt."""
    policy_tools, _, _, _ = _make_stateless_toolkit(tmp_path, include_image=False)
    calls = 0

    async def respond(
        messages: list[Any], info: AgentInfo
    ) -> AsyncIterator[dict[int, DeltaToolCall]]:
        del messages, info
        nonlocal calls
        calls += 1
        if calls == 1:
            raise ConnectionResetError("503 Service Unavailable")
        if calls == 2:
            yield _python_delta("robo.observe()")
        else:
            yield _python_delta("robo.finish(status='success', summary='done')")

    planner = ApiAgentLoop(
        model=FunctionModel(stream_function=respond),
        dashboard_events=NullDashboardEventSink(),
        stateless=True,
        no_images=True,
        retry_backoffs_s=(0.0,),
    )
    result = planner.solve(
        system_prompt=SYSTEM_PROMPT,
        user_message=TASK_PROMPT,
        toolkit=policy_tools,
        max_turns=4,
    )

    assert calls == 3
    assert result.stop_reason == "finish"
    assert result.stats["retries_used"] == 1
    report = json.loads(
        (tmp_path / "stateless" / "report.json").read_text(encoding="utf-8")
    )
    retry_attempts = report["retry_attempts"]
    assert len(retry_attempts) == 3
    assert [(a["turn"], a["attempt"], a["status"]) for a in retry_attempts] == [
        (1, 1, "error"),
        (1, 2, "ok"),
        (2, 1, "ok"),
    ]


def test_stateless_execution_uncertain_propagates_to_final_stop_info(
    tmp_path: Path,
) -> None:
    """policy_tools.execution_uncertain=True forces execution_certain=False on final stop_info."""
    # Case 1: finish path
    policy_tools, _, _, _ = _make_stateless_toolkit(
        tmp_path / "finish_case", include_image=False
    )
    policy_tools._execution_uncertain = True

    async def respond_finish(
        messages: list[Any], info: AgentInfo
    ) -> AsyncIterator[dict[int, DeltaToolCall]]:
        del messages, info
        yield _python_delta("robo.finish(status='success', summary='done')")

    planner = ApiAgentLoop(
        model=FunctionModel(stream_function=respond_finish),
        dashboard_events=NullDashboardEventSink(),
        stateless=True,
        no_images=True,
    )
    res_finish = planner.solve(
        system_prompt=SYSTEM_PROMPT,
        user_message=TASK_PROMPT,
        toolkit=policy_tools,
        max_turns=4,
    )
    assert res_finish.stop_reason == "finish"
    assert res_finish.stop_info is not None
    assert res_finish.stop_info["execution_certain"] is False
    assert res_finish.stop_info["allow_new_session"] is False

    # Case 2: planner_error path
    policy_tools2, _, _, _ = _make_stateless_toolkit(
        tmp_path / "error_case", include_image=False
    )
    policy_tools2._execution_uncertain = True

    async def respond_err(
        messages: list[Any], info: AgentInfo
    ) -> AsyncIterator[dict[int, DeltaToolCall]]:
        del messages, info
        raise RuntimeError("401 Unauthorized")
        yield  # pragma: no cover

    planner2 = ApiAgentLoop(
        model=FunctionModel(stream_function=respond_err),
        dashboard_events=NullDashboardEventSink(),
        stateless=True,
        no_images=True,
    )
    res_err = planner2.solve(
        system_prompt=SYSTEM_PROMPT,
        user_message=TASK_PROMPT,
        toolkit=policy_tools2,
        max_turns=4,
    )
    assert res_err.stop_reason == "planner_error"
    assert res_err.stop_info is not None
    assert res_err.stop_info["execution_certain"] is False
    assert res_err.stop_info["allow_new_session"] is False

    turn1 = json.loads(
        (tmp_path / "error_case" / "stateless" / "turn_0001.json").read_text(
            encoding="utf-8"
        )
    )
    assert turn1["turn"] == 1
    assert turn1["stop_reason"] == "planner_error"
    assert turn1["code"] is None
    assert "401 Unauthorized" in str(turn1["error"])


def test_stateless_observe_cancelled_stops_as_cancelled_and_writes_turn_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """ObservationSnapshot(cancelled=True) stops cleanly with reason='cancelled'."""
    policy_tools, _, fake_session, _ = _make_stateless_toolkit(
        tmp_path, include_image=False
    )
    model_calls = 0

    async def respond(
        messages: list[Any], info: AgentInfo
    ) -> AsyncIterator[dict[int, DeltaToolCall]]:
        del messages, info
        nonlocal model_calls
        model_calls += 1
        yield _python_delta("robo.finish(status='success', summary='unreachable')")

    monkeypatch.setattr(
        ObservationCollector,
        "collect",
        lambda self: ObservationSnapshot(
            state={},
            text="observation cancelled",
            is_error=False,
            error="observation cancelled",
            cancelled=True,
        ),
    )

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

    assert model_calls == 0
    assert fake_session.executed_code == []
    assert result.finish_result is None
    assert result.error is None
    assert result.stop_reason == "cancelled"
    assert result.stop_info is not None
    assert result.stop_info["reason"] == "cancelled"
    assert result.stop_info["category"] == "cancelled"
    assert result.stop_info["process_interrupted"] is True
    assert result.stop_info["allow_new_session"] is False

    turn1 = json.loads(
        (tmp_path / "stateless" / "turn_0001.json").read_text(encoding="utf-8")
    )
    assert turn1["turn"] == 1
    assert turn1["stop_reason"] == "cancelled"
    assert turn1["code"] is None


def test_stateless_native_finish_preserves_execution_state_unknown_stop_reason(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """ObservationSnapshot with native_finish and native_stop_reason='execution_state_unknown' preserves it."""
    policy_tools, _, fake_session, _ = _make_stateless_toolkit(
        tmp_path, include_image=False
    )
    model_calls = 0

    async def respond(
        messages: list[Any], info: AgentInfo
    ) -> AsyncIterator[dict[int, DeltaToolCall]]:
        del messages, info
        nonlocal model_calls
        model_calls += 1
        yield _python_delta("robo.finish(status='success', summary='unreachable')")

    native_payload = {
        "_finish": True,
        "status": "error",
        "stop_reason": "execution_state_unknown",
        "summary": "hardware state diverged",
    }
    monkeypatch.setattr(
        ObservationCollector,
        "collect",
        lambda self: ObservationSnapshot(
            state={},
            text="{}",
            native_finish=native_payload,
            native_stop_reason="execution_state_unknown",
        ),
    )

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

    assert model_calls == 0
    assert fake_session.executed_code == []
    assert result.finish_result is None
    assert result.stop_reason == "execution_state_unknown"
    assert result.stop_info is not None
    assert result.stop_info["reason"] == "execution_state_unknown"
    assert result.stop_info["category"] == "error"
    assert result.stop_info["execution_certain"] is False
    assert result.stop_info["error_preceded_cancel"] is True
    assert result.stop_info["allow_new_session"] is False

    turn1 = json.loads(
        (tmp_path / "stateless" / "turn_0001.json").read_text(encoding="utf-8")
    )
    assert turn1["turn"] == 1
    assert turn1["stop_reason"] == "execution_state_unknown"
    assert turn1["code"] is None


def test_stateless_in_turn_repair_exceeding_context_window_stops_cleanly(
    tmp_path: Path,
) -> None:
    """In-turn repair payload exceeding context_window stops with token_window_exceeded."""
    policy_tools, _, fake_session, _ = _make_stateless_toolkit(
        tmp_path, include_image=False
    )
    calls = 0

    async def respond(
        messages: list[Any], info: AgentInfo
    ) -> AsyncIterator[dict[int, DeltaToolCall]]:
        del messages, info
        nonlocal calls
        calls += 1
        # Turn 1 returns syntactically invalid code large enough that base + repair_tail > context_window.
        huge_broken = "def broken(:\n" + ("# " + "x" * 100 + "\n") * 40
        yield _python_delta(huge_broken)

    planner = ApiAgentLoop(
        model=FunctionModel(stream_function=respond),
        dashboard_events=NullDashboardEventSink(),
        stateless=True,
        no_images=True,
        context_window=600,
    )
    result = planner.solve(
        system_prompt=SYSTEM_PROMPT,
        user_message=TASK_PROMPT,
        toolkit=policy_tools,
        max_turns=4,
    )

    assert calls == 1
    assert fake_session.executed_code == []
    assert result.finish_result is None
    assert result.error is None
    assert result.stop_reason == "token_window_exceeded"
    assert result.stop_info is not None
    assert result.stop_info["reason"] == "token_window_exceeded"
    assert result.stop_info["category"] == "budget"

    turn1 = json.loads(
        (tmp_path / "stateless" / "turn_0001.json").read_text(encoding="utf-8")
    )
    assert turn1["turn"] == 1
    assert turn1["stop_reason"] == "token_window_exceeded"
    assert turn1["code"] is None


def test_stateless_timeout_s_none_disables_wall_cap_and_validates_bad_values(
    tmp_path: Path,
) -> None:
    """ApiAgentLoop(stateless=True, timeout_s=None) has no wall cap and rejects non-finite/non-positive values."""
    policy_tools, _, _, _ = _make_stateless_toolkit(tmp_path, include_image=False)
    seen_timeouts: list[Any] = []

    async def respond(
        messages: list[Any], info: AgentInfo
    ) -> AsyncIterator[dict[int, DeltaToolCall]]:
        del messages
        seen_timeouts.append(
            info.model_settings.get("timeout") if info.model_settings else None
        )
        yield _python_delta("robo.finish(status='success', summary='no wall cap')")

    planner = ApiAgentLoop(
        model=FunctionModel(stream_function=respond),
        dashboard_events=NullDashboardEventSink(),
        stateless=True,
        no_images=True,
        timeout_s=None,
        turn_timeout_s=123.0,
    )
    assert planner.timeout_s is None
    result = planner.solve(
        system_prompt=SYSTEM_PROMPT,
        user_message=TASK_PROMPT,
        toolkit=policy_tools,
        max_turns=3,
    )
    assert result.stop_reason == "finish"
    assert result.finish_result is not None
    assert len(seen_timeouts) == 1
    assert seen_timeouts[0] is not None
    assert 120.0 <= float(seen_timeouts[0]) <= 123.0

    for bad_timeout in (0, -5, float("nan"), float("inf")):
        with pytest.raises(ValueError, match="timeout_s"):
            ApiAgentLoop(
                model=FunctionModel(stream_function=respond),
                dashboard_events=NullDashboardEventSink(),
                stateless=True,
                timeout_s=bad_timeout,
            )


def test_stateless_clamped_wall_timeout_classifies_by_executed_cells(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Clamped wall timeout with 0 cells is retry_wall_budget_exhausted; with >=1 cell is clean wall_budget_exhausted."""
    # Case 1: 0 cells executed -> retry_wall_budget_exhausted (category="error", error!=None).
    policy_tools1, _, _, _ = _make_stateless_toolkit(
        tmp_path / "zero_cells", include_image=False
    )
    timed_out1 = False

    monkeypatch.setattr(
        RetryBudget,
        "remaining_wall_s",
        lambda self: 0.0 if timed_out1 else 5.0,
    )

    async def timeout_on_turn1(
        messages: list[Any], info: AgentInfo
    ) -> AsyncIterator[dict[int, DeltaToolCall]]:
        del messages, info
        nonlocal timed_out1
        timed_out1 = True
        raise TimeoutError("request timed out at clamped wall boundary")
        yield  # pragma: no cover

    planner1 = ApiAgentLoop(
        model=FunctionModel(stream_function=timeout_on_turn1),
        dashboard_events=NullDashboardEventSink(),
        stateless=True,
        no_images=True,
        timeout_s=20.0,
        turn_timeout_s=60.0,
        retry_backoffs_s=(0.0,),
    )
    res1 = planner1.solve(
        system_prompt=SYSTEM_PROMPT,
        user_message=TASK_PROMPT,
        toolkit=policy_tools1,
        max_turns=4,
    )
    assert res1.stop_reason == "retry_wall_budget_exhausted"
    assert res1.stop_info is not None
    assert res1.stop_info["category"] == "error"
    assert res1.error is not None

    # Case 2: >=1 cell executed -> clean wall_budget_exhausted (category="timeout", error=None).
    policy_tools2, _, _, _ = _make_stateless_toolkit(
        tmp_path / "one_cell", include_image=False
    )
    turn2_calls = 0

    def _remaining_case2(self: RetryBudget) -> float:
        del self
        return 5.0 if turn2_calls < 2 else 0.0

    monkeypatch.setattr(RetryBudget, "remaining_wall_s", _remaining_case2)

    async def succeed_then_timeout(
        messages: list[Any], info: AgentInfo
    ) -> AsyncIterator[dict[int, DeltaToolCall]]:
        del messages, info
        nonlocal turn2_calls
        turn2_calls += 1
        if turn2_calls == 1:
            yield _python_delta("robo.observe()")
            return
        raise TimeoutError("request timed out at clamped wall boundary")

    planner2 = ApiAgentLoop(
        model=FunctionModel(stream_function=succeed_then_timeout),
        dashboard_events=NullDashboardEventSink(),
        stateless=True,
        no_images=True,
        timeout_s=20.0,
        turn_timeout_s=60.0,
        retry_backoffs_s=(0.0,),
    )
    res2 = planner2.solve(
        system_prompt=SYSTEM_PROMPT,
        user_message=TASK_PROMPT,
        toolkit=policy_tools2,
        max_turns=4,
    )
    assert res2.stop_reason == "wall_budget_exhausted"
    assert res2.stop_info is not None
    assert res2.stop_info["category"] == "timeout"
    assert res2.stop_info["detail"] is not None
    assert res2.error is None


def test_stateless_pre_tool_execute_schema_validation_repairs_in_same_turn(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Pre-wrap_tool_execute schema/JSON validation failure stays in-turn without re-observing."""
    policy_tools, _, fake_session, _ = _make_stateless_toolkit(
        tmp_path, include_image=False
    )
    observe_calls = 0
    real_collect = ObservationCollector.collect

    def _spy_collect(self: ObservationCollector) -> ObservationSnapshot:
        nonlocal observe_calls
        observe_calls += 1
        return real_collect(self)

    monkeypatch.setattr(ObservationCollector, "collect", _spy_collect)
    seen_messages: list[list[Any]] = []

    async def respond(
        messages: list[Any], info: AgentInfo
    ) -> AsyncIterator[dict[int, DeltaToolCall]]:
        del info
        seen_messages.append(list(messages))
        if len(seen_messages) == 1:
            # Missing required `code` field -> rejected by Pydantic AI before wrap_tool_execute.
            yield {
                0: DeltaToolCall(
                    name="python",
                    json_args=json.dumps({"wrong_key": 123}),
                )
            }
        else:
            yield _python_delta("robo.finish(status='success', summary='schema fixed')")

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

    assert len(seen_messages) == 2
    assert observe_calls == 1
    assert result.stop_reason == "finish"
    assert result.finish_result is not None
    assert result.stats["turns_used"] == 1
    assert result.stats["cells_executed"] == 1
    assert len(fake_session.executed_code) == 1

    # Repair request preserves base prompt + invalid ModelResponse + RetryPromptPart on same turn 1.
    repair_msgs = seen_messages[1]
    assert len(repair_msgs) == 3
    prompt2, _ = _extract_user_text_and_images(repair_msgs[0])
    assert _parse_current_context(prompt2)["turn"] == 1
    assert isinstance(repair_msgs[1], ModelResponse)
    assert isinstance(repair_msgs[2], ModelRequest)
    retry_parts = [p for p in repair_msgs[2].parts if isinstance(p, RetryPromptPart)]
    assert len(retry_parts) == 1


def test_stateless_before_model_request_detects_unconsumed_trailing_retry_pair(
    tmp_path: Path,
) -> None:
    """Direct before_model_request detects trailing (ModelResponse, RetryPromptPart) and stays in-turn."""
    policy_tools, _, _, _ = _make_stateless_toolkit(tmp_path, include_image=False)
    collector = ObservationCollector(
        policy_tools, no_images=True, policy_tools=policy_tools
    )
    compaction = StatelessCompaction(
        policy_tools=policy_tools,
        observation_collector=collector,
        task_prompt=TASK_PROMPT,
        system_prompt=SYSTEM_PROMPT,
    )
    dummy_model = FunctionModel(lambda _m, _i: ModelResponse(parts=[]))
    req_ctx1 = ModelRequestContext(
        model=dummy_model,
        messages=[],
        model_settings={},
        model_request_parameters=ModelRequestParameters(),
    )
    asyncio.run(
        compaction.before_model_request(SimpleNamespace(), req_ctx1)  # type: ignore[arg-type]
    )
    assert compaction.turn == 1

    bad_response = ModelResponse(
        parts=[ToolCallPart(tool_name="python", args='{"code": ', tool_call_id="c1")]
    )
    retry_req = ModelRequest(
        parts=[
            RetryPromptPart(
                content="Invalid JSON arguments",
                tool_name="python",
                tool_call_id="c1",
            )
        ]
    )
    req_ctx2 = ModelRequestContext(
        model=dummy_model,
        messages=[*req_ctx1.messages, bad_response, retry_req],
        model_settings={},
        model_request_parameters=ModelRequestParameters(),
    )
    updated = asyncio.run(
        compaction.before_model_request(SimpleNamespace(), req_ctx2)  # type: ignore[arg-type]
    )
    assert compaction.turn == 1
    assert len(updated.messages) == 3
    assert updated.messages[1] == bad_response
    assert updated.messages[2] == retry_req
    compaction.close()


def test_stateless_repair_exhaustion_terminates_as_error_without_no_code_retries(
    tmp_path: Path,
) -> None:
    """Exhausting syntax/validation repairs terminates immediately with category='error' (no 16x amplification)."""
    policy_tools, _, fake_session, _ = _make_stateless_toolkit(
        tmp_path, include_image=False
    )
    calls = 0

    async def respond(
        messages: list[Any], info: AgentInfo
    ) -> AsyncIterator[dict[int, DeltaToolCall]]:
        del messages, info
        nonlocal calls
        calls += 1
        yield _python_delta("def still_broken(:\n    pass")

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

    # 1 initial attempt + 3 repair attempts = 4 total requests (NOT 4 * 4 = 16).
    assert calls == 4
    assert fake_session.executed_code == []
    assert result.finish_result is None
    assert result.stop_reason == "model_returned_without_code"
    assert result.error is not None
    assert "3 repair attempt(s)" in result.error
    assert result.stop_info is not None
    assert result.stop_info["category"] == "error"
    assert result.stats["turns_used"] == 1
    assert result.stats["cells_executed"] == 0


def test_stateless_in_turn_repair_shares_single_turn_deadline(tmp_path: Path) -> None:
    """In-turn repair attempts share the remaining turn_timeout_s budget instead of getting fresh budgets."""
    policy_tools, _, _, _ = _make_stateless_toolkit(tmp_path, include_image=False)
    observed_timeouts: list[float] = []

    async def respond(
        messages: list[Any], info: AgentInfo
    ) -> AsyncIterator[dict[int, DeltaToolCall]]:
        del messages
        assert info.model_settings is not None
        observed_timeouts.append(float(info.model_settings["timeout"]))
        if len(observed_timeouts) == 1:
            await asyncio.sleep(0.15)
            yield _python_delta("def broken(:\n    pass")
        else:
            yield _python_delta("robo.finish(status='success', summary='ok')")

    planner = ApiAgentLoop(
        model=FunctionModel(stream_function=respond),
        dashboard_events=NullDashboardEventSink(),
        stateless=True,
        no_images=True,
        timeout_s=None,
        turn_timeout_s=2.0,
    )
    result = planner.solve(
        system_prompt=SYSTEM_PROMPT,
        user_message=TASK_PROMPT,
        toolkit=policy_tools,
        max_turns=4,
    )

    assert result.stop_reason == "finish"
    assert len(observed_timeouts) == 2
    assert observed_timeouts[1] < observed_timeouts[0] - 0.1


def test_stateless_prior_host_error_preserved_over_subsequent_cancellation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A prior host_error recorded by StatelessCompaction is preserved over subsequent cancellation."""
    policy_tools, _, _, _ = _make_stateless_toolkit(tmp_path, include_image=False)

    async def respond(
        messages: list[Any], info: AgentInfo
    ) -> AsyncIterator[dict[int, DeltaToolCall]]:
        del messages, info
        yield _python_delta("robo.finish(status='success', summary='unreachable')")

    monkeypatch.setattr(
        ObservationCollector,
        "collect",
        lambda self: ObservationSnapshot(
            state=None,
            text="",
            is_error=True,
            error="robot controller fault",
        ),
    )

    orig_run_conversation = api_loop_module._Session._run_conversation

    async def _cancel_after_host_error(
        self: api_loop_module._Session, agent: Any, prompt: str
    ) -> None:
        await orig_run_conversation(self, agent, prompt)
        # Simulate cancellation arriving right after host_error was recorded.
        self.stop_reason = "cancelled"

    monkeypatch.setattr(
        api_loop_module._Session, "_run_conversation", _cancel_after_host_error
    )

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

    assert result.stop_reason == "host_error"
    assert result.error == "robot controller fault"
    assert result.stop_info is not None
    assert result.stop_info["reason"] == "host_error"
    assert result.stop_info["category"] == "error"
    assert result.stop_info["error_preceded_cancel"] is True
    assert result.stop_info["allow_new_session"] is False


def test_stateless_robot_side_interrupted_cell_stops_loop_cleanly(
    tmp_path: Path,
) -> None:
    """A robot-side interrupted cell stops the stateless API loop with cancelled and clears finish_result."""
    policy_tools, _, fake_session, _ = _make_stateless_toolkit(
        tmp_path, include_image=False
    )

    def _interrupted_execute(code: str, *, timeout_s: float) -> dict[str, Any]:
        del timeout_s
        fake_session.cell += 1
        fake_session.executed_code.append(code)
        return {
            "cell": fake_session.cell,
            "namespace_epoch": fake_session.namespace_epoch,
            "stdout": "",
            "stderr": "",
            "exception": "KeyboardInterrupt: e-stop pressed",
            "interrupted": True,
            "timed_out": False,
            "namespace_reset": False,
        }

    fake_session.execute = _interrupted_execute  # type: ignore[method-assign]
    calls = 0

    async def respond(
        messages: list[Any], info: AgentInfo
    ) -> AsyncIterator[dict[int, DeltaToolCall]]:
        del messages, info
        nonlocal calls
        calls += 1
        yield _python_delta("robo.observe()")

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

    assert calls == 1
    assert result.finish_result is None
    assert result.stop_reason == "cancelled"
    assert result.stop_info is not None
    assert result.stop_info["reason"] == "cancelled"
    assert result.stop_info["category"] == "cancelled"
    assert result.stop_info["process_interrupted"] is True
    assert result.stop_info["result_delivery_complete"] is False
    assert result.stop_info["allow_new_session"] is False


def test_stateless_clean_wall_budget_exhausted_keeps_error_none_and_timeout_category(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Clean wall_budget_exhausted keeps PlannerResult.error=None so resolve_stop_info preserves category='timeout'."""
    from rpent.planner.stop import resolve_stop_info

    policy_tools, _, _, _ = _make_stateless_toolkit(tmp_path, include_image=False)

    async def respond(
        messages: list[Any], info: AgentInfo
    ) -> AsyncIterator[dict[int, DeltaToolCall]]:
        del messages, info
        yield _python_delta("robo.finish(status='success', summary='unreachable')")

    monkeypatch.setattr(
        RetryBudget,
        "compute_attempt_timeout_s",
        lambda self, *, turn=None, attempt_index=1: (
            None,
            f"episode wall budget 10s exhausted before turn {turn} attempt {attempt_index}",
        ),
    )

    planner = ApiAgentLoop(
        model=FunctionModel(stream_function=respond),
        dashboard_events=NullDashboardEventSink(),
        stateless=True,
        no_images=True,
        timeout_s=10.0,
    )
    result = planner.solve(
        system_prompt=SYSTEM_PROMPT,
        user_message=TASK_PROMPT,
        toolkit=policy_tools,
        max_turns=4,
    )

    assert result.stop_reason == "wall_budget_exhausted"
    assert result.error is None
    assert result.stop_info is not None
    assert result.stop_info["category"] == "timeout"
    assert "episode wall budget" in str(result.stop_info["detail"])

    resolved = resolve_stop_info(
        result.stop_info,
        reason=result.stop_reason,
        error=result.error,
        finish_result=result.finish_result,
    )
    assert resolved["category"] == "timeout"


def test_stateless_submission_cell_id_aligns_with_history_after_no_code_retry(
    tmp_path: Path,
) -> None:
    """submissions/turn_NNNN.json uses 6-digit cell_id matching HistoryStore even after a no-code retry turn."""
    policy_tools, _, _, _ = _make_stateless_toolkit(tmp_path, include_image=False)
    calls = 0

    async def respond(
        messages: list[Any], info: AgentInfo
    ) -> AsyncIterator[str | dict[int, DeltaToolCall]]:
        del messages, info
        nonlocal calls
        calls += 1
        if calls == 1:
            yield "I will think first without calling python."
        elif calls == 2:
            yield _python_delta("robo.observe()")
        else:
            yield _python_delta("robo.finish(status='success', summary='aligned')")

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

    assert result.stop_reason == "finish"
    sub_dir = tmp_path / "stateless" / "submissions"
    # Turn 1 was plain text (no submission). Turn 2 executed cell_000001; Turn 3 executed cell_000002.
    assert not (sub_dir / "turn_0001.json").exists()
    turn2_sub = json.loads((sub_dir / "turn_0002.json").read_text(encoding="utf-8"))
    turn3_sub = json.loads((sub_dir / "turn_0003.json").read_text(encoding="utf-8"))
    assert turn2_sub["receipt"]["cell_id"] == "cell_000001"
    assert turn3_sub["receipt"]["cell_id"] == "cell_000002"
    # Intermediate no-code retry turn persists a lightweight turn_0001.json record.
    turn1_artifact = json.loads(
        (tmp_path / "stateless" / "turn_0001.json").read_text(encoding="utf-8")
    )
    assert turn1_artifact["turn"] == 1
    assert turn1_artifact["cells_in_turn"] == 0
    assert turn1_artifact["retry_reason"] == "no_code"


def test_stateless_cancel_active_and_wait_false_marks_cleanup_incomplete(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """When toolkit.cancel_active_and_wait() returns False, stop_info['cleanup_complete'] is False."""
    policy_tools, _, _, _ = _make_stateless_toolkit(tmp_path, include_image=False)
    monkeypatch.setattr(policy_tools, "cancel_active_and_wait", lambda: False)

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
    result = planner.solve(
        system_prompt=SYSTEM_PROMPT,
        user_message=TASK_PROMPT,
        toolkit=policy_tools,
        max_turns=3,
    )

    assert result.stop_reason == "finish"
    assert result.stop_info is not None
    assert result.stop_info["cleanup_complete"] is False
    assert result.stop_info["allow_new_session"] is False


def test_stateless_run_cli_does_not_enter_to_cli_after_initial_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Stateless interactive=True runs the initial task and exits without entering to_cli()."""
    policy_tools, _, _, _ = _make_stateless_toolkit(tmp_path, include_image=False)
    to_cli_called = False

    async def _forbid_to_cli(self: Any, *args: Any, **kwargs: Any) -> None:
        del self, args, kwargs
        nonlocal to_cli_called
        to_cli_called = True
        raise AssertionError("stateless run_cli must not enter to_cli follow-up loop")

    monkeypatch.setattr(
        api_loop_module._ConversationAgent, "to_cli", _forbid_to_cli, raising=False
    )

    async def respond(
        messages: list[Any], info: AgentInfo
    ) -> AsyncIterator[dict[int, DeltaToolCall]]:
        del messages, info
        yield _python_delta("robo.finish(status='success', summary='cli done')")

    planner = ApiAgentLoop(
        model=FunctionModel(stream_function=respond),
        dashboard_events=NullDashboardEventSink(),
        interactive=True,
        stateless=True,
        no_images=True,
    )
    result = planner.solve(
        system_prompt=SYSTEM_PROMPT,
        user_message=TASK_PROMPT,
        toolkit=policy_tools,
        max_turns=3,
    )

    assert to_cli_called is False
    assert result.stop_reason == "finish"
    assert result.finish_result is not None


def test_stateless_dashboard_loop_exits_without_followup_on_terminal_stop(
    tmp_path: Path,
) -> None:
    """_Session._run_conversation returns immediately in stateless mode even with control set."""
    policy_tools, _, _, _ = _make_stateless_toolkit(tmp_path, include_image=False)
    adapter = api_loop_module._HarnessToolkit(
        policy_tools,
        dashboard_events=NullDashboardEventSink(),
        no_images=True,
        include_read_image=False,
    )
    session = api_loop_module._Session(
        adapter,
        "conv-stateless",
        interactive=False,
        stateless=True,
    )

    class _FakeControl:
        def __init__(self) -> None:
            self.complete_called = False

        async def complete(self, *args: Any, **kwargs: Any) -> None:
            del args, kwargs
            self.complete_called = True
            raise AssertionError("stateless Dashboard loop must not wait for follow-up")

        def message_discarded(self, message_id: str) -> None:
            del message_id

    control = _FakeControl()
    session.control = control  # type: ignore[assignment]

    class _FakeAgent:
        def __init__(self) -> None:
            self.runs = 0

        async def run(self, *args: Any, **kwargs: Any) -> Any:
            del args, kwargs
            self.runs += 1
            return SimpleNamespace(output="done")

    fake_agent = _FakeAgent()
    asyncio.run(session._run_conversation(fake_agent, TASK_PROMPT))  # type: ignore[arg-type]

    assert fake_agent.runs == 1
    assert control.complete_called is False


def test_stateless_custom_finish_result_stop_reason_and_execution_state_unknown(
    tmp_path: Path,
) -> None:
    """compaction honors custom finish_result['stop_reason'] and clears finish_result on execution_state_unknown."""
    # Case 1: custom non-error stop_reason is preserved.
    policy_tools1, _, fake_session1, _ = _make_stateless_toolkit(
        tmp_path / "custom", include_image=False
    )

    def _exec_custom(code: str, *, timeout_s: float) -> dict[str, Any]:
        del timeout_s
        fake_session1.cell += 1
        fake_session1.executed_code.append(code)
        policy_tools1._finish_result = {
            "_finish": True,
            "status": "success",
            "stop_reason": "native_task_success",
            "summary": "native predicate satisfied",
        }
        return {
            "cell": fake_session1.cell,
            "namespace_epoch": 0,
            "stdout": "",
            "stderr": "",
            "exception": None,
            "interrupted": False,
            "timed_out": False,
            "namespace_reset": False,
        }

    fake_session1.execute = _exec_custom  # type: ignore[method-assign]

    async def respond1(
        messages: list[Any], info: AgentInfo
    ) -> AsyncIterator[dict[int, DeltaToolCall]]:
        del messages, info
        yield _python_delta("robo.observe()")

    res1 = ApiAgentLoop(
        model=FunctionModel(stream_function=respond1),
        dashboard_events=NullDashboardEventSink(),
        stateless=True,
        no_images=True,
    ).solve(
        system_prompt=SYSTEM_PROMPT,
        user_message=TASK_PROMPT,
        toolkit=policy_tools1,
        max_turns=3,
    )
    assert res1.stop_reason == "native_task_success"
    assert res1.finish_result is not None
    assert res1.finish_result["stop_reason"] == "native_task_success"

    # Case 2: finish_result['stop_reason'] == 'execution_state_unknown' sets error flags & clears finish_result.
    policy_tools2, _, fake_session2, _ = _make_stateless_toolkit(
        tmp_path / "unknown", include_image=False
    )

    def _exec_unknown(code: str, *, timeout_s: float) -> dict[str, Any]:
        del timeout_s
        fake_session2.cell += 1
        fake_session2.executed_code.append(code)
        policy_tools2._finish_result = {
            "_finish": True,
            "status": "error",
            "stop_reason": "execution_state_unknown",
            "summary": "controller link lost mid-motion",
        }
        return {
            "cell": fake_session2.cell,
            "namespace_epoch": 0,
            "stdout": "",
            "stderr": "",
            "exception": None,
            "interrupted": False,
            "timed_out": False,
            "namespace_reset": False,
        }

    fake_session2.execute = _exec_unknown  # type: ignore[method-assign]

    res2 = ApiAgentLoop(
        model=FunctionModel(stream_function=respond1),
        dashboard_events=NullDashboardEventSink(),
        stateless=True,
        no_images=True,
    ).solve(
        system_prompt=SYSTEM_PROMPT,
        user_message=TASK_PROMPT,
        toolkit=policy_tools2,
        max_turns=3,
    )
    assert res2.stop_reason == "execution_state_unknown"
    assert res2.finish_result is None
    assert res2.error is not None
    assert "controller link lost" in res2.error
    assert res2.stop_info is not None
    assert res2.stop_info["category"] == "error"
    assert res2.stop_info["execution_certain"] is False
    assert res2.stop_info["error_preceded_cancel"] is True
    assert res2.stop_info["allow_new_session"] is False

    # Case 3: host_error also clears any finish_result.
    policy_tools3, _, fake_session3, _ = _make_stateless_toolkit(
        tmp_path / "host_err", include_image=False
    )

    def _exec_host_err(code: str, *, timeout_s: float) -> dict[str, Any]:
        del timeout_s
        fake_session3.cell += 1
        fake_session3.executed_code.append(code)
        policy_tools3._finish_result = {
            "_finish": True,
            "status": "error",
            "stop_reason": "host_error",
            "summary": "host rpc failed",
        }
        return {
            "cell": fake_session3.cell,
            "namespace_epoch": 0,
            "stdout": "",
            "stderr": "",
            "exception": None,
            "interrupted": False,
            "timed_out": False,
            "namespace_reset": False,
        }

    fake_session3.execute = _exec_host_err  # type: ignore[method-assign]

    res3 = ApiAgentLoop(
        model=FunctionModel(stream_function=respond1),
        dashboard_events=NullDashboardEventSink(),
        stateless=True,
        no_images=True,
    ).solve(
        system_prompt=SYSTEM_PROMPT,
        user_message=TASK_PROMPT,
        toolkit=policy_tools3,
        max_turns=3,
    )
    assert res3.stop_reason == "host_error"
    assert res3.finish_result is None


def test_stateless_include_pixel_source_capacity_retries_and_report_metadata(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Verify include_pixel_source=True, capacity_fast_retries accounting, public format_wall_budget_detail, and report.json metadata."""
    from rpent.planner.stateless.compaction import format_wall_budget_detail
    from rpent.planner.stateless.retry import WallBudgetExhaustedError

    assert callable(format_wall_budget_detail)
    assert "wall budget" in format_wall_budget_detail(
        WallBudgetExhaustedError("wall budget reached")
    )

    policy_tools, _, _, _ = _make_stateless_toolkit(tmp_path, include_image=True)
    collector_kwargs_seen: list[dict[str, Any]] = []
    real_collector = api_loop_module.ObservationCollector

    def _spy_collector(*args: Any, **kwargs: Any) -> Any:
        collector_kwargs_seen.append(dict(kwargs))
        return real_collector(*args, **kwargs)

    monkeypatch.setattr(api_loop_module, "ObservationCollector", _spy_collector)

    attempts = 0

    async def respond(
        messages: list[Any], info: AgentInfo
    ) -> AsyncIterator[dict[int, DeltaToolCall]]:
        del messages, info
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            raise RuntimeError("503 Service Unavailable: server is at capacity")
        yield _python_delta("robo.finish(status='success', summary='capacity ok')")

    planner = ApiAgentLoop(
        model=FunctionModel(stream_function=respond),
        dashboard_events=NullDashboardEventSink(),
        stateless=True,
        no_images=False,
        retry_backoffs_s=(0.0, 0.0),
    )
    result = planner.solve(
        system_prompt=SYSTEM_PROMPT,
        user_message=TASK_PROMPT,
        toolkit=policy_tools,
        max_turns=4,
    )

    assert collector_kwargs_seen
    assert collector_kwargs_seen[0].get("include_pixel_source") is True
    assert attempts == 2
    assert result.stop_reason == "finish"
    assert result.stats["retries_used"] == 1
    assert result.stats["capacity_fast_retries"] == 1

    report = json.loads(
        (tmp_path / "stateless" / "report.json").read_text(encoding="utf-8")
    )
    assert report["backend"] == "api"
    assert report["model"] == "function::respond"
    assert report["stats"]["capacity_fast_retries"] == 1


def test_async_timeout_fallback_and_stateless_timeout_model_request_stream(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Verify _async_timeout 3.10 fallback and _StatelessTimeoutModel.request_stream timeouts."""
    from contextlib import asynccontextmanager

    from pydantic_ai.messages import ModelResponse, TextPart
    from pydantic_ai.models import Model, ModelRequestParameters
    from pydantic_ai.usage import RequestUsage

    from rpent.planner.api_loop import _async_timeout, _StatelessTimeoutModel
    from rpent.planner.stateless.retry import RetryBudget

    class _FakeStream:
        def __init__(self, reasoning_tokens: int = 7) -> None:
            self._resp = ModelResponse(
                parts=[TextPart(content="ok")],
                usage=RequestUsage(
                    input_tokens=10,
                    output_tokens=5,
                    details={"reasoning_tokens": reasoning_tokens},
                ),
            )

        def get(self) -> ModelResponse:
            return self._resp

    class _DummyStreamModel(Model):
        def __init__(self, sleep_s: float) -> None:
            self._sleep_s = sleep_s

        @property
        def model_name(self) -> str:
            return "dummy-stream"

        @property
        def system(self) -> str:
            return "dummy"

        async def request(self, messages, model_settings, model_request_parameters):
            raise NotImplementedError

        @asynccontextmanager
        async def request_stream(
            self,
            messages,
            model_settings,
            model_request_parameters,
            run_context=None,
        ):
            del messages, model_settings, model_request_parameters, run_context
            if self._sleep_s > 0:
                await asyncio.sleep(self._sleep_s)
            yield _FakeStream(reasoning_tokens=11)

    async def _exercise_paths() -> None:
        # 1) _async_timeout with None delay succeeds.
        async with _async_timeout(None):
            await asyncio.sleep(0.0)

        # 2) _async_timeout normal completion.
        async with _async_timeout(1.0):
            await asyncio.sleep(0.0)

        # 3) _async_timeout finite timeout raises asyncio.TimeoutError.
        with pytest.raises((TimeoutError, asyncio.TimeoutError)):
            async with _async_timeout(0.03):
                await asyncio.sleep(1.0)

        # 4) _StatelessTimeoutModel.request_stream normal completion records usage.
        ok_model = _StatelessTimeoutModel(
            _DummyStreamModel(sleep_s=0.0),
            budget=RetryBudget(turn_timeout_s=1.0, wall_timeout_s=None),
        )
        async with ok_model.request_stream(
            [], None, ModelRequestParameters()
        ) as stream:
            assert stream.get().parts[0].content == "ok"
        assert ok_model.requests == 1
        assert ok_model.reasoning_output_tokens == 11

        # 5) _StatelessTimeoutModel.request_stream with None timeout completes.
        none_model = _StatelessTimeoutModel(
            _DummyStreamModel(sleep_s=0.0),
            budget=RetryBudget(turn_timeout_s=None, wall_timeout_s=None),
        )
        async with none_model.request_stream(
            [], None, ModelRequestParameters()
        ) as stream:
            assert stream.get().parts[0].content == "ok"
        assert none_model.requests == 1

        # 6) _StatelessTimeoutModel.request_stream finite timeout triggers TimeoutError.
        slow_model = _StatelessTimeoutModel(
            _DummyStreamModel(sleep_s=1.0),
            budget=RetryBudget(turn_timeout_s=0.03, wall_timeout_s=None),
        )
        with pytest.raises((TimeoutError, asyncio.TimeoutError)):
            async with slow_model.request_stream([], None, ModelRequestParameters()):
                pass

    # Exercise native path (Python 3.11+ asyncio.timeout).
    asyncio.run(_exercise_paths())

    # Exercise Python 3.10 fallback path by hiding asyncio.timeout.
    monkeypatch.delattr(asyncio, "timeout", raising=False)
    asyncio.run(_exercise_paths())


def test_stateless_internal_worker_crash_continues_while_external_interrupt_cancels(
    tmp_path: Path,
) -> None:
    """Internal worker crash (stop_source='internal') continues to next turn; external interrupt cancels."""
    # Case 1: Internal worker crash continues to turn 2 and finishes.
    policy_internal, _, fake_session_internal, _ = _make_stateless_toolkit(
        tmp_path / "internal_crash", include_image=False
    )
    calls_internal = 0

    def _exec_internal_crash(code: str, *, timeout_s: float) -> dict[str, Any]:
        del timeout_s
        nonlocal calls_internal
        calls_internal += 1
        fake_session_internal.cell += 1
        fake_session_internal.executed_code.append(code)
        if calls_internal == 1:
            policy_internal._stop = "internal"
            return {
                "cell": fake_session_internal.cell,
                "namespace_epoch": 1,
                "stdout": "",
                "stderr": "",
                "exception": {"type": "RuntimeError", "message": "worker crashed"},
                "interrupted": True,
                "timed_out": False,
                "namespace_reset": True,
            }
        policy_internal._stop = None
        policy_internal._finish_result = {
            "_finish": True,
            "status": "success",
            "summary": "recovered after crash",
        }
        return {
            "cell": fake_session_internal.cell,
            "namespace_epoch": 1,
            "stdout": "",
            "stderr": "",
            "exception": None,
            "interrupted": False,
            "timed_out": False,
            "namespace_reset": False,
        }

    fake_session_internal.execute = _exec_internal_crash  # type: ignore[method-assign]
    turn_idx = 0

    async def respond_internal(
        messages: list[Any], info: AgentInfo
    ) -> AsyncIterator[dict[int, DeltaToolCall]]:
        del messages, info
        nonlocal turn_idx
        turn_idx += 1
        if turn_idx == 1:
            yield _python_delta("x = 1 / 0")
        else:
            yield _python_delta("robo.finish(status='success', summary='recovered')")

    res_internal = ApiAgentLoop(
        model=FunctionModel(stream_function=respond_internal),
        dashboard_events=NullDashboardEventSink(),
        stateless=True,
        no_images=True,
    ).solve(
        system_prompt=SYSTEM_PROMPT,
        user_message=TASK_PROMPT,
        toolkit=policy_internal,
        max_turns=4,
    )
    assert res_internal.stop_reason == "finish"
    assert res_internal.finish_result is not None
    assert res_internal.finish_result["summary"] == "recovered after crash"
    assert turn_idx == 2

    # Case 2: External / robot interrupt terminates immediately as cancelled.
    policy_external, _, fake_session_external, _ = _make_stateless_toolkit(
        tmp_path / "external_interrupt", include_image=False
    )

    def _exec_external_interrupt(code: str, *, timeout_s: float) -> dict[str, Any]:
        del timeout_s
        fake_session_external.cell += 1
        fake_session_external.executed_code.append(code)
        policy_external._stop = "external"
        return {
            "cell": fake_session_external.cell,
            "namespace_epoch": 1,
            "stdout": "",
            "stderr": "",
            "exception": None,
            "interrupted": True,
            "timed_out": False,
            "namespace_reset": True,
        }

    fake_session_external.execute = _exec_external_interrupt  # type: ignore[method-assign]
    ext_turns = 0

    async def respond_external(
        messages: list[Any], info: AgentInfo
    ) -> AsyncIterator[dict[int, DeltaToolCall]]:
        del messages, info
        nonlocal ext_turns
        ext_turns += 1
        yield _python_delta("robo.move(dx=0.1)")

    res_external = ApiAgentLoop(
        model=FunctionModel(stream_function=respond_external),
        dashboard_events=NullDashboardEventSink(),
        stateless=True,
        no_images=True,
    ).solve(
        system_prompt=SYSTEM_PROMPT,
        user_message=TASK_PROMPT,
        toolkit=policy_external,
        max_turns=4,
    )
    assert ext_turns == 1
    assert res_external.stop_reason == "cancelled"
    assert res_external.finish_result is None


def test_stateless_repair_exhausted_preserves_full_turn_artifact(
    tmp_path: Path,
) -> None:
    """Repair exhaustion writes a single complete turn_0001.json without clobbering request metadata."""
    policy_tools, _, _, _ = _make_stateless_toolkit(tmp_path, include_image=True)

    async def always_bad_syntax(
        messages: list[Any], info: AgentInfo
    ) -> AsyncIterator[dict[int, DeltaToolCall]]:
        del messages, info
        yield _python_delta("def broken(:")

    result = ApiAgentLoop(
        model=FunctionModel(stream_function=always_bad_syntax),
        dashboard_events=NullDashboardEventSink(),
        stateless=True,
        no_images=False,
    ).solve(
        system_prompt=SYSTEM_PROMPT,
        user_message=TASK_PROMPT,
        toolkit=policy_tools,
        max_turns=3,
    )

    assert result.stop_reason == "model_returned_without_code"
    turn_file = tmp_path / "stateless" / "turn_0001.json"
    assert turn_file.is_file()
    turn_data = json.loads(turn_file.read_text(encoding="utf-8"))
    assert turn_data["turn"] == 1
    assert turn_data["stop_reason"] == "model_returned_without_code"
    assert turn_data["error"]
    assert turn_data["request_text"]
    assert isinstance(turn_data["images"], list) and len(turn_data["images"]) >= 1
    assert (
        isinstance(turn_data["submission_attempts"], list)
        and len(turn_data["submission_attempts"]) >= 2
    )
    assert turn_data["cells_in_turn"] == 0
    assert isinstance(turn_data["elapsed_s"], (int, float))


def test_stateless_wall_budget_enforced_during_observation_and_tool_execution(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """R2-01: wall_timeout_s bounds both ObservationCollector.collect() and CallToolsNode."""
    import time as time_mod

    # Case 1: Slow observation collection hits wall_timeout_s.
    policy_obs, _, fake_obs, _ = _make_stateless_toolkit(
        tmp_path / "obs_timeout", include_image=False
    )
    cancel_obs_calls = 0

    def _cancel_obs() -> bool:
        nonlocal cancel_obs_calls
        cancel_obs_calls += 1
        return True

    monkeypatch.setattr(policy_obs, "cancel_active_and_wait", _cancel_obs)

    def _slow_collect(self: ObservationCollector) -> ObservationSnapshot:
        del self
        time_mod.sleep(0.4)
        return ObservationSnapshot(state={}, text="{}")

    async def _unreachable(
        messages: list[Any], info: AgentInfo
    ) -> AsyncIterator[dict[int, DeltaToolCall]]:
        del messages, info
        yield _python_delta("robo.finish(status='success', summary='unreachable')")

    with monkeypatch.context() as mp:
        mp.setattr(ObservationCollector, "collect", _slow_collect)
        res_obs = ApiAgentLoop(
            model=FunctionModel(stream_function=_unreachable),
            dashboard_events=NullDashboardEventSink(),
            stateless=True,
            no_images=True,
            timeout_s=0.12,
        ).solve(
            system_prompt=SYSTEM_PROMPT,
            user_message=TASK_PROMPT,
            toolkit=policy_obs,
            max_turns=3,
        )
    assert res_obs.stop_reason == "wall_budget_exhausted"
    assert res_obs.stop_info is not None
    assert res_obs.stop_info["category"] == "timeout"
    assert cancel_obs_calls >= 1
    assert fake_obs.executed_code == []
    turn1_obs = json.loads(
        (tmp_path / "obs_timeout" / "stateless" / "turn_0001.json").read_text(
            encoding="utf-8"
        )
    )
    assert turn1_obs["stop_reason"] == "wall_budget_exhausted"

    # Case 2: Slow tool execution (CallToolsNode) hits wall_timeout_s and cancels active tool.
    policy_tool, _, fake_tool, _ = _make_stateless_toolkit(
        tmp_path / "tool_timeout", include_image=False
    )
    cancel_tool_calls = 0

    def _cancel_tool() -> bool:
        nonlocal cancel_tool_calls
        cancel_tool_calls += 1
        return True

    monkeypatch.setattr(policy_tool, "cancel_active_and_wait", _cancel_tool)

    def _slow_execute(code: str, *, timeout_s: float) -> dict[str, Any]:
        del code, timeout_s
        time_mod.sleep(0.4)
        return {
            "cell": 1,
            "namespace_epoch": 0,
            "stdout": "",
            "stderr": "",
            "exception": None,
            "interrupted": False,
            "timed_out": False,
            "namespace_reset": False,
        }

    fake_tool.execute = _slow_execute  # type: ignore[method-assign]

    async def _run_slow_cell(
        messages: list[Any], info: AgentInfo
    ) -> AsyncIterator[dict[int, DeltaToolCall]]:
        del messages, info
        yield _python_delta("x = 1")

    res_tool = ApiAgentLoop(
        model=FunctionModel(stream_function=_run_slow_cell),
        dashboard_events=NullDashboardEventSink(),
        stateless=True,
        no_images=True,
        timeout_s=0.15,
    ).solve(
        system_prompt=SYSTEM_PROMPT,
        user_message=TASK_PROMPT,
        toolkit=policy_tool,
        max_turns=3,
    )
    assert res_tool.stop_reason == "wall_budget_exhausted"
    assert res_tool.stop_info is not None
    assert res_tool.stop_info["category"] == "timeout"
    assert cancel_tool_calls >= 1


def test_stateless_after_node_run_handles_malformed_tool_call_json_and_repairs(
    tmp_path: Path,
) -> None:
    """R2-04: malformed JSON tool args fall back to {'_raw_args': ...} in transcript and allow repair."""
    from pydantic_ai import CallToolsNode, ModelRequestNode, RunUsage

    # Direct _Session.after_node_run test: ToolCallPart with raw broken JSON raises ValueError in args_as_dict().
    fake_toolkit = SimpleNamespace(
        messages=[],
        capture=None,
        finish_result=None,
        tool_calls=0,
        dashboard_events=NullDashboardEventSink(),
    )
    session = api_loop_module._Session(
        fake_toolkit,  # type: ignore[arg-type]
        "conv-1",
        interactive=False,
        stateless=True,
    )
    req_node = ModelRequestNode(
        request=ModelRequest(parts=[UserPromptPart(content="go")])
    )

    class _RaisingToolCallPart(ToolCallPart):
        def args_as_dict(self, **kwargs: Any) -> dict[str, Any]:
            del kwargs
            raise ValueError("EOF while parsing JSON")

    bad_part = _RaisingToolCallPart(
        tool_name="python", args='{"code": ', tool_call_id="bad_1"
    )
    call_node = CallToolsNode(model_response=ModelResponse(parts=[bad_part]))
    fake_ctx = SimpleNamespace(usage=RunUsage())
    asyncio.run(
        session.after_node_run(
            fake_ctx,  # type: ignore[arg-type]
            node=req_node,
            result=call_node,
        )
    )
    assert fake_toolkit.messages == [
        {
            "role": "assistant",
            "content": [
                {
                    "type": "tool_use",
                    "id": "bad_1",
                    "name": "python",
                    "input": {"_raw_args": '{"code": '},
                }
            ],
        }
    ]

    # End-to-end repair after malformed tool arguments.
    policy_tools, _, _, _ = _make_stateless_toolkit(tmp_path, include_image=False)
    calls = 0

    async def respond(
        messages: list[Any], info: AgentInfo
    ) -> AsyncIterator[dict[int, DeltaToolCall]]:
        del messages, info
        nonlocal calls
        calls += 1
        if calls == 1:
            yield {0: DeltaToolCall(name="python", json_args='{"code": ')}
        else:
            yield _python_delta(
                "robo.finish(status='success', summary='repaired json')"
            )

    result = ApiAgentLoop(
        model=FunctionModel(stream_function=respond),
        dashboard_events=NullDashboardEventSink(),
        stateless=True,
        no_images=True,
    ).solve(
        system_prompt=SYSTEM_PROMPT,
        user_message=TASK_PROMPT,
        toolkit=policy_tools,
        max_turns=4,
    )

    assert calls == 2
    assert result.stop_reason == "finish"
    assert result.finish_result is not None
    assert result.finish_result["status"] == "success"


def test_stateless_call_tools_host_error_and_tool_cancelled_stop_immediately(
    tmp_path: Path,
) -> None:
    """P1-01 & P1-03: host error and tool_cancelled stop immediately; turn artifact includes code & execution."""
    from pydantic_ai import CallToolsNode, ModelRequestNode
    from pydantic_ai.messages import ToolReturnPart
    from pydantic_graph import End

    # Case 1: Host exception inside execute() produces stop_reason='host_error' + enriched turn artifact.
    policy_err, _, fake_err, _ = _make_stateless_toolkit(
        tmp_path / "host_err", include_image=False
    )

    def _boom_execute(code: str, *, timeout_s: float) -> dict[str, Any]:
        del code, timeout_s
        raise RuntimeError("worker ipc crashed")

    fake_err.execute = _boom_execute  # type: ignore[method-assign]
    model_calls = 0

    async def respond_err(
        messages: list[Any], info: AgentInfo
    ) -> AsyncIterator[dict[int, DeltaToolCall]]:
        del messages, info
        nonlocal model_calls
        model_calls += 1
        yield _python_delta("robo.read_pose()")

    res_err = ApiAgentLoop(
        model=FunctionModel(stream_function=respond_err),
        dashboard_events=NullDashboardEventSink(),
        stateless=True,
        no_images=True,
    ).solve(
        system_prompt=SYSTEM_PROMPT,
        user_message=TASK_PROMPT,
        toolkit=policy_err,
        max_turns=4,
    )
    assert model_calls == 1
    assert res_err.stop_reason == "host_error"
    assert res_err.finish_result is None
    assert res_err.error is not None and "worker ipc crashed" in res_err.error
    assert res_err.stop_info is not None
    assert res_err.stop_info["category"] == "error"
    assert res_err.stop_info["error_preceded_cancel"] is True
    assert res_err.stop_info["allow_new_session"] is False

    turn1 = json.loads(
        (tmp_path / "host_err" / "stateless" / "turn_0001.json").read_text(
            encoding="utf-8"
        )
    )
    assert turn1["stop_reason"] == "host_error"
    assert "worker ipc crashed" in str(turn1["error"])
    assert turn1["code"] == "robo.read_pose()"
    assert turn1["execution"]["stop_reason"] == "error"
    assert turn1["execution"]["calls_count"] == 0
    assert turn1["execution"]["finished"] is False
    assert isinstance(turn1["execution"]["cell_id"], int)
    assert isinstance(turn1["execution"]["elapsed_s"], (int, float))

    # Case 2: ToolReturnPart with code='tool_cancelled' (without cell_interrupted) stops as cancelled.
    policy_cancel, _, _, _ = _make_stateless_toolkit(
        tmp_path / "tool_cancel", include_image=False
    )
    collector = ObservationCollector(
        policy_cancel, no_images=True, policy_tools=policy_cancel
    )
    compaction = StatelessCompaction(
        policy_tools=policy_cancel,
        observation_collector=collector,
        task_prompt=TASK_PROMPT,
        system_prompt=SYSTEM_PROMPT,
        output_dir=tmp_path / "tool_cancel",
    )
    compaction._turn = 1
    call_node = CallToolsNode(
        model_response=ModelResponse(
            parts=[
                ToolCallPart(
                    tool_name="python", args='{"code": "x = 1"}', tool_call_id="c1"
                )
            ]
        )
    )
    cancelled_return = ModelRequestNode(
        request=ModelRequest(
            parts=[
                ToolReturnPart(
                    tool_name="python",
                    content={"code": "tool_cancelled", "error": "cancelled by host"},
                    tool_call_id="c1",
                )
            ]
        )
    )

    async def _handler(_node: Any) -> Any:
        return cancelled_return

    out = asyncio.run(
        compaction.wrap_node_run(
            SimpleNamespace(),  # type: ignore[arg-type]
            node=call_node,
            handler=_handler,
        )
    )
    assert isinstance(out, End)
    assert compaction.terminal_stop_reason == "cancelled"
    assert compaction.terminal_stop_info is not None
    assert compaction.terminal_stop_info["category"] == "cancelled"
    assert compaction.terminal_stop_info["process_interrupted"] is True
    compaction.close()


def test_stateless_invalid_tool_call_exhaustion_stops_with_error_not_model_output(
    tmp_path: Path,
) -> None:
    """P1-02: repeated invalid tool calls terminate as model_returned_without_code with error."""
    policy_tools, _, fake_session, _ = _make_stateless_toolkit(
        tmp_path, include_image=False
    )
    calls = 0

    async def respond(
        messages: list[Any], info: AgentInfo
    ) -> AsyncIterator[dict[int, DeltaToolCall]]:
        del messages, info
        nonlocal calls
        calls += 1
        yield {
            0: DeltaToolCall(name="python", json_args=json.dumps({"code": "x = 1"})),
            1: DeltaToolCall(name="python", json_args=json.dumps({"code": "y = 2"})),
        }

    result = ApiAgentLoop(
        model=FunctionModel(stream_function=respond),
        dashboard_events=NullDashboardEventSink(),
        stateless=True,
        no_images=True,
    ).solve(
        system_prompt=SYSTEM_PROMPT,
        user_message=TASK_PROMPT,
        toolkit=policy_tools,
        max_turns=8,
    )

    assert calls == 4
    assert fake_session.executed_code == []
    assert result.finish_result is None
    assert result.stop_reason == "model_returned_without_code"
    assert result.stop_info is not None
    assert result.stop_info["category"] == "error"
    assert result.error is not None
    assert "Expected exactly one 'python' tool call per turn" in result.error


def test_stateless_tool_choice_auto_truncated_plain_text_stops_as_response_truncated(
    tmp_path: Path,
) -> None:
    """R2-16: tool_choice='auto' plain-text truncation (finish_reason='length') is caught and not labeled model_output."""
    from contextlib import asynccontextmanager

    policy_tools, _, fake_session, _ = _make_stateless_toolkit(
        tmp_path, include_image=False
    )
    calls = 0

    async def respond_truncated(
        messages: list[Any], info: AgentInfo
    ) -> AsyncIterator[str]:
        del messages, info
        nonlocal calls
        calls += 1
        yield "partial response cut off by max tokens"

    class _TruncatedFunctionModel(FunctionModel):
        @asynccontextmanager
        async def request_stream(self, *args: Any, **kwargs: Any):
            async with super().request_stream(*args, **kwargs) as stream:
                orig_get = stream.get

                def _get_truncated() -> ModelResponse:
                    resp = orig_get()
                    resp.finish_reason = "length"
                    return resp

                stream.get = _get_truncated  # type: ignore[method-assign]
                yield stream

    result = ApiAgentLoop(
        model=_TruncatedFunctionModel(stream_function=respond_truncated),
        dashboard_events=NullDashboardEventSink(),
        stateless=True,
        no_images=True,
        model_overrides=ModelRequestOverrides(tool_choice="auto"),
    ).solve(
        system_prompt=SYSTEM_PROMPT,
        user_message=TASK_PROMPT,
        toolkit=policy_tools,
        max_turns=6,
    )

    assert calls == 4
    assert fake_session.executed_code == []
    assert result.stop_reason == "response_truncated"
    assert result.stop_info is not None
    assert result.stop_info["category"] == "budget"


def test_stateless_repair_tail_retains_all_turn_attempts_without_leaking_prior_turn(
    tmp_path: Path,
) -> None:
    """P2-06: repair tail preserves every (ModelResponse, RetryPromptPart) pair in the current turn only."""
    from pydantic_ai.messages import ToolReturnPart

    policy_tools, _, _, _ = _make_stateless_toolkit(tmp_path, include_image=False)
    collector = ObservationCollector(
        policy_tools, no_images=True, policy_tools=policy_tools
    )
    compaction = StatelessCompaction(
        policy_tools=policy_tools,
        observation_collector=collector,
        task_prompt=TASK_PROMPT,
        system_prompt=SYSTEM_PROMPT,
    )
    dummy_model = FunctionModel(lambda _m, _i: ModelResponse(parts=[]))

    # Turn 1 base request.
    turn1_base = [
        ModelRequest(
            parts=[
                SystemPromptPart(content=SYSTEM_PROMPT),
                UserPromptPart(content="turn 1"),
            ]
        )
    ]
    turn1_bad = ModelResponse(
        parts=[
            ToolCallPart(
                tool_name="python", args='{"code": "def bad(:"}', tool_call_id="t1_1"
            )
        ]
    )
    turn1_retry = ModelRequest(
        parts=[
            RetryPromptPart(
                content="SyntaxError t1", tool_name="python", tool_call_id="t1_1"
            )
        ]
    )
    turn1_ok = ModelResponse(
        parts=[
            ToolCallPart(
                tool_name="python", args='{"code": "x = 1"}', tool_call_id="t1_2"
            )
        ]
    )
    turn1_return = ModelRequest(
        parts=[
            ToolReturnPart(
                tool_name="python", content={"ok": True}, tool_call_id="t1_2"
            )
        ]
    )

    # Turn 2 base + two consecutive repair attempts.
    turn2_base = [
        ModelRequest(
            parts=[
                SystemPromptPart(content=SYSTEM_PROMPT),
                UserPromptPart(content="turn 2"),
            ]
        )
    ]
    turn2_bad1 = ModelResponse(
        parts=[
            ToolCallPart(
                tool_name="python", args='{"code": "def a(:"}', tool_call_id="t2_1"
            )
        ]
    )
    turn2_retry1 = ModelRequest(
        parts=[
            RetryPromptPart(
                content="SyntaxError 1", tool_name="python", tool_call_id="t2_1"
            )
        ]
    )
    turn2_bad2 = ModelResponse(
        parts=[
            ToolCallPart(
                tool_name="python", args='{"code": "def b(:"}', tool_call_id="t2_2"
            )
        ]
    )
    turn2_retry2 = ModelRequest(
        parts=[
            RetryPromptPart(
                content="SyntaxError 2", tool_name="python", tool_call_id="t2_2"
            )
        ]
    )

    compaction._turn = 2
    compaction._in_repair = True
    compaction._turn_base_messages = list(turn2_base)
    req_ctx = ModelRequestContext(
        model=dummy_model,
        messages=[
            *turn1_base,
            turn1_bad,
            turn1_retry,
            turn1_ok,
            turn1_return,
            turn2_bad1,
            turn2_retry1,
            turn2_bad2,
            turn2_retry2,
        ],
        model_settings={},
        model_request_parameters=ModelRequestParameters(),
    )

    updated = asyncio.run(
        compaction.before_model_request(SimpleNamespace(), req_ctx)  # type: ignore[arg-type]
    )
    assert updated.messages == [
        *turn2_base,
        turn2_bad1,
        turn2_retry1,
        turn2_bad2,
        turn2_retry2,
    ]
    compaction.close()


def test_stateless_api_loop_preserves_model_returned_without_code_over_planner_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """P2-06: UnexpectedModelBehavior raised after terminal_stop_reason='model_returned_without_code' preserves it."""
    from pydantic_ai.exceptions import UnexpectedModelBehavior

    policy_tools, _, _, _ = _make_stateless_toolkit(tmp_path, include_image=False)

    async def _fail_with_repair_exhausted(
        self: StatelessCompaction,
        ctx: Any,
        request_context: ModelRequestContext,
    ) -> ModelRequestContext:
        del ctx, request_context
        msg = "model did not submit valid source after 3 repair attempt(s): bad json"
        self._terminate_repair_exhausted(msg)
        raise UnexpectedModelBehavior(msg)

    monkeypatch.setattr(
        StatelessCompaction,
        "before_model_request",
        _fail_with_repair_exhausted,
    )

    async def _unused(
        messages: list[Any], info: AgentInfo
    ) -> AsyncIterator[dict[int, DeltaToolCall]]:
        del messages, info
        yield _python_delta("robo.finish(status='success', summary='unused')")

    result = ApiAgentLoop(
        model=FunctionModel(stream_function=_unused),
        dashboard_events=NullDashboardEventSink(),
        stateless=True,
        no_images=True,
    ).solve(
        system_prompt=SYSTEM_PROMPT,
        user_message=TASK_PROMPT,
        toolkit=policy_tools,
        max_turns=3,
    )

    assert result.stop_reason == "model_returned_without_code"
    assert result.stop_info is not None
    assert result.stop_info["category"] == "error"
    assert result.error is not None and "3 repair attempt(s)" in result.error


def test_api_agent_loop_rejects_tool_choice_when_not_stateless() -> None:
    """R3-12: non-stateless ApiAgentLoop rejects model_overrides.tool_choice."""

    def _unused(messages: list[Any], info: AgentInfo) -> ModelResponse:
        del messages, info
        return ModelResponse(parts=[])

    with pytest.raises(
        ValueError,
        match="model_overrides.tool_choice is only supported in stateless mode",
    ):
        ApiAgentLoop(
            model=FunctionModel(_unused),
            dashboard_events=NullDashboardEventSink(),
            stateless=False,
            model_overrides=ModelRequestOverrides(tool_choice="auto"),
        )


def test_stateless_api_loop_external_cancellation_writes_report_and_returns_cancelled(
    tmp_path: Path,
) -> None:
    """PAR-01: external PlannerCancellation returns PlannerResult('cancelled') and saves stateless/report.json."""
    import threading
    from concurrent.futures import ThreadPoolExecutor

    policy_tools, _, _, _ = _make_stateless_toolkit(tmp_path, include_image=False)
    started = threading.Event()
    cancellation = PlannerCancellation()

    async def _blocking_stream(
        messages: list[Any], info: AgentInfo
    ) -> AsyncIterator[dict[int, DeltaToolCall]]:
        del messages, info
        started.set()
        await asyncio.Event().wait()
        yield _python_delta("robo.finish(status='success', summary='unreachable')")

    loop = ApiAgentLoop(
        model=FunctionModel(stream_function=_blocking_stream),
        dashboard_events=NullDashboardEventSink(),
        stateless=True,
        no_images=True,
    )

    with ThreadPoolExecutor(max_workers=1) as pool:
        future = pool.submit(
            loop.solve,
            system_prompt=SYSTEM_PROMPT,
            user_message=TASK_PROMPT,
            toolkit=policy_tools,
            max_turns=3,
            cancellation=cancellation,
        )
        assert started.wait(timeout=5.0)
        cancellation.cancel()
        result = future.result(timeout=5.0)

    assert result.stop_reason == "cancelled"
    assert result.finish_result is None
    assert result.stop_info is not None
    assert result.stop_info["reason"] == "cancelled"
    assert result.stop_info["category"] == "cancelled"
    assert result.stop_info["process_interrupted"] is True
    assert result.stop_info["execution_certain"] is True

    report_path = tmp_path / "stateless" / "report.json"
    assert report_path.is_file()
    report = json.loads(report_path.read_text(encoding="utf-8"))
    assert report["stop_reason"] == "cancelled"
    assert report["stop_info"]["category"] == "cancelled"
    assert report["finish_result"] is None


def test_non_stateless_api_loop_external_cancellation_raises_cancelled_error() -> None:
    """PAR-01: non-stateless ApiAgentLoop preserves CancelledError propagation on external cancel."""
    import threading
    from concurrent.futures import ThreadPoolExecutor

    state = _FakeEnvState(include_image=False)
    toolkit = _FakeRobotToolkit(state=state)
    started = threading.Event()
    cancellation = PlannerCancellation()

    async def _blocking_stream(
        messages: list[Any], info: AgentInfo
    ) -> AsyncIterator[str]:
        del messages, info
        started.set()
        await asyncio.Event().wait()
        yield "unreachable"

    loop = ApiAgentLoop(
        model=FunctionModel(stream_function=_blocking_stream),
        dashboard_events=NullDashboardEventSink(),
        stateless=False,
        no_images=True,
    )

    with ThreadPoolExecutor(max_workers=1) as pool:
        future = pool.submit(
            loop.solve,
            system_prompt=SYSTEM_PROMPT,
            user_message=TASK_PROMPT,
            toolkit=toolkit,
            max_turns=3,
            cancellation=cancellation,
        )
        assert started.wait(timeout=5.0)
        cancellation.cancel()
        with pytest.raises(asyncio.CancelledError):
            future.result(timeout=5.0)


def test_stateless_in_turn_repair_transient_error_fails_fast_before_turn_deadline(
    tmp_path: Path,
) -> None:
    """R3-08: transient error during in-turn repair does not sleep past _turn_deadline."""
    import time

    policy_tools, _, _, _ = _make_stateless_toolkit(tmp_path, include_image=False)
    call_count = 0

    async def _bad_syntax_then_transient(
        messages: list[Any], info: AgentInfo
    ) -> AsyncIterator[dict[int, DeltaToolCall]]:
        nonlocal call_count
        del messages, info
        call_count += 1
        if call_count == 1:
            # Syntactically invalid Python triggers wrap_tool_execute ModelRetry (_in_repair=True).
            yield _python_delta("def broken(:\n    pass")
            return
        raise ConnectionResetError("upstream 503 during repair")

    started = time.monotonic()
    result = ApiAgentLoop(
        model=FunctionModel(stream_function=_bad_syntax_then_transient),
        dashboard_events=NullDashboardEventSink(),
        stateless=True,
        no_images=True,
        turn_timeout_s=0.4,
        retry_backoffs_s=(30.0,),
    ).solve(
        system_prompt=SYSTEM_PROMPT,
        user_message=TASK_PROMPT,
        toolkit=policy_tools,
        max_turns=3,
    )
    elapsed_s = time.monotonic() - started

    assert call_count == 2
    assert elapsed_s < 2.0
    assert result.stop_reason == "planner_error"
    report = json.loads(
        (tmp_path / "stateless" / "report.json").read_text(encoding="utf-8")
    )
    error_attempts = [a for a in report["retry_attempts"] if a["status"] == "error"]
    assert error_attempts
    assert error_attempts[-1].get("exhausted") is True
    assert report["stats"]["retries_used"] == 0


def test_stateless_python_host_exception_marks_execution_uncertain(
    tmp_path: Path,
) -> None:
    """R4-01: unexpected host exception in python() sets execution_certain=False and stop_reason='host_error'."""
    policy_tools, _, fake_session, _ = _make_stateless_toolkit(
        tmp_path, include_image=False
    )

    def _boom(code: str, *, timeout_s: float) -> dict[str, Any]:
        del code, timeout_s
        raise RuntimeError("host bridge crashed")

    fake_session.execute = _boom  # type: ignore[method-assign]

    async def _respond(
        messages: list[Any], info: AgentInfo
    ) -> AsyncIterator[dict[int, DeltaToolCall]]:
        del messages, info
        yield _python_delta("robo.observe()")

    result = ApiAgentLoop(
        model=FunctionModel(stream_function=_respond),
        dashboard_events=NullDashboardEventSink(),
        stateless=True,
        no_images=True,
    ).solve(
        system_prompt=SYSTEM_PROMPT,
        user_message=TASK_PROMPT,
        toolkit=policy_tools,
        max_turns=3,
    )

    assert policy_tools.execution_uncertain is True
    assert result.stop_reason == "host_error"
    assert result.stop_info is not None
    assert result.stop_info["execution_certain"] is False
    assert result.stop_info["allow_new_session"] is False


def test_stateless_dashboard_interaction_disables_submit_while_busy(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """P1-1: API stateless mode constructs PlannerInteractionControl with submit_while_busy=False."""
    import threading

    policy_tools, _, _, _ = _make_stateless_toolkit(tmp_path, include_image=False)
    captured_kwargs: list[dict[str, Any]] = []
    real_control_cls = api_loop_module.PlannerInteractionControl

    def _capture_control(*args: Any, **kwargs: Any) -> Any:
        captured_kwargs.append(dict(kwargs))
        return real_control_cls(*args, **kwargs)

    monkeypatch.setattr(api_loop_module, "PlannerInteractionControl", _capture_control)

    class _FakeInteraction:
        def __init__(self) -> None:
            self.planner_activity = "idle"
            self.interaction_version = 0
            self.task_replacement_requested = False
            self._changed = threading.Event()

        def set_planner_activity(
            self, activity: str, *, accepting_input: bool = True
        ) -> None:
            del accepting_input
            self.planner_activity = activity
            self.interaction_version += 1
            self._changed.set()

        def seal_interaction(self) -> None:
            self.planner_activity = "ended"
            self.interaction_version += 1
            self._changed.set()

        def wait_for_interaction_change(self, version: int) -> int:
            while self.interaction_version == version:
                self._changed.wait(timeout=0.05)
                self._changed.clear()
            return self.interaction_version

        def claim_interrupt_request(self) -> bool:
            return False

        def claim_next_pending_message(self) -> Any:
            return None

        def mark_message_sent(self, message_id: str) -> None:
            del message_id

        def mark_message_unsent(self, message_id: str) -> None:
            del message_id

    async def _respond(
        messages: list[Any], info: AgentInfo
    ) -> AsyncIterator[dict[int, DeltaToolCall]]:
        del messages, info
        yield _python_delta("robo.finish(status='success', summary='done')")

    result = ApiAgentLoop(
        model=FunctionModel(stream_function=_respond),
        dashboard_events=NullDashboardEventSink(),
        stateless=True,
        no_images=True,
    ).solve(
        system_prompt=SYSTEM_PROMPT,
        user_message=TASK_PROMPT,
        toolkit=policy_tools,
        max_turns=3,
        dashboard_interaction=_FakeInteraction(),  # type: ignore[arg-type]
    )

    assert result.finish_result is not None
    assert len(captured_kwargs) == 1
    assert captured_kwargs[0]["submit_while_busy"] is False


def test_stateless_emit_usage_reports_primitive_call_count(tmp_path: Path) -> None:
    """P2-8: UsageEvent.tool_calls reflects cumulative robo.* primitive calls, not python cell count."""
    from rpent.dashboard.events import UsageEvent

    policy_tools, _, _, _ = _make_stateless_toolkit(tmp_path, include_image=False)
    usage_events: list[UsageEvent] = []

    class _RecordingSink(NullDashboardEventSink):
        def emit(self, event: Any) -> None:
            if isinstance(event, UsageEvent):
                usage_events.append(event)

    turn = 0

    async def _respond(
        messages: list[Any], info: AgentInfo
    ) -> AsyncIterator[dict[int, DeltaToolCall]]:
        nonlocal turn
        del messages, info
        turn += 1
        if turn == 1:
            yield _python_delta("robo.observe()\nrobo.read_pose()\nrobo.read_pose()")
        else:
            yield _python_delta("robo.finish(status='success', summary='done')")

    result = ApiAgentLoop(
        model=FunctionModel(stream_function=_respond),
        dashboard_events=_RecordingSink(),
        stateless=True,
        no_images=True,
    ).solve(
        system_prompt=SYSTEM_PROMPT,
        user_message=TASK_PROMPT,
        toolkit=policy_tools,
        max_turns=4,
    )

    assert result.finish_result is not None
    assert result.stats["cells_executed"] == 2
    assert result.stats["tool_calls"] == 4
    assert usage_events
    assert usage_events[-1].tool_calls == 4


def test_api_agent_loop_init_validates_reasoning_overrides_fail_fast() -> None:
    """P2-9: ApiAgentLoop.__init__ rejects conflicting extra_body.reasoning_effort immediately."""

    async def _unused(messages: list[Any], info: AgentInfo) -> AsyncIterator[str]:
        del messages, info
        yield "unused"

    with pytest.raises(ValueError, match="reasoning_effort"):
        ApiAgentLoop(
            model=FunctionModel(stream_function=_unused),
            dashboard_events=NullDashboardEventSink(),
            reasoning_effort="low",
            model_overrides=ModelRequestOverrides(
                extra_body={"reasoning_effort": "high"}
            ),
        )


def test_stateless_pre_cancelled_returns_cancelled_result_and_writes_report(
    tmp_path: Path,
) -> None:
    """R5-02: pre-cancelled PlannerCancellation in stateless mode returns cancelled result and writes report.json."""
    policy_tools, _, _, _ = _make_stateless_toolkit(tmp_path, include_image=False)
    model_called = False

    async def _respond(
        messages: list[Any], info: AgentInfo
    ) -> AsyncIterator[dict[int, DeltaToolCall]]:
        nonlocal model_called
        del messages, info
        model_called = True
        yield _python_delta("robo.finish(status='success', summary='done')")

    cancellation = PlannerCancellation()
    cancellation.cancel()

    result = ApiAgentLoop(
        model=FunctionModel(stream_function=_respond),
        dashboard_events=NullDashboardEventSink(),
        stateless=True,
        no_images=True,
    ).solve(
        system_prompt=SYSTEM_PROMPT,
        user_message=TASK_PROMPT,
        toolkit=policy_tools,
        max_turns=3,
        cancellation=cancellation,
    )

    assert model_called is False
    assert result.stop_reason == "cancelled"
    assert result.finish_result is None
    assert result.stop_info is not None
    assert result.stop_info["reason"] == "cancelled"
    assert result.stop_info["category"] == "cancelled"

    report_path = tmp_path / "stateless" / "report.json"
    assert report_path.exists()
    report = json.loads(report_path.read_text(encoding="utf-8"))
    assert report["stop_reason"] == "cancelled"


def test_stateless_mid_turn_cancellation_saves_turn_artifact(tmp_path: Path) -> None:
    """R5-11: cancelling a stateless API run mid-turn persists stateless/turn_0001.json."""
    import threading

    policy_tools, _, _, _ = _make_stateless_toolkit(tmp_path, include_image=False)
    cancellation = PlannerCancellation()
    in_model = threading.Event()

    async def _slow_respond(
        messages: list[Any], info: AgentInfo
    ) -> AsyncIterator[dict[int, DeltaToolCall]]:
        del messages, info
        in_model.set()
        await asyncio.sleep(10.0)
        yield _python_delta("robo.finish(status='success', summary='unreachable')")

    def _cancel_once_in_model() -> None:
        if in_model.wait(timeout=5.0):
            cancellation.cancel()

    canceller = threading.Thread(target=_cancel_once_in_model, daemon=True)
    canceller.start()
    try:
        result = ApiAgentLoop(
            model=FunctionModel(stream_function=_slow_respond),
            dashboard_events=NullDashboardEventSink(),
            stateless=True,
            no_images=True,
        ).solve(
            system_prompt=SYSTEM_PROMPT,
            user_message=TASK_PROMPT,
            toolkit=policy_tools,
            max_turns=3,
            cancellation=cancellation,
        )
    finally:
        canceller.join(timeout=5.0)

    assert in_model.is_set()
    assert result.stop_reason == "cancelled"

    turn_path = tmp_path / "stateless" / "turn_0001.json"
    assert turn_path.exists()
    turn_data = json.loads(turn_path.read_text(encoding="utf-8"))
    assert turn_data["turn"] == 1
    assert turn_data["stop_reason"] == "cancelled"

    report_path = tmp_path / "stateless" / "report.json"
    assert report_path.exists()
    report = json.loads(report_path.read_text(encoding="utf-8"))
    assert report["stop_reason"] == "cancelled"


def test_stateless_api_repair_exhausted_does_not_overwrite_turn_artifact(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """R6-02: UnexpectedModelBehavior after _terminate_repair_exhausted keeps turn_0001.json intact."""
    from pydantic_ai.exceptions import UnexpectedModelBehavior

    policy_tools, _, _, _ = _make_stateless_toolkit(tmp_path, include_image=False)
    orig_before = StatelessCompaction.before_model_request

    async def _prepare_then_exhaust(
        self: StatelessCompaction,
        ctx: Any,
        request_context: ModelRequestContext,
    ) -> ModelRequestContext:
        await orig_before(self, ctx, request_context)
        msg = "model did not submit valid source after 3 repair attempt(s): invalid schema"
        self._terminate_repair_exhausted(msg)
        raise UnexpectedModelBehavior(msg)

    monkeypatch.setattr(
        StatelessCompaction,
        "before_model_request",
        _prepare_then_exhaust,
    )

    async def _unused(
        messages: list[Any], info: AgentInfo
    ) -> AsyncIterator[dict[int, DeltaToolCall]]:
        del messages, info
        yield _python_delta("robo.finish(status='success', summary='unused')")

    result = ApiAgentLoop(
        model=FunctionModel(stream_function=_unused),
        dashboard_events=NullDashboardEventSink(),
        stateless=True,
        no_images=True,
    ).solve(
        system_prompt=SYSTEM_PROMPT,
        user_message=TASK_PROMPT,
        toolkit=policy_tools,
        max_turns=3,
    )

    assert result.stop_reason == "model_returned_without_code"
    turn_path = tmp_path / "stateless" / "turn_0001.json"
    assert turn_path.exists()
    turn_data = json.loads(turn_path.read_text(encoding="utf-8"))
    assert turn_data["stop_reason"] == "model_returned_without_code"
    assert "request_text" in turn_data
    assert "submission_attempts" in turn_data


def test_stateless_api_usage_limit_exceeded_maps_to_request_limit_budget(
    tmp_path: Path,
) -> None:
    """PAR-07: UsageLimitExceeded maps to stop_reason='request_limit' and category='budget'."""
    from pydantic_ai.exceptions import UsageLimitExceeded

    policy_tools, _, _, _ = _make_stateless_toolkit(tmp_path, include_image=False)

    async def _raise_usage_limit(
        messages: list[Any], info: AgentInfo
    ) -> AsyncIterator[dict[int, DeltaToolCall]]:
        del messages, info
        if False:
            yield {}
        raise UsageLimitExceeded(
            "The next request would exceed the request_limit of 20"
        )

    result = ApiAgentLoop(
        model=FunctionModel(stream_function=_raise_usage_limit),
        dashboard_events=NullDashboardEventSink(),
        stateless=True,
        no_images=True,
    ).solve(
        system_prompt=SYSTEM_PROMPT,
        user_message=TASK_PROMPT,
        toolkit=policy_tools,
        max_turns=2,
    )

    assert result.stop_reason == "request_limit"
    assert result.stop_info is not None
    assert result.stop_info["category"] == "budget"
    turn_path = tmp_path / "stateless" / "turn_0001.json"
    assert turn_path.exists()
    turn_data = json.loads(turn_path.read_text(encoding="utf-8"))
    assert turn_data["stop_reason"] == "request_limit"


def test_stateless_in_turn_repair_transient_retry_does_not_duplicate_retry_prompt(
    tmp_path: Path,
) -> None:
    """R7-01: transient retry during in-turn repair rolls back message_history and avoids duplicate RetryPromptPart."""
    from pydantic_ai.exceptions import ModelHTTPError
    from pydantic_ai.messages import ModelRequest, RetryPromptPart

    policy_tools, _, _, _ = _make_stateless_toolkit(tmp_path, include_image=False)
    seen_retry_counts: list[int] = []
    call_idx = 0

    async def _repair_then_transient_then_fix(
        messages: list[Any], info: AgentInfo
    ) -> AsyncIterator[dict[int, DeltaToolCall]]:
        nonlocal call_idx
        del info
        call_idx += 1
        retry_reqs = [
            m
            for m in messages
            if isinstance(m, ModelRequest)
            and any(isinstance(p, RetryPromptPart) for p in m.parts)
        ]
        seen_retry_counts.append(len(retry_reqs))
        if call_idx == 1:
            # Syntax error triggers in-turn ModelRetry repair.
            yield _python_delta("def broken(:\n    pass")
            return
        if call_idx == 2:
            # First repair attempt fails transiently.
            if False:
                yield {}
            raise ModelHTTPError(status_code=503, model_name="test-model")
        # Retry of repair attempt must see exactly one RetryPromptPart, not two.
        yield _python_delta("robo.finish(status='success', summary='repaired')")

    result = ApiAgentLoop(
        model=FunctionModel(stream_function=_repair_then_transient_then_fix),
        dashboard_events=NullDashboardEventSink(),
        stateless=True,
        no_images=True,
        retry_backoffs_s=(0.0,),
    ).solve(
        system_prompt=SYSTEM_PROMPT,
        user_message=TASK_PROMPT,
        toolkit=policy_tools,
        max_turns=3,
    )

    assert result.stop_reason == "finish"
    assert call_idx == 3
    assert seen_retry_counts == [0, 1, 1]


def test_stateless_api_internal_timeout_with_remaining_wall_not_misclassified(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """R7-02 & R7-07: internal TimeoutError with remaining wall budget is planner_error and saves turn artifact."""
    policy_tools, _, _, _ = _make_stateless_toolkit(tmp_path, include_image=False)

    def _raise_timeout(self: Any) -> Any:
        del self
        raise TimeoutError("camera RPC timed out")

    async def _unreachable(
        messages: list[Any], info: AgentInfo
    ) -> AsyncIterator[dict[int, DeltaToolCall]]:
        del messages, info
        yield _python_delta("robo.finish(status='success', summary='unreachable')")

    with monkeypatch.context() as mp:
        mp.setattr(ObservationCollector, "collect", _raise_timeout)
        result = ApiAgentLoop(
            model=FunctionModel(stream_function=_unreachable),
            dashboard_events=NullDashboardEventSink(),
            stateless=True,
            no_images=True,
            timeout_s=30.0,
        ).solve(
            system_prompt=SYSTEM_PROMPT,
            user_message=TASK_PROMPT,
            toolkit=policy_tools,
            max_turns=2,
        )

    assert result.stop_reason == "planner_error"
    assert "TimeoutError" in (result.error or "")
    turn_path = tmp_path / "stateless" / "turn_0001.json"
    assert turn_path.exists()
    turn_data = json.loads(turn_path.read_text(encoding="utf-8"))
    assert turn_data["stop_reason"] == "planner_error"
    assert "TimeoutError" in (turn_data.get("error") or "")


def test_stateless_api_turn_artifact_records_usage_and_execution_flags(
    tmp_path: Path,
) -> None:
    """PAR-02: API stateless turn_NNNN.json includes usage dict and execution flags."""
    policy_tools, _, _, _ = _make_stateless_toolkit(tmp_path, include_image=False)

    async def _finish(
        messages: list[Any], info: AgentInfo
    ) -> AsyncIterator[dict[int, DeltaToolCall]]:
        del messages, info
        yield _python_delta("robo.finish(status='success', summary='done')")

    result = ApiAgentLoop(
        model=FunctionModel(stream_function=_finish),
        dashboard_events=NullDashboardEventSink(),
        stateless=True,
        no_images=True,
    ).solve(
        system_prompt=SYSTEM_PROMPT,
        user_message=TASK_PROMPT,
        toolkit=policy_tools,
        max_turns=2,
    )

    assert result.stop_reason == "finish"
    turn_data = json.loads(
        (tmp_path / "stateless" / "turn_0001.json").read_text(encoding="utf-8")
    )
    assert set(turn_data["usage"].keys()) == {
        "input_tokens",
        "cached_input_tokens",
        "output_tokens",
        "reasoning_output_tokens",
    }
    assert turn_data["execution"]["namespace_reset"] is False
    assert turn_data["execution"]["interrupted"] is False
    assert turn_data["execution"]["timed_out"] is False


def test_stateless_api_turn_artifact_timed_out_flag_true(tmp_path: Path) -> None:
    """R8-01 / PAR-02: timed-out cell writes execution.timed_out == True in turn_NNNN.json."""
    policy_tools, _, fake_session, _ = _make_stateless_toolkit(
        tmp_path, include_image=False
    )
    orig_execute = fake_session.execute

    def _timeout_first_cell(code: str, *, timeout_s: float) -> dict[str, Any]:
        if "timeout_trigger" in code:
            fake_session.cell += 1
            fake_session.namespace_epoch += 1
            return {
                "cell": fake_session.cell,
                "namespace_epoch": fake_session.namespace_epoch,
                "stdout": "",
                "stderr": "",
                "exception": None,
                "interrupted": False,
                "timed_out": True,
                "namespace_reset": True,
            }
        return orig_execute(code, timeout_s=timeout_s)

    fake_session.execute = _timeout_first_cell  # type: ignore[method-assign]
    turn = 0

    async def _respond(
        messages: list[Any], info: AgentInfo
    ) -> AsyncIterator[dict[int, DeltaToolCall]]:
        nonlocal turn
        del messages, info
        turn += 1
        if turn == 1:
            yield _python_delta("# timeout_trigger\nx = 1")
        else:
            yield _python_delta("robo.finish(status='success', summary='recovered')")

    result = ApiAgentLoop(
        model=FunctionModel(stream_function=_respond),
        dashboard_events=NullDashboardEventSink(),
        stateless=True,
        no_images=True,
    ).solve(
        system_prompt=SYSTEM_PROMPT,
        user_message=TASK_PROMPT,
        toolkit=policy_tools,
        max_turns=3,
    )

    assert result.stop_reason == "finish"
    turn1 = json.loads(
        (tmp_path / "stateless" / "turn_0001.json").read_text(encoding="utf-8")
    )
    assert turn1["execution"]["stop_reason"] == "timed_out"
    assert turn1["execution"]["timed_out"] is True


def test_stateless_api_slow_observation_does_not_eat_turn_timeout(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """R8-06: observation duration does not consume per-turn model turn_timeout_s."""
    import time

    policy_tools, _, _, _ = _make_stateless_toolkit(tmp_path, include_image=False)
    orig_collect = ObservationCollector.collect

    def _slow_collect(self: ObservationCollector) -> Any:
        time.sleep(0.18)
        return orig_collect(self)

    async def _finish(
        messages: list[Any], info: AgentInfo
    ) -> AsyncIterator[dict[int, DeltaToolCall]]:
        del messages, info
        yield _python_delta("robo.finish(status='success', summary='ok')")

    with monkeypatch.context() as mp:
        mp.setattr(ObservationCollector, "collect", _slow_collect)
        result = ApiAgentLoop(
            model=FunctionModel(stream_function=_finish),
            dashboard_events=NullDashboardEventSink(),
            stateless=True,
            no_images=True,
            turn_timeout_s=0.12,
        ).solve(
            system_prompt=SYSTEM_PROMPT,
            user_message=TASK_PROMPT,
            toolkit=policy_tools,
            max_turns=2,
        )

    assert result.stop_reason == "finish"
    assert result.finish_result is not None
    assert result.finish_result["status"] == "success"


def test_stateless_api_in_turn_repair_accumulates_turn_usage(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """R8-07: turn_NNNN.json['usage'] sums all model requests within a turn including repair retries."""
    from pydantic_ai.usage import RequestUsage

    from rpent.planner.stateless.compaction import StatelessCompaction

    policy_tools, _, _, _ = _make_stateless_toolkit(tmp_path, include_image=False)
    calls = 0
    per_call_usages = [
        RequestUsage(
            input_tokens=100,
            cache_read_tokens=10,
            output_tokens=20,
            details={"reasoning_tokens": 5},
        ),
        RequestUsage(
            input_tokens=150,
            cache_read_tokens=25,
            output_tokens=30,
            details={"reasoning_tokens": 7},
        ),
    ]

    orig_after = StatelessCompaction.after_model_request

    async def _inject_usage(
        self: StatelessCompaction,
        ctx: Any,
        *,
        request_context: Any,
        response: ModelResponse,
    ) -> ModelResponse:
        idx = min(calls - 1, len(per_call_usages) - 1)
        patched = ModelResponse(
            parts=response.parts,
            usage=per_call_usages[idx],
            model_name=response.model_name,
            timestamp=response.timestamp,
            finish_reason=response.finish_reason,
        )
        return await orig_after(
            self, ctx, request_context=request_context, response=patched
        )

    async def _respond(
        messages: list[Any], info: AgentInfo
    ) -> AsyncIterator[dict[int, DeltaToolCall]]:
        nonlocal calls
        del messages, info
        calls += 1
        if calls == 1:
            yield _python_delta("def broken(:\n    pass")
        else:
            yield _python_delta("robo.finish(status='success', summary='repaired')")

    monkeypatch.setattr(StatelessCompaction, "after_model_request", _inject_usage)
    result = ApiAgentLoop(
        model=FunctionModel(stream_function=_respond),
        dashboard_events=NullDashboardEventSink(),
        stateless=True,
        no_images=True,
    ).solve(
        system_prompt=SYSTEM_PROMPT,
        user_message=TASK_PROMPT,
        toolkit=policy_tools,
        max_turns=2,
    )

    assert result.stop_reason == "finish"
    assert calls == 2
    turn1 = json.loads(
        (tmp_path / "stateless" / "turn_0001.json").read_text(encoding="utf-8")
    )
    assert turn1["usage"] == {
        "input_tokens": 250,
        "cached_input_tokens": 35,
        "output_tokens": 50,
        "reasoning_output_tokens": 12,
    }


def test_stateless_api_wall_timeout_handles_clock_drift(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """R8-08: expired wall asyncio.timeout classifies as wall_budget_exhausted even if remaining_wall_s() > 0."""
    import time

    policy_tools, _, _, _ = _make_stateless_toolkit(tmp_path, include_image=False)

    def _slow_collect(self: ObservationCollector) -> Any:
        del self
        time.sleep(0.4)
        raise AssertionError("should have timed out")

    # Always return a tiny positive remaining_wall_s to simulate asyncio clock-resolution drift.
    monkeypatch.setattr(RetryBudget, "remaining_wall_s", lambda self: 0.05)

    async def _unreachable(
        messages: list[Any], info: AgentInfo
    ) -> AsyncIterator[dict[int, DeltaToolCall]]:
        del messages, info
        yield _python_delta("robo.finish(status='success', summary='unreachable')")

    with monkeypatch.context() as mp:
        mp.setattr(ObservationCollector, "collect", _slow_collect)
        result = ApiAgentLoop(
            model=FunctionModel(stream_function=_unreachable),
            dashboard_events=NullDashboardEventSink(),
            stateless=True,
            no_images=True,
            timeout_s=10.0,
        ).solve(
            system_prompt=SYSTEM_PROMPT,
            user_message=TASK_PROMPT,
            toolkit=policy_tools,
            max_turns=2,
        )

    assert result.stop_reason == "wall_budget_exhausted"


def test_extract_tool_cancelled_detail_handles_list_payload() -> None:
    """REG-01: _extract_tool_cancelled_detail parses list-wrapped ToolReturnPart.content."""
    from pydantic_ai import ModelRequestNode
    from pydantic_ai.messages import ModelRequest, ToolReturnPart

    from rpent.planner.stateless.compaction import _extract_tool_cancelled_detail

    node = ModelRequestNode(
        request=ModelRequest(
            parts=[
                ToolReturnPart(
                    tool_name="python",
                    content=[
                        json.dumps({"code": "tool_cancelled", "error": "robot halted"}),
                        "extra text",
                    ],
                    tool_call_id="call_1",
                )
            ]
        )
    )
    assert _extract_tool_cancelled_detail(node) == "robot halted"


def test_stateless_api_transient_retry_preserves_turn_elapsed_s(
    tmp_path: Path,
) -> None:
    """R9-11: non-repair transient retry keeps _turn_started so turn_NNNN.json elapsed_s includes retry backoff."""
    from pydantic_ai.exceptions import ModelHTTPError

    policy_tools, _, _, _ = _make_stateless_toolkit(tmp_path, include_image=False)
    calls = 0

    async def _fail_once_then_finish(
        messages: list[Any], info: AgentInfo
    ) -> AsyncIterator[dict[int, DeltaToolCall]]:
        nonlocal calls
        del messages, info
        calls += 1
        if calls == 1:
            if False:
                yield {}
            raise ModelHTTPError(status_code=503, model_name="test-model")
        yield _python_delta("robo.finish(status='success', summary='ok')")

    result = ApiAgentLoop(
        model=FunctionModel(stream_function=_fail_once_then_finish),
        dashboard_events=NullDashboardEventSink(),
        stateless=True,
        no_images=True,
        retry_backoffs_s=(0.08,),
    ).solve(
        system_prompt=SYSTEM_PROMPT,
        user_message=TASK_PROMPT,
        toolkit=policy_tools,
        max_turns=2,
    )

    assert result.stop_reason == "finish"
    assert calls == 2
    turn_json = json.loads(
        (tmp_path / "stateless" / "turn_0001.json").read_text(encoding="utf-8")
    )
    assert turn_json["elapsed_s"] >= 0.05


def test_stateless_api_truncation_exception_matches_turn_artifact_stop_reason(
    tmp_path: Path,
) -> None:
    """REG-11: UnexpectedModelBehavior token-limit error writes response_truncated to turn_NNNN.json."""
    from pydantic_ai.exceptions import UnexpectedModelBehavior

    policy_tools, _, _, _ = _make_stateless_toolkit(tmp_path, include_image=False)

    async def _raise_truncation(
        messages: list[Any], info: AgentInfo
    ) -> AsyncIterator[dict[int, DeltaToolCall]]:
        del messages, info
        if False:
            yield {}
        raise UnexpectedModelBehavior(
            "Exceeded token limit before any response was generated"
        )

    result = ApiAgentLoop(
        model=FunctionModel(stream_function=_raise_truncation),
        dashboard_events=NullDashboardEventSink(),
        stateless=True,
        no_images=True,
        retry_backoffs_s=(0.0,),
    ).solve(
        system_prompt=SYSTEM_PROMPT,
        user_message=TASK_PROMPT,
        toolkit=policy_tools,
        max_turns=2,
    )

    assert result.stop_reason == "response_truncated"
    turn_json = json.loads(
        (tmp_path / "stateless" / "turn_0001.json").read_text(encoding="utf-8")
    )
    assert turn_json["stop_reason"] == "response_truncated"


def test_stateless_api_wall_timeout_undrained_worker_marks_execution_uncertain_and_unreaped(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """R10-03: undrained worker on wall timeout sets execution_certain=False and marks worker unreaped."""
    import time as time_mod

    policy_tools, _, _, _ = _make_stateless_toolkit(tmp_path, include_image=False)
    unreaped_calls = 0
    orig_mark = policy_tools.mark_worker_unreaped

    def _track_unreaped() -> None:
        nonlocal unreaped_calls
        unreaped_calls += 1
        orig_mark()

    monkeypatch.setattr(policy_tools, "mark_worker_unreaped", _track_unreaped)
    monkeypatch.setattr(
        policy_tools, "cancel_active_and_wait", lambda timeout_s=5.0: False
    )

    def _slow_python(code: str, *, timeout_s: float) -> Any:
        del code, timeout_s
        time_mod.sleep(0.25)
        return {
            "cell": 1,
            "namespace_epoch": 0,
            "namespace_reset": False,
            "elapsed_s": 0.25,
            "timed_out": False,
            "interrupted": False,
            "exception": None,
            "calls": [],
        }

    monkeypatch.setattr(policy_tools._session, "execute", _slow_python)

    async def _submit_cell(
        messages: list[Any], info: AgentInfo
    ) -> AsyncIterator[dict[int, DeltaToolCall]]:
        del messages, info
        yield _python_delta("robo.read_pose()")

    result = ApiAgentLoop(
        model=FunctionModel(stream_function=_submit_cell),
        dashboard_events=NullDashboardEventSink(),
        stateless=True,
        no_images=True,
        timeout_s=0.08,
    ).solve(
        system_prompt=SYSTEM_PROMPT,
        user_message=TASK_PROMPT,
        toolkit=policy_tools,
        max_turns=2,
    )

    assert result.stop_reason == "wall_budget_exhausted"
    assert result.stop_info is not None
    assert result.stop_info["cleanup_complete"] is False
    assert result.stop_info["execution_certain"] is False
    assert result.stop_info["allow_new_session"] is False
    assert unreaped_calls >= 1


def test_stateless_api_no_code_exhaustion_preserves_turn_context_in_artifact(
    tmp_path: Path,
) -> None:
    """R10-09: exhausted no-code turn_NNNN.json preserves request_text, images, and submission_attempts."""
    policy_tools, _, _, _ = _make_stateless_toolkit(tmp_path, include_image=False)

    async def _plain_text_only(
        messages: list[Any], info: AgentInfo
    ) -> AsyncIterator[str]:
        del messages, info
        yield "I cannot write code right now."

    result = ApiAgentLoop(
        model=FunctionModel(stream_function=_plain_text_only),
        dashboard_events=NullDashboardEventSink(),
        stateless=True,
        no_images=True,
        model_overrides=ModelRequestOverrides(tool_choice="auto"),
    ).solve(
        system_prompt=SYSTEM_PROMPT,
        user_message=TASK_PROMPT,
        toolkit=policy_tools,
        max_turns=2,
    )

    assert result.stop_reason == "model_output"
    turn_files = sorted((tmp_path / "stateless").glob("turn_*.json"))
    assert turn_files
    turn_json = json.loads(turn_files[-1].read_text(encoding="utf-8"))
    assert turn_json["stop_reason"] == "model_output"
    assert isinstance(turn_json["request_text"], str)
    assert TASK_PROMPT in turn_json["request_text"]
    assert turn_json["images"] == []
    assert turn_json["submission_attempts"] == []
    assert turn_json["cells_in_turn"] == 0


def test_stateless_api_run_cancelled_records_cancelled_turn_and_retry_stats(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """R13-02: RunCancelled during observation, ModelRequestNode, or CallToolsNode records stop_reason='cancelled'."""
    from pydantic_ai import RunCancelled

    # Case 1: RunCancelled during observation collection.
    policy_obs, _, _, _ = _make_stateless_toolkit(tmp_path / "obs", include_image=False)

    def _obs_cancel(self: Any) -> Any:
        del self
        raise RunCancelled("interrupted during observation")

    async def _unused(
        messages: list[Any], info: AgentInfo
    ) -> AsyncIterator[dict[int, DeltaToolCall]]:
        del messages, info
        yield _python_delta("robo.finish(status='success', summary='unused')")

    with monkeypatch.context() as mp:
        mp.setattr(ObservationCollector, "collect", _obs_cancel)
        res_obs = ApiAgentLoop(
            model=FunctionModel(stream_function=_unused),
            dashboard_events=NullDashboardEventSink(),
            stateless=True,
            no_images=True,
        ).solve(
            system_prompt=SYSTEM_PROMPT,
            user_message=TASK_PROMPT,
            toolkit=policy_obs,
            max_turns=2,
        )
    assert res_obs.stop_reason == "cancelled"
    obs_turn = json.loads(
        (tmp_path / "obs" / "stateless" / "turn_0001.json").read_text(encoding="utf-8")
    )
    assert obs_turn["stop_reason"] == "cancelled"
    assert obs_turn["error"] is None

    # Case 2: RunCancelled during ModelRequestNode.
    policy_req, _, _, _ = _make_stateless_toolkit(tmp_path / "req", include_image=False)

    async def _req_cancel(
        messages: list[Any], info: AgentInfo
    ) -> AsyncIterator[dict[int, DeltaToolCall]]:
        del messages, info
        if False:
            yield {}
        raise RunCancelled("interrupted during model request")

    res_req = ApiAgentLoop(
        model=FunctionModel(stream_function=_req_cancel),
        dashboard_events=NullDashboardEventSink(),
        stateless=True,
        no_images=True,
    ).solve(
        system_prompt=SYSTEM_PROMPT,
        user_message=TASK_PROMPT,
        toolkit=policy_req,
        max_turns=2,
    )
    assert res_req.stop_reason == "cancelled"
    req_turn = json.loads(
        (tmp_path / "req" / "stateless" / "turn_0001.json").read_text(encoding="utf-8")
    )
    assert req_turn["stop_reason"] == "cancelled"
    assert req_turn["error"] is None

    # Case 3: RunCancelled raised from CallToolsNode handler saves turn_0001.json as cancelled.
    from pydantic_ai import CallToolsNode
    from pydantic_ai.messages import ModelResponse, ToolCallPart

    policy_tool, _, _, _ = _make_stateless_toolkit(
        tmp_path / "tool", include_image=False
    )
    collector_tool = ObservationCollector(
        policy_tool, no_images=True, policy_tools=policy_tool
    )
    compaction_tool = StatelessCompaction(
        policy_tools=policy_tool,
        observation_collector=collector_tool,
        task_prompt=TASK_PROMPT,
        system_prompt=SYSTEM_PROMPT,
        output_dir=tmp_path / "tool",
    )
    compaction_tool._turn = 1
    compaction_tool._turn_started = 0.0

    async def _raise_run_cancelled(_node: Any) -> Any:
        raise RunCancelled("interrupted during CallToolsNode")

    call_node = CallToolsNode(
        model_response=ModelResponse(
            parts=[ToolCallPart(tool_name="python", args={"code": "robo.read_pose()"})]
        )
    )
    with pytest.raises(RunCancelled):
        asyncio.run(
            compaction_tool.wrap_node_run(
                None,  # type: ignore[arg-type]
                node=call_node,
                handler=_raise_run_cancelled,
            )
        )
    tool_turn = json.loads(
        (tmp_path / "tool" / "stateless" / "turn_0001.json").read_text(encoding="utf-8")
    )
    assert tool_turn["stop_reason"] == "cancelled"
    assert tool_turn["error"] is None


def test_stateless_api_wall_timeout_race_with_external_stop_prefers_cancelled(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """R13-03: if AsyncTimeout expires while budget.is_stopped() is True (Py3.10 race), classify as cancelled."""
    import rpent.planner.stateless.compaction as compaction_mod

    policy_tools, _, _, _ = _make_stateless_toolkit(tmp_path, include_image=False)
    cancellation = PlannerCancellation()

    class _RacyAsyncTimeout:
        def __init__(self, delay: float | None) -> None:
            self._delay = delay
            self._expired = False

        def expired(self) -> bool:
            return self._expired

        async def __aenter__(self) -> _RacyAsyncTimeout:
            return self

        async def __aexit__(self, exc_type: Any, exc_val: Any, exc_tb: Any) -> bool:
            del exc_type, exc_val, exc_tb
            return False

    def _trigger_both(self: Any) -> Any:
        del self
        cancellation.cancel()
        raise asyncio.TimeoutError

    orig_init = _RacyAsyncTimeout.__init__

    def _expired_init(self: _RacyAsyncTimeout, delay: float | None) -> None:
        orig_init(self, delay)
        self._expired = True

    monkeypatch.setattr(_RacyAsyncTimeout, "__init__", _expired_init)
    monkeypatch.setattr(compaction_mod, "AsyncTimeout", _RacyAsyncTimeout)
    monkeypatch.setattr(ObservationCollector, "collect", _trigger_both)

    async def _unused(
        messages: list[Any], info: AgentInfo
    ) -> AsyncIterator[dict[int, DeltaToolCall]]:
        del messages, info
        yield _python_delta("robo.finish(status='success', summary='unused')")

    result = ApiAgentLoop(
        model=FunctionModel(stream_function=_unused),
        dashboard_events=NullDashboardEventSink(),
        stateless=True,
        no_images=True,
        timeout_s=30.0,
    ).solve(
        system_prompt=SYSTEM_PROMPT,
        user_message=TASK_PROMPT,
        toolkit=policy_tools,
        max_turns=2,
        cancellation=cancellation,
    )
    assert result.stop_reason == "cancelled"


def test_stateless_api_cleanup_exception_still_closes_compaction(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """R13-07: exception from _wait_for_cleanup in _solve finally still runs stateless_compaction.close()."""
    import rpent.planner.api_loop as api_loop_mod

    policy_tools, _, _, _ = _make_stateless_toolkit(tmp_path, include_image=False)
    cancellation = PlannerCancellation()
    in_model = asyncio.Event()
    close_called = False
    orig_close = StatelessCompaction.close

    def _track_close(self: StatelessCompaction) -> None:
        nonlocal close_called
        close_called = True
        orig_close(self)

    async def _boom_cleanup(task: asyncio.Task[Any]) -> None:
        with contextlib.suppress(BaseException):
            await task
        raise RuntimeError("cleanup boom")

    async def _hang_model(
        messages: list[Any], info: AgentInfo
    ) -> AsyncIterator[dict[int, DeltaToolCall]]:
        del messages, info
        in_model.set()
        await asyncio.sleep(10.0)
        yield _python_delta("robo.finish(status='success', summary='unused')")

    import contextlib

    monkeypatch.setattr(StatelessCompaction, "close", _track_close)
    monkeypatch.setattr(api_loop_mod, "_wait_for_cleanup", _boom_cleanup)

    async def _run() -> Any:
        loop = ApiAgentLoop(
            model=FunctionModel(stream_function=_hang_model),
            dashboard_events=NullDashboardEventSink(),
            stateless=True,
            no_images=True,
        )
        task = asyncio.create_task(
            loop._solve(
                SYSTEM_PROMPT,
                TASK_PROMPT,
                policy_tools,
                2,
                None,
                cancellation=cancellation,
            )
        )
        await asyncio.wait_for(in_model.wait(), timeout=5.0)
        task.cancel()
        return await asyncio.wait_for(task, timeout=5.0)

    result = asyncio.run(_run())
    assert close_called is True
    assert result.stop_reason == "planner_error"
    assert "cleanup boom" in (result.error or "")


def test_stateless_timeout_model_request_stream_prefers_cancelled_when_stopped() -> (
    None
):
    """R14-01: _StatelessTimeoutModel.request_stream re-raises CancelledError on Py3.10 stop+timeout race."""
    import threading
    from contextlib import asynccontextmanager

    from pydantic_ai.models import Model, ModelRequestParameters

    from rpent.planner.api_loop import _StatelessTimeoutModel
    from rpent.planner.stateless.retry import RetryBudget

    stop_ev = threading.Event()

    class _SlowStreamModel(Model):
        @property
        def model_name(self) -> str:
            return "slow-stream"

        @property
        def system(self) -> str:
            return "test"

        async def request(self, messages, model_settings, model_request_parameters):
            raise NotImplementedError

        @asynccontextmanager
        async def request_stream(
            self,
            messages,
            model_settings,
            model_request_parameters,
            run_context=None,
        ):
            del messages, model_settings, model_request_parameters, run_context
            stop_ev.set()
            await asyncio.sleep(1.0)
            yield None  # pragma: no cover

    async def _run() -> None:
        model = _StatelessTimeoutModel(
            _SlowStreamModel(),
            budget=RetryBudget(
                turn_timeout_s=0.03,
                wall_timeout_s=None,
                stop_event=stop_ev,
            ),
        )
        with pytest.raises(asyncio.CancelledError):
            async with model.request_stream([], None, ModelRequestParameters()):
                pass

    asyncio.run(_run())


def test_call_tools_wall_timeout_vs_external_cancel_race(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """R14-01: CallToolsNode wall timeout stays wall_budget_exhausted despite adapter.stopping, while external cancel yields cancelled."""
    import threading
    import time

    from rpent.planner.base import PlannerCancellation
    from rpent.planner.stateless import compaction as compaction_mod

    # Case 1: Pure wall-budget timeout during CallToolsNode (no external cancel).
    # _HarnessToolkit.execute() sets adapter.stopping on CancelledError, which MUST NOT
    # misclassify a wall-budget timeout as cancelled.
    policy_wall, _, fake_session_wall, _ = _make_stateless_toolkit(
        tmp_path / "wall_timeout", include_image=False
    )
    release_wall = threading.Event()

    def _slow_exec(code: str, *, timeout_s: float) -> dict[str, Any]:
        del code, timeout_s
        release_wall.wait(timeout=2.0)
        return {
            "cell": 1,
            "namespace_epoch": 0,
            "stdout": "",
            "stderr": "",
            "exception": None,
            "interrupted": True,
            "timed_out": False,
            "namespace_reset": False,
        }

    fake_session_wall.execute = _slow_exec  # type: ignore[method-assign]
    policy_wall.cancel_active_and_wait = lambda: (release_wall.set() or True)  # type: ignore[method-assign]

    async def _respond_one_cell(
        messages: list[Any], info: AgentInfo
    ) -> AsyncIterator[dict[int, DeltaToolCall]]:
        del messages, info
        yield _python_delta("robo.noop()")

    try:
        res_wall = ApiAgentLoop(
            model=FunctionModel(stream_function=_respond_one_cell),
            dashboard_events=NullDashboardEventSink(),
            stateless=True,
            no_images=True,
            timeout_s=0.12,
        ).solve(
            system_prompt=SYSTEM_PROMPT,
            user_message=TASK_PROMPT,
            toolkit=policy_wall,
            max_turns=2,
        )
    finally:
        release_wall.set()

    assert res_wall.stop_reason == "wall_budget_exhausted"
    assert res_wall.stop_info is not None
    assert res_wall.stop_info["category"] == "timeout"

    # Case 2: External cancellation races with CallToolsNode wall timeout (Py3.10 race).
    policy_cancel, _, fake_session_cancel, _ = _make_stateless_toolkit(
        tmp_path / "cancel_race", include_image=False
    )
    cancellation = PlannerCancellation()

    class _RacyAsyncTimeout:
        def __init__(self, delay: float | None) -> None:
            self._delay = delay

        def expired(self) -> bool:
            return True

        async def __aenter__(self) -> _RacyAsyncTimeout:
            return self

        async def __aexit__(self, exc_type: Any, exc_val: Any, exc_tb: Any) -> bool:
            del exc_type, exc_val, exc_tb
            return False

    def _cancel_and_timeout(code: str, *, timeout_s: float) -> dict[str, Any]:
        del code, timeout_s
        cancellation.cancel()
        time.sleep(0.02)
        raise asyncio.TimeoutError

    fake_session_cancel.execute = _cancel_and_timeout  # type: ignore[method-assign]
    monkeypatch.setattr(compaction_mod, "AsyncTimeout", _RacyAsyncTimeout)

    res_cancel = ApiAgentLoop(
        model=FunctionModel(stream_function=_respond_one_cell),
        dashboard_events=NullDashboardEventSink(),
        stateless=True,
        no_images=True,
        timeout_s=30.0,
    ).solve(
        system_prompt=SYSTEM_PROMPT,
        user_message=TASK_PROMPT,
        toolkit=policy_cancel,
        max_turns=2,
        cancellation=cancellation,
    )
    assert res_cancel.stop_reason == "cancelled"
    assert res_cancel.stop_info is not None
    assert res_cancel.stop_info["category"] == "cancelled"


def test_api_agent_loop_rejects_non_finite_or_bool_retry_backoffs() -> None:
    """R15-09: ApiAgentLoop rejects NaN, Inf, bool, negative, and non-numeric retry_backoffs_s values."""

    async def _noop(
        messages: list[Any], info: AgentInfo
    ) -> AsyncIterator[dict[int, DeltaToolCall]]:
        del messages, info
        yield _python_delta("robo.noop()")

    model = FunctionModel(stream_function=_noop)
    for bad in (
        (float("nan"),),
        (float("inf"),),
        (float("-inf"),),
        (True,),
        (False,),
        (-0.1,),
        ("1.0",),
    ):
        with pytest.raises(ValueError, match="retry_backoffs_s"):
            ApiAgentLoop(
                model=model,
                dashboard_events=NullDashboardEventSink(),
                stateless=True,
                retry_backoffs_s=bad,  # type: ignore[arg-type]
            )


def test_stateless_timeout_model_request_timeout_while_stopped_raises_cancelled() -> (
    None
):
    """R16-01: _StatelessTimeoutModel.request() converts timeout to CancelledError when stopped."""
    from pydantic_ai.models import ModelRequestParameters

    from rpent.planner.api_loop import _StatelessTimeoutModel

    async def _run() -> None:
        stop_event = asyncio.Event()
        budget = RetryBudget(
            turn_timeout_s=0.05,
            wall_timeout_s=None,
            max_retries=0,
            backoffs_s=(0.0,),
            jitter=False,
            stop_event=stop_event,
        )

        async def _slow_model(messages: list[Any], info: AgentInfo) -> ModelResponse:
            del messages, info
            stop_event.set()
            await asyncio.sleep(0.5)
            raise AssertionError("should have timed out")

        wrapped = _StatelessTimeoutModel(
            FunctionModel(_slow_model),
            budget=budget,
        )
        with pytest.raises(asyncio.CancelledError):
            await wrapped.request([], None, ModelRequestParameters())

    asyncio.run(_run())


def test_stateless_compaction_wrap_model_request_handles_run_cancelled_and_repair_deadline(
    tmp_path: Path,
) -> None:
    """R16-10 & R16-12: wrap_model_request records RunCancelled as cancelled, enforces repair deadline, and compaction drops _last_snapshot."""
    import time as time_mod

    from pydantic_ai import RunCancelled

    from rpent.planner.stateless.artifacts import StatelessArtifacts
    from rpent.planner.stateless.retry import RetryStats

    policy_tools, _, _, _ = _make_stateless_toolkit(tmp_path, include_image=False)
    budget = RetryBudget(
        turn_timeout_s=10.0,
        wall_timeout_s=None,
        max_retries=2,
        backoffs_s=(5.0,),
        jitter=False,
    )
    stats = RetryStats()
    cap = StatelessCompaction(
        policy_tools=policy_tools,
        observation_collector=ObservationCollector(policy_tools, no_images=True),
        artifacts=StatelessArtifacts(tmp_path),
        max_turns=3,
        task_prompt=TASK_PROMPT,
        retry_budget=budget,
        retry_stats=stats,
    )
    assert not hasattr(cap, "_last_snapshot")
    assert not hasattr(cap, "_last_observation_summary")

    async def _run() -> None:
        async def _raise_cancel(_req: Any) -> Any:
            raise RunCancelled("stopped")

        with pytest.raises(RunCancelled):
            await cap.wrap_model_request(
                None,  # type: ignore[arg-type]
                request_context=None,  # type: ignore[arg-type]
                handler=_raise_cancel,
            )
        assert stats.attempts[-1]["status"] == "cancelled"

        # During repair, wrap_model_request enforces _turn_deadline so a 5s backoff fails fast.
        cap._in_repair = True
        cap._turn_deadline = time_mod.monotonic() + 0.1

        async def _raise_transient(_req: Any) -> Any:
            raise ConnectionResetError("transient drop")

        started = time_mod.monotonic()
        with pytest.raises(ConnectionResetError):
            await cap.wrap_model_request(
                None,  # type: ignore[arg-type]
                request_context=None,  # type: ignore[arg-type]
                handler=_raise_transient,
            )
        assert (time_mod.monotonic() - started) < 0.5

    asyncio.run(_run())
