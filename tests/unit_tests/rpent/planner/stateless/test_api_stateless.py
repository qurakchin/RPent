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
    assert '"primitive": "read_pose"' in turn2_prompt
    assert "[0.1, 0.2, 0.3]" in turn2_prompt
    turn2_ctx = _parse_current_context(turn2_prompt)
    assert turn2_ctx["turn"] == 2
    assert turn2_ctx["observation"]["gripper"] == "moved"
    assert turn2_parts[1] == "Current camera: cam_front"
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
    """omit_reasoning_effort=True + extra_body.reasoning_effort succeeds end-to-end; False rejects."""
    policy_tools, _, _, _ = _make_stateless_toolkit(tmp_path, include_image=False)
    seen_infos: list[AgentInfo] = []

    async def respond(
        messages: list[Any], info: AgentInfo
    ) -> AsyncIterator[dict[int, DeltaToolCall]]:
        del messages
        seen_infos.append(info)
        yield _python_delta("robo.finish(status='success', summary='reasoning ok')")

    allowed_overrides = ModelRequestOverrides(
        omit_reasoning_effort=True,
        extra_body={"reasoning_effort": "high"},
    )
    planner = ApiAgentLoop(
        model=FunctionModel(stream_function=respond),
        dashboard_events=NullDashboardEventSink(),
        reasoning_effort="low",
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
    assert "thinking" not in seen_infos[0].model_settings
    assert "openai_reasoning_effort" not in seen_infos[0].model_settings

    # When omit_reasoning_effort=False, extra_body.reasoning_effort conflicts and raises ValueError.
    policy_tools2, _, _, _ = _make_stateless_toolkit(
        tmp_path / "conflict", include_image=False
    )
    conflicting_overrides = ModelRequestOverrides(
        omit_reasoning_effort=False,
        extra_body={"reasoning_effort": "high"},
    )
    conflicting_planner = ApiAgentLoop(
        model=FunctionModel(stream_function=respond),
        dashboard_events=NullDashboardEventSink(),
        reasoning_effort="high",
        stateless=True,
        no_images=True,
        model_overrides=conflicting_overrides,
    )
    with pytest.raises(ValueError, match="extra_body.reasoning_effort conflicts"):
        conflicting_planner.solve(
            system_prompt=SYSTEM_PROMPT,
            user_message=TASK_PROMPT,
            toolkit=policy_tools2,
            max_turns=3,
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
    assert result.finish_result == native_payload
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
